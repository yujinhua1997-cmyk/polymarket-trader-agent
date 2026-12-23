"""V0 single-trader research pipeline: Fetch -> Quant -> Context Sample -> DeepSeek -> Report."""

from __future__ import annotations

import time
from dataclasses import asdict

from polymarket_agent.analytics.quant_engine import (
    analyze_trader,
    sample_representative_markets,
)
from polymarket_agent.clients.deepseek import (
    DeepSeekClient,
    LLMClientProtocol,
    MockDeepSeekClient,
)
from polymarket_agent.clients.polymarket import PolymarketClient
from polymarket_agent.config import AppConfig, CopyConstraints
from polymarket_agent.models import Position, Trade, TraderResearchReport
from polymarket_agent.prompts.loader import load_prompt_template, parse_llm_profile
from polymarket_agent.storage.sqlite_store import SQLiteStore


def run_trader_inspection_from_data(
    *,
    address: str,
    trades: list[Trade],
    open_positions: list[Position],
    closed_positions: list[Position] | None = None,
    price_histories: dict[str, list[tuple[int, float]]] | None = None,
    config: AppConfig,
    constraints: CopyConstraints | None = None,
    store: SQLiteStore | None = None,
    llm_client: LLMClientProtocol | None = None,
    use_llm: bool = True,
    use_mock_llm: bool = False,
    prompt_version: str = "v1",
    reference_now_ts: int | None = None,
) -> TraderResearchReport:
    """对已抓取或构造好的交易员数据执行完整体检工作流（量化 -> 抽样 -> DeepSeek -> 落库）。

    Args:
        address: 目标钱包地址。
        trades: 交易流水列表。
        open_positions: 未平仓持仓列表。
        closed_positions: 已平仓/已结算持仓列表。
        price_histories: CLOB 历史价格字典，用于延迟跟单回测。
        config: 全局应用配置。
        constraints: 用户跟单约束条件。
        store: 可选的 `SQLiteStore` 实例；未传时按 `config.db_path` 自动创建。
        llm_client: 可选注入自定义 LLM 客户端（便于测试替身）。
        use_llm: 是否调用大模型生成定性画像；为 `False` 时仅产出量化指标。
        use_mock_llm: 是否使用离线确定性 Mock 客户端替代真实 DeepSeek API。
        prompt_version: 所使用的 Prompt 模板版本号。
        reference_now_ts: 基准当前时间戳（秒），用于离线演示与测试复现。

    Returns:
        已落库保存的 `TraderResearchReport` 完整调研报告。
    """
    cfg = constraints or CopyConstraints()
    db = store or SQLiteStore(config.db_path)

    if trades:
        db.upsert_trades(trades)

    metrics, market_summaries = analyze_trader(
        address=address,
        trades=trades,
        open_positions=open_positions,
        closed_positions=closed_positions,
        price_histories=price_histories,
        constraints=cfg,
        reference_now_ts=reference_now_ts,
    )

    top_winners, top_losers = sample_representative_markets(market_summaries, top_n=5)
    top_open = sorted(open_positions, key=lambda p: p.current_value, reverse=True)[:10]

    llm_profile = None
    if use_llm:
        template = load_prompt_template(config.prompts_dir, "trader_profiler", prompt_version)
        messages = template.render_messages(
            {
                "constraints_json": asdict(cfg),
                "metrics_json": metrics.to_dict(),
                "top_winners_json": [m.to_dict() for m in top_winners],
                "top_losers_json": [m.to_dict() for m in top_losers],
                "open_positions_json": [p.to_dict() for p in top_open],
            }
        )

        client: LLMClientProtocol
        if llm_client is not None:
            client = llm_client
        elif use_mock_llm:
            client = MockDeepSeekClient(metrics=metrics, store=db)
        else:
            client = DeepSeekClient(
                api_key=config.deepseek_api_key,
                base_url=config.deepseek_base_url,
                model=config.deepseek_model,
                store=db,
            )

        raw_json, usage = client.chat_json(
            messages=messages,
            trace_type="trader_profiler",
            prompt_version=template.version,
        )
        llm_profile = parse_llm_profile(
            raw_json,
            prompt_version=template.version,
            model=client.model,
            token_usage=usage,
            enforce_filter_rejection=not metrics.filter_verdict.passed,
        )

    report = TraderResearchReport(
        address=address.lower(),
        analyzed_at=reference_now_ts or int(time.time()),
        metrics=metrics,
        top_winning_markets=top_winners,
        top_losing_markets=top_losers,
        open_positions=top_open,
        llm_profile=llm_profile,
    )
    db.save_report(report)
    return report


