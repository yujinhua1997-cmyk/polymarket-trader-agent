"""V1 批量海选工作流编排引擎（显式状态机 + Checkpoint 持久化 + Human-in-the-Loop 复核门禁）。"""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from typing import Any, Callable

from polymarket_agent.clients.deepseek import DeepSeekAPIError, DeepSeekClient
from polymarket_agent.clients.polymarket import PolymarketAPIError, PolymarketClient
from polymarket_agent.config import AppConfig, CopyConstraints
from polymarket_agent.demo_data import get_demo_cases
from polymarket_agent.prompts.loader import (
    load_prompt_template,
    parse_comparison_json,
    parse_intent_json,
    parse_llm_profile,
)
from polymarket_agent.storage.sqlite_store import SQLiteStore
from polymarket_agent.workflows.inspect_trader import (
    run_live_trader_inspection,
    run_trader_inspection_from_data,
)

# 工作流状态机标准节点定义（前端据此渲染实时节点进度图）
BATCH_WORKFLOW_NODES: list[dict[str, str]] = [
    {"id": "parse_intent", "label": "1. 意图解析"},
    {"id": "fetch_candidates", "label": "2. 拉取候选池"},
    {"id": "analyze_batch", "label": "3. 量化筛选与画像"},
    {"id": "human_review", "label": "4. 人工复核 (HITL)"},
    {"id": "compare_portfolio", "label": "5. 组合对比研报"},
]


class TaskCancelledError(RuntimeError):
    """当用户在后台任务运行期间主动触发取消信号时抛出的内部控制异常。"""


def _deterministic_intent_parse(user_goal: str, defaults: dict[str, Any]) -> dict[str, Any]:
    """无 LLM 时的规则兜底意图解析器，从自然语言关键词提取延迟与赛道偏好。

    Args:
        user_goal: 用户输入的自然语言海选目标。
        defaults: 前端或接口传入的默认筛选参数。

    Returns:
        结构化筛选参数字典。
    """
    text = (user_goal or "").lower()
    delay = int(defaults.get("sim_delay_seconds", 60))
    min_hold = float(defaults.get("min_median_holding_hours", 2.0))
    if "手动" in text or "manual" in text:
        delay = max(delay, 60)
        min_hold = max(min_hold, 4.0)
    elif "自动" in text or "机器人" in text or "bot" in text:
        delay = min(delay, 30)

    preferred_cats: list[str] = list(defaults.get("preferred_categories") or [])
    if not preferred_cats:
        if "政治" in text or "politic" in text:
            preferred_cats.append("Politics")
        if "宏观" in text or "macro" in text or "利率" in text:
            preferred_cats.append("Macro")
        if "加密" in text or "crypto" in text or "btc" in text:
            preferred_cats.append("Crypto")
        if "体育" in text or "sport" in text:
            preferred_cats.append("Sports")

    lb_cat = str(defaults.get("leaderboard_category") or "OVERALL").upper()
    if lb_cat == "OVERALL" and len(preferred_cats) == 1:
        mapping = {"Politics": "POLITICS", "Crypto": "CRYPTO", "Sports": "SPORTS"}
        lb_cat = mapping.get(preferred_cats[0], "OVERALL")

    return {
        "capital_usd": float(defaults.get("capital_usd", 5000.0)),
        "sim_delay_seconds": delay,
        "min_median_holding_hours": min_hold,
        "min_market_liquidity_usd": float(defaults.get("min_market_liquidity_usd", 20000.0)),
        "preferred_categories": preferred_cats,
        "leaderboard_category": lb_cat,
        "summary": f"资金 ${float(defaults.get('capital_usd', 5000.0)):,.0f} | 模拟延迟 {delay}s | 最小持仓 {min_hold}h",
    }