def run_live_trader_inspection(
    *,
    address: str,
    config: AppConfig,
    constraints: CopyConstraints | None = None,
    use_llm: bool = True,
    fetch_price_history: bool = True,
    prompt_version: str = "v1",
) -> TraderResearchReport:
    """在线端到端调研工作流：拉取 Polymarket 真实数据、补全市场信息与历史价格并调用 DeepSeek。

    Args:
        address: 目标 Polymarket 代理钱包地址。
        config: 全局应用配置。
        constraints: 用户跟单风控约束。
        use_llm: 是否调用真实 DeepSeek 生成定性画像。
        fetch_price_history: 是否拉取前 12 大成交资产的 CLOB 分钟级价格用于精准延迟回测。
        prompt_version: Prompt 模板版本号。

    Returns:
        包含量化指标与 DeepSeek 画像的 `TraderResearchReport`。
    """
    cfg = constraints or CopyConstraints()
    store = SQLiteStore(config.db_path)
    pm = PolymarketClient(timeout=config.http_timeout, store=store)

    trades = pm.fetch_trades(address, max_trades=config.max_trades_per_wallet)
    if trades:
        pm.enrich_markets(trades)

    open_positions = pm.fetch_positions(address)
    closed_positions = pm.fetch_closed_positions(address)

    # Fetch CLOB historical price curves for top traded assets (bounded to keep V0 fast)
    price_histories: dict[str, list[tuple[int, float]]] = {}
    if fetch_price_history and trades:
        asset_bounds: dict[str, tuple[int, int, float]] = {}
        for t in trades:
            if not t.asset_id:
                continue
            prev = asset_bounds.get(t.asset_id)
            if prev is None:
                asset_bounds[t.asset_id] = (t.timestamp, t.timestamp, t.usdc_value)
            else:
                asset_bounds[t.asset_id] = (
                    min(prev[0], t.timestamp),
                    max(prev[1], t.timestamp),
                    prev[2] + t.usdc_value,
                )

        # Sample top 12 assets by volume to avoid excessive CLOB requests in V0
        top_assets = sorted(asset_bounds.items(), key=lambda kv: -kv[1][2])[:12]
        for asset_id, (min_ts, max_ts, _) in top_assets:
            start_ts = max(0, min_ts - 300)
            end_ts = max_ts + max(cfg.sim_delay_seconds * 2, 1800)
            pts = pm.fetch_price_history(asset_id, start_ts=start_ts, end_ts=end_ts, fidelity_minutes=1)
            if pts:
                price_histories[asset_id] = pts

    return run_trader_inspection_from_data(
        address=address,
        trades=trades,
        open_positions=open_positions,
        closed_positions=closed_positions,
        price_histories=price_histories,
        config=config,
        constraints=cfg,
        store=store,
        use_llm=use_llm,
        use_mock_llm=False,
        prompt_version=prompt_version,
    )


def format_report_markdown(report: TraderResearchReport) -> str:
    """将结构化 `TraderResearchReport` 渲染为易读的 Markdown 体检报告。

    Args:
        report: 交易员调研报告对象。

    Returns:
        格式化后的 Markdown 文本，可直接输出到终端或导出为 `.md` 文件。
    """
    m = report.metrics
    v = m.filter_verdict
    lines: list[str] = [
        f"# Polymarket 交易员跟单体检报告",
        f"- **钱包地址**: `{report.address}`",
        f"- **可跟单综合评分**: **{m.copyability_score} / 100**",
        f"- **硬风控结论**: `{'PASS' if v.passed else 'REJECT'}` | 标签: `{v.tag}`",
    ]
    if v.reasons:
        lines.append("- **风控说明**:")
        for r in v.reasons:
            lines.append(f"  - {r}")

    lines.extend(
        [
            "",
            "## 1. 核心量化指标（Python 精确计算）",
            "| 指标 | 数值 |",
            "| :--- | :--- |",
            f"| 成交笔数 / 覆盖市场数 | {m.total_trades} 笔 / {m.unique_markets} 个市场 |",
            f"| 活跃天数 / 日均成交 | {m.active_days} 天 / {m.trades_per_day:.2f} 笔/天 |",
            f"| 累计买入体量 | ${m.total_buy_volume_usd:,.2f} |",
            f"| 原始总收益 / ROI | ${m.total_pnl_usd:,.2f} ({m.overall_roi:.1%}) |",
            f"| **延迟 {m.sim_delay_seconds}s 模拟跟单收益 / ROI** | **${m.delayed_total_pnl_usd:,.2f} ({m.delayed_roi:.1%})** |",
            f"| **延迟收益留存率** | **{m.delay_retention_ratio:.1%}** |",
            f"| 胜率 / 盈亏比 (Profit Factor) | {m.win_rate:.1%} / {m.profit_factor:.2f} |",
            f"| 最大回撤 | ${m.max_drawdown_usd:,.2f} |",
            f"| 中位持仓时长 / 平均入场价 | {m.median_holding_hours:.1f} 小时 / {m.avg_entry_price:.3f} |",
            f"| 双边挂单市场占比 / 单市场利润集中度 | {m.both_sides_market_ratio:.1%} / {m.top_market_profit_share:.1%} |",
            f"| 中位市场流动性 | ${m.median_market_liquidity_usd:,.0f} |",
        ]
    )

    if m.category_breakdown:
        lines.extend(
            [
                "",
                "## 2. 细分板块表现",
                "| 板块 | 市场数 | 胜率 | 净收益 (USD) | ROI |",
                "| :--- | :---: | :---: | :---: | :---: |",
            ]
        )
        for cat, stats in m.category_breakdown.items():
            lines.append(
                f"| {cat} | {int(stats['markets'])} | {stats['win_rate']:.1%} | "
                f"${stats['pnl_usd']:,.2f} | {stats['roi']:.1%} |"
            )

    if report.top_winning_markets:
        lines.extend(["", "## 3. 代表性盈利市场（Top 5）"])
        for item in report.top_winning_markets:
            lines.append(
                f"- [{item.category}] {item.market_title} | 净收益: ${item.net_pnl_usd:,.2f} "
                f"(延迟模拟: ${item.delayed_pnl_usd:,.2f}) | 持仓 {item.holding_hours:.1f}h"
            )

    if report.top_losing_markets:
        lines.extend(["", "## 4. 代表性亏损市场（Top 5）"])
        for item in report.top_losing_markets:
            lines.append(
                f"- [{item.category}] {item.market_title} | 净亏损: ${item.net_pnl_usd:,.2f} | 持仓 {item.holding_hours:.1f}h"
            )

    if report.llm_profile:
        p = report.llm_profile
        lines.extend(
            [
                "",
                f"## 5. DeepSeek 定性画像（`{p.model}` / Prompt `{p.prompt_version}`）",
                f"- **最终建议**: **{p.verdict}**（置信度: `{p.confidence}`）",
                f"- **风格定性**: {p.style_summary}",
                f"- **盈利归因**: {p.edge_hypothesis}",
                "- **核心优势**:",
            ]
        )
        for s in p.strengths:
            lines.append(f"  - {s}")
        lines.append("- **风险红旗**:")
        for rf in p.red_flags:
            lines.append(f"  - {rf}")
        advice = p.copy_advice
        lines.extend(
            [
                "- **跟单执行建议**:",
                f"  - 适合手动跟单: `{advice.get('suitable_for_manual_copy')}`",
                f"  - 建议最大延迟: `{advice.get('max_recommended_delay_seconds')}s` | 单市场仓位上限: `{advice.get('suggested_position_cap_pct')}%`",
                f"  - 建议关注板块: `{', '.join(advice.get('preferred_categories', [])) or '无'}`",
                f"  - 执行纪律: {advice.get('execution_notes', '')}",
            ]
        )
        if p.token_usage:
            lines.append(
                f"- *Trace Token 用量*: prompt={p.token_usage.get('prompt_tokens', 0)}, "
                f"completion={p.token_usage.get('completion_tokens', 0)}, "
                f"total={p.token_usage.get('total_tokens', 0)}"
            )

    return "\n".join(lines)