def _deterministic_portfolio_compare(
    selected_items: list[dict[str, Any]],
    constraints: dict[str, Any],
) -> dict[str, Any]:
    """无 LLM 时的规则兜底组合对比器，按可跟单评分加权给出资金配比与风险提示。

    Args:
        selected_items: 用户勾选的候选交易员精简报告列表。
        constraints: 当前任务的筛选约束字典。

    Returns:
        符合 `portfolio_comparator_v1` Schema 的结构化对比字典。
    """
    if not selected_items:
        return {
            "executive_summary": "未选择任何候选交易员，暂无组合配置建议。",
            "recommended_allocation": [],
            "complementarity_analysis": "请至少选择 1 名通过风控的候选交易员。",
            "portfolio_red_flags": ["当前未选入候选人"],
            "execution_playbook": ["建议返回初筛榜单勾选可跟单分 >= 60 的交易员。"],
        }

    total_score = sum(max(1.0, float(x["metrics"]["copyability_score"])) for x in selected_items)
    allocations: list[dict[str, Any]] = []
    all_cats: list[str] = []

    for item in selected_items:
        m = item["metrics"]
        score = float(m["copyability_score"])
        weight = round((max(1.0, score) / total_score) * 100, 1)
        cats = m.get("category_breakdown") or {}
        good_cats = [k for k, v in cats.items() if float(v.get("pnl_usd", 0)) > 0]
        bad_cats = [k for k, v in cats.items() if float(v.get("pnl_usd", 0)) < 0]
        all_cats.extend(good_cats)
        allocations.append(
            {
                "address": item["address"],
                "label": item.get("display_name") or item["address"][:10],
                "weight_pct": weight,
                "rationale": (
                    f"可跟单分 {score:.1f}，延迟 {m['sim_delay_seconds']}s 留存率 "
                    f"{m['delay_retention_ratio']:.0%}，胜率 {m['win_rate']:.0%}，"
                    f"优势板块：{', '.join(good_cats) or '多板块'}。"
                ),
                "avoid_categories": bad_cats,
            }
        )

    unique_cats = sorted(set(all_cats))
    delay_sec = int(constraints.get("sim_delay_seconds", 60))
    return {
        "executive_summary": (
            f"本次对比共纳入 {len(selected_items)} 位交易员，覆盖 {', '.join(unique_cats) or '多板块'}，"
            "按可跟单评分加权分配跟单预算，可有效降低单一事件黑天鹅风险。"
        ),
        "recommended_allocation": allocations,
        "complementarity_analysis": (
            f"入选交易员主要优势集中在 {', '.join(unique_cats) or '不同赛道'}。"
            "若多位交易员同时押注同一热门政治或宏观事件，需在组合层面限制单一市场总敞口。"
        ),
        "portfolio_red_flags": [
            "若多位交易员在同一市场同向开仓，实际集中度会高于单人配比，需人工合并去重。",
            "预测市场临近结算日流动性波动大，避免在极端赔率（>0.92 或 <0.08）追单。",
        ],
        "execution_playbook": [
            f"严格控制跟单延迟在 {delay_sec}s 内，滑点超过 2 美分时直接放弃该笔跟单。",
            "单个市场跨交易员合并仓位不超过总跟单资金的 8%。",
            "每周复查一次观察池，若某交易员连续出现风格漂移或双边挂单占比上升则立即移出。",
        ],
    }


def _build_compact_candidate_card(
    *,
    address: str,
    display_name: str,
    report_dict: dict[str, Any],
) -> dict[str, Any]:
    """将完整报告压缩为前端候选表与组合对比所需的精简结构，防止 Checkpoint 体积膨胀。

    Args:
        address: 交易员钱包地址。
        display_name: 展示名称或排行榜用户名。
        report_dict: `TraderResearchReport.to_dict()` 输出字典。

    Returns:
        精简后的候选人摘要对象（保留完整 metrics、llm_profile 与代表性市场）。
    """
    return {
        "address": address.lower(),
        "display_name": display_name,
        "metrics": report_dict["metrics"],
        "top_winning_markets": report_dict.get("top_winning_markets", [])[:3],
        "top_losing_markets": report_dict.get("top_losing_markets", [])[:3],
        "open_positions": report_dict.get("open_positions", [])[:5],
        "llm_profile": report_dict.get("llm_profile"),
    }


class BatchScanWorkflow:
    """V1 批量海选交易员状态图工作流（支持 Checkpoint 恢复、取消信号与 HITL 人工复核）。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: SQLiteStore,
        emit_event: Callable[[str, str, str, dict[str, Any] | None], None],
        is_cancelled: Callable[[], bool],
    ) -> None:
        """初始化批量海选工作流执行器。

        Args:
            config: 全局应用配置。
            store: SQLite 持久化仓库。
            emit_event: 回调函数 `(event_type, node, message, payload)`，用于写库并推送 SSE。
            is_cancelled: 无参回调函数，返回 `True` 表示用户已取消任务。
        """
        self.config = config
        self.store = store
        self.emit_event = emit_event
        self.is_cancelled = is_cancelled

    def _check_cancel(self) -> None:
        """检查取消标志，若已被取消则立即抛出 `TaskCancelledError` 中断后续节点。"""
        if self.is_cancelled():
            raise TaskCancelledError("任务已被用户手动取消")

    def run_until_review_or_done(self, task_id: str, params: dict[str, Any]) -> None:
        """从头执行工作流节点 1~3，并在节点 4 根据 `require_human_review` 暂停等待人工复核或直接完成。

        Args:
            task_id: 当前异步任务 ID。
            params: 前端提交的任务参数字典（目标文案、数据源、延迟、资金、是否启用 DeepSeek 等）。
        """
        checkpoint: dict[str, Any] = {
            "completed_nodes": [],
            "parsed_constraints": {},
            "candidates_meta": [],
            "candidate_cards": [],
            "selected_addresses": [],
        }

        # --- Node 1: parse_intent ---
        self._check_cancel()
        self.store.update_task(task_id, status="running", current_node="parse_intent")
        self.emit_event("node_enter", "parse_intent", "开始解析海选需求与跟单约束...", None)

        use_deepseek = bool(params.get("use_deepseek", False)) and bool(
            self.config.deepseek_api_key and not self.config.deepseek_api_key.startswith("sk-your-")
        )
        user_goal = str(params.get("user_goal") or "").strip()
        defaults = {
            "capital_usd": float(params.get("capital_usd", 5000.0)),
            "sim_delay_seconds": int(params.get("sim_delay_seconds", 60)),
            "min_median_holding_hours": float(params.get("min_median_holding_hours", 2.0)),
            "min_market_liquidity_usd": float(params.get("min_market_liquidity_usd", 20000.0)),
            "preferred_categories": params.get("preferred_categories") or [],
            "leaderboard_category": str(params.get("leaderboard_category") or "OVERALL"),
        }

        if use_deepseek and user_goal:
            try:
                tpl = load_prompt_template(self.config.prompts_dir, "intent_parser", "v1")
                msgs = tpl.render_messages({"user_goal": user_goal, "defaults_json": defaults})
                client = DeepSeekClient(
                    api_key=self.config.deepseek_api_key,
                    base_url=self.config.deepseek_base_url,
                    model=self.config.deepseek_model,
                    store=self.store,
                )
                raw_json, usage = client.chat_json(
                    messages=msgs,
                    trace_type="intent_parser",
                    prompt_version=tpl.version,
                    temperature=0.1,
                )
                parsed = parse_intent_json(raw_json, defaults)
                self.emit_event(
                    "node_info",
                    "parse_intent",
                    f"DeepSeek 意图解析完成：{parsed['summary']}（tokens={usage.get('total_tokens', 0)}）",
                    {"parsed_constraints": parsed},
                )
            except (DeepSeekAPIError, ValueError, json.JSONDecodeError) as exc:
                parsed = _deterministic_intent_parse(user_goal, defaults)
                self.emit_event(
                    "node_warn",
                    "parse_intent",
                    f"DeepSeek 意图解析降级为规则模式（原因：{exc}）",
                    {"parsed_constraints": parsed},
                )
        else:
            parsed = _deterministic_intent_parse(user_goal, defaults)
            self.emit_event(
                "node_info",
                "parse_intent",
                f"规则意图解析完成：{parsed['summary']}",
                {"parsed_constraints": parsed},
            )

        checkpoint["parsed_constraints"] = parsed
        checkpoint["completed_nodes"].append("parse_intent")
        self.store.update_task(task_id, checkpoint=checkpoint)

        # --- Node 2: fetch_candidates ---
        self._check_cancel()
        self.store.update_task(task_id, current_node="fetch_candidates")
        source = str(params.get("source") or "demo_pool")
        limit = max(1, min(int(params.get("candidate_limit", 6)), 60))
        self.emit_event("node_enter", "fetch_candidates", f"正在从数据源 [{source}] 拉取候选交易员池...", None)

        candidates_meta: list[dict[str, Any]] = []
        demo_cases = get_demo_cases()

        if source == "demo_pool":
            for idx, (key, case) in enumerate(list(demo_cases.items())[:limit], start=1):
                candidates_meta.append(
                    {
                        "rank": idx,
                        "address": case.address,
                        "display_name": f"{case.key} ({case.label.split('（')[0]})",
                        "demo_key": key,
                    }
                )
        elif source == "custom_addresses":
            raw_addrs = params.get("addresses") or []
            raw_labels = params.get("address_labels") or {}
            label_map = {str(k).strip().lower(): str(v).strip() for k, v in raw_labels.items()} if isinstance(raw_labels, dict) else {}
            for idx, addr in enumerate(raw_addrs[:limit], start=1):
                clean = str(addr).strip().lower()
                if clean.startswith("0x") and len(clean) >= 10:
                    label = label_map.get(clean) or f"Wallet #{idx} ({clean[:10]}...)"
                    candidates_meta.append(
                        {"rank": idx, "address": clean, "display_name": label}
                    )
        else:
            # leaderboard live API
            pm = PolymarketClient(timeout=self.config.http_timeout, store=self.store)
            try:
                lb_rows = pm.fetch_leaderboard(
                    limit=limit,
                    time_period=str(params.get("time_period") or "MONTH"),
                    category=parsed.get("leaderboard_category", "OVERALL"),
                )
                for row in lb_rows:
                    candidates_meta.append(
                        {
                            "rank": row["rank"],
                            "address": row["address"],
                            "display_name": f"#{row['rank']} {row['username']}",
                            "leaderboard_pnl": row["leaderboard_pnl"],
                        }
                    )
            except PolymarketAPIError as exc:
                raise RuntimeError(f"拉取 Polymarket 排行榜失败：{exc}") from exc

        if not candidates_meta:
            raise RuntimeError("未获取到任何候选钱包地址，请检查数据源或输入的钱包地址格式。")

        checkpoint["candidates_meta"] = candidates_meta
        checkpoint["completed_nodes"].append("fetch_candidates")
        self.store.update_task(
            task_id,
            progress_current=0,
            progress_total=len(candidates_meta),
            checkpoint=checkpoint,
        )
        self.emit_event(
            "node_info",
            "fetch_candidates",
            f"候选池就绪，共 {len(candidates_meta)} 位交易员进入量化体检阶段。",
            {"count": len(candidates_meta)},
        )

        # --- Node 3: analyze_batch ---
        self._check_cancel()
        self.store.update_task(task_id, current_node="analyze_batch")
        self.emit_event("node_enter", "analyze_batch", "开始逐个执行量化指标计算、延迟模拟与风控拦截...", None)

        constraints = CopyConstraints(
            capital_usd=float(parsed["capital_usd"]),
            sim_delay_seconds=int(params.get("sim_delay_seconds") if params.get("lock_constraints") else parsed["sim_delay_seconds"]),
            min_median_holding_hours=float(
                params.get("min_median_holding_hours")
                if params.get("lock_constraints")
                else parsed["min_median_holding_hours"]
            ),
            min_market_liquidity_usd=float(
                params.get("min_market_liquidity_usd")
                if params.get("lock_constraints")
                else parsed["min_market_liquidity_usd"]
            ),
            max_trades_per_day=float(params.get("max_trades_per_day", 40.0)),
        )

        candidate_cards: list[dict[str, Any]] = []
        passed_count = 0
        total = len(candidates_meta)
        llm_profile_budget = int(params.get("max_llm_profiles", 5))
        llm_profile_used = 0

        for idx, meta in enumerate(candidates_meta, start=1):
            self._check_cancel()
            addr = meta["address"]
            name = meta["display_name"]
            self.emit_event(
                "progress",
                "analyze_batch",
                f"[{idx}/{total}] 正在分析 {name} ({addr[:10]}...)...",
                {"current": idx - 1, "total": total, "address": addr},
            )

            try:
                if source == "demo_pool" and meta.get("demo_key") in demo_cases:
                    case = demo_cases[meta["demo_key"]]
                    # 演示池节奏微延迟，让前端 SSE 进度流清晰可见
                    if params.get("simulate_pacing", True):
                        time.sleep(0.25)
                    should_call_live_llm = use_deepseek and (llm_profile_used < llm_profile_budget)
                    report = run_trader_inspection_from_data(
                        address=case.address,
                        trades=case.trades,
                        open_positions=case.open_positions,
                        closed_positions=case.closed_positions,
                        price_histories=case.price_histories,
                        config=self.config,
                        constraints=constraints,
                        store=self.store,
                        use_llm=True,
                        use_mock_llm=not should_call_live_llm,
                        reference_now_ts=case.reference_now_ts,
                    )
                    if should_call_live_llm:
                        llm_profile_used += 1
                else:
                    # 在线真实地址：批量模式默认每个钱包拉取最近 400 笔成交，兼顾样本充分性与稳定性
                    batch_max_trades = int(params.get("max_trades_per_wallet") or min(self.config.max_trades_per_wallet, 400))
                    batch_cfg = AppConfig(
                        deepseek_api_key=self.config.deepseek_api_key,
                        deepseek_base_url=self.config.deepseek_base_url,
                        deepseek_model=self.config.deepseek_model,
                        db_path=self.config.db_path,
                        http_timeout=self.config.http_timeout,
                        max_trades_per_wallet=batch_max_trades,
                        prompts_dir=self.config.prompts_dir,
                    )
                    report = run_live_trader_inspection(
                        address=addr,
                        config=batch_cfg,
                        constraints=constraints,
                        use_llm=False,
                        fetch_price_history=bool(params.get("fetch_price_history", True)),
                    )
                    if (
                        use_deepseek
                        and report.metrics.filter_verdict.passed
                        and llm_profile_used < llm_profile_budget
                    ):
                        # 仅对通过风控的高质量候选人复用已算量化结果补跑 DeepSeek 画像
                        tpl = load_prompt_template(self.config.prompts_dir, "trader_profiler", "v1")
                        msgs = tpl.render_messages(
                            {
                                "constraints_json": asdict(constraints),
                                "metrics_json": report.metrics.to_dict(),
                                "top_winners_json": [m.to_dict() for m in report.top_winning_markets],
                                "top_losers_json": [m.to_dict() for m in report.top_losing_markets],
                                "open_positions_json": [p.to_dict() for p in report.open_positions],
                            }
                        )
                        ds_client = DeepSeekClient(
                            api_key=self.config.deepseek_api_key,
                            base_url=self.config.deepseek_base_url,
                            model=self.config.deepseek_model,
                            store=self.store,
                        )
                        raw_p, usage_p = ds_client.chat_json(
                            messages=msgs,
                            trace_type="trader_profiler",
                            prompt_version=tpl.version,
                        )
                        report.llm_profile = parse_llm_profile(
                            raw_p,
                            prompt_version=tpl.version,
                            model=ds_client.model,
                            token_usage=usage_p,
                            enforce_filter_rejection=not report.metrics.filter_verdict.passed,
                        )
                        self.store.save_report(report)
                        llm_profile_used += 1

                card = _build_compact_candidate_card(
                    address=addr,
                    display_name=name,
                    report_dict=report.to_dict(),
                )
                candidate_cards.append(card)
                fv = report.metrics.filter_verdict
                if fv.passed:
                    passed_count += 1
                status_word = "通过风控" if fv.passed else f"拦截({fv.tag})"
                self.emit_event(
                    "candidate_done",
                    "analyze_batch",
                    f"[{idx}/{total}] {name} -> {status_word} | 可跟单分 {report.metrics.copyability_score:.1f} | 延迟收益 ${report.metrics.delayed_total_pnl_usd:,.2f}",
                    {"current": idx, "total": total, "card": card},
                )
            except TaskCancelledError:
                raise
            except Exception as exc:
                self.emit_event(
                    "candidate_error",
                    "analyze_batch",
                    f"[{idx}/{total}] {name} 采集或分析失败，已跳过：{exc}",
                    {"current": idx, "total": total, "address": addr},
                )

            # 每处理完一个候选人立即刷新 Checkpoint，实现增量断点保护
            checkpoint["candidate_cards"] = candidate_cards
            self.store.update_task(
                task_id,
                progress_current=idx,
                progress_total=total,
                checkpoint=checkpoint,
            )

        # 按“是否通过风控优先 + 可跟单分降序”排序
        candidate_cards.sort(
            key=lambda c: (
                1 if c["metrics"]["filter_verdict"]["passed"] else 0,
                float(c["metrics"]["copyability_score"]),
            ),
            reverse=True,
        )
        recommended_addrs = [
            c["address"] for c in candidate_cards if c["metrics"]["filter_verdict"]["passed"]
        ][:3]

        checkpoint["candidate_cards"] = candidate_cards
        checkpoint["recommended_addresses"] = recommended_addrs
        checkpoint["completed_nodes"].append("analyze_batch")
        self.store.update_task(task_id, checkpoint=checkpoint)

        # --- Node 4: human_review (HITL 人工复核门禁) ---
        require_review = bool(params.get("require_human_review", True))
        if require_review:
            self.store.update_task(
                task_id,
                status="waiting_review",
                current_node="human_review",
                checkpoint=checkpoint,
            )
            self.emit_event(
                "waiting_review",
                "human_review",
                f"初筛完成！共 {len(candidate_cards)} 位交易员，其中 {passed_count} 位通过硬风控。请人工勾选要深度对比的候选人并继续工作流。",
                {
                    "passed_count": passed_count,
                    "total_count": len(candidate_cards),
                    "recommended_addresses": recommended_addrs,
                },
            )
            return

        # 若无需人工暂停，直接自动选择推荐名单进入节点 5
        auto_selected = recommended_addrs or [c["address"] for c in candidate_cards[:2]]
        self.resume_after_review(task_id, auto_selected)

    def resume_after_review(self, task_id: str, selected_addresses: list[str]) -> None:
        """从 SQLite Checkpoint 恢复工作流，执行节点 5（多交易员组合横向对比研报）并完结任务。

        Args:
            task_id: 处于 `waiting_review` 或自动续跑状态的任务 ID。
            selected_addresses: 人工复核勾选的候选交易员钱包地址列表。
        """
        task = self.store.get_task(task_id)
        if not task:
            raise RuntimeError(f"任务不存在: {task_id}")

        checkpoint = dict(task.get("checkpoint") or {})
        params = dict(task.get("params") or {})
        cards: list[dict[str, Any]] = list(checkpoint.get("candidate_cards") or [])
        selected_set = {a.strip().lower() for a in selected_addresses if a.strip()}
        selected_cards = [c for c in cards if c["address"].lower() in selected_set]

        if not selected_cards:
            raise RuntimeError("请至少勾选 1 位候选交易员再继续生成组合对比研报。")

        self._check_cancel()
        if "human_review" not in checkpoint.get("completed_nodes", []):
            checkpoint.setdefault("completed_nodes", []).append("human_review")
        checkpoint["selected_addresses"] = [c["address"] for c in selected_cards]

        self.store.update_task(
            task_id,
            status="running",
            current_node="compare_portfolio",
            checkpoint=checkpoint,
        )
        self.emit_event(
            "node_enter",
            "compare_portfolio",
            f"人工复核已确认 {len(selected_cards)} 位候选人，正在生成横向对比与组合跟单方案...",
            {"selected_addresses": checkpoint["selected_addresses"]},
        )

        use_deepseek = bool(params.get("use_deepseek", False)) and bool(
            self.config.deepseek_api_key and not self.config.deepseek_api_key.startswith("sk-your-")
        )
        parsed_constraints = checkpoint.get("parsed_constraints") or {}

        # 为控制上下文体积，只向 DeepSeek 传入精简指标与已有画像摘要
        compact_for_llm = [
            {
                "address": c["address"],
                "display_name": c["display_name"],
                "metrics": c["metrics"],
                "llm_profile_summary": {
                    "verdict": (c.get("llm_profile") or {}).get("verdict"),
                    "style_summary": (c.get("llm_profile") or {}).get("style_summary"),
                    "red_flags": (c.get("llm_profile") or {}).get("red_flags", []),
                },
            }
            for c in selected_cards
        ]

        model_used = "deterministic-fallback"
        token_usage: dict[str, int] = {}

        if use_deepseek:
            try:
                tpl = load_prompt_template(self.config.prompts_dir, "portfolio_comparator", "v1")
                msgs = tpl.render_messages(
                    {
                        "constraints_json": parsed_constraints,
                        "selected_traders_json": compact_for_llm,
                    }
                )
                client = DeepSeekClient(
                    api_key=self.config.deepseek_api_key,
                    base_url=self.config.deepseek_base_url,
                    model=self.config.deepseek_model,
                    store=self.store,
                )
                raw_json, token_usage = client.chat_json(
                    messages=msgs,
                    trace_type="portfolio_comparator",
                    prompt_version=tpl.version,
                    temperature=0.2,
                )
                comparison = parse_comparison_json(raw_json)
                model_used = self.config.deepseek_model
            except (DeepSeekAPIError, ValueError, json.JSONDecodeError) as exc:
                comparison = _deterministic_portfolio_compare(selected_cards, parsed_constraints)
                self.emit_event(
                    "node_warn",
                    "compare_portfolio",
                    f"DeepSeek 组合对比调用异常，已自动切换规则兜底方案：{exc}",
                    None,
                )
        else:
            comparison = _deterministic_portfolio_compare(selected_cards, parsed_constraints)

        checkpoint.setdefault("completed_nodes", []).append("compare_portfolio")
        final_result = {
            "parsed_constraints": parsed_constraints,
            "candidates": cards,
            "selected_addresses": checkpoint["selected_addresses"],
            "comparison": comparison,
            "comparison_meta": {
                "model": model_used,
                "token_usage": token_usage,
                "completed_at": int(time.time()),
            },
        }
        self.store.update_task(
            task_id,
            status="completed",
            current_node="completed",
            checkpoint=checkpoint,
            result=final_result,
        )
        self.emit_event(
            "completed",
            "compare_portfolio",
            f"组合对比研报生成完成（模型：{model_used}）！",
            {"model": model_used, "token_usage": token_usage},
        )
