"""Deterministic quantitative analysis, anti-pattern filtering, and copy-delay simulation.

Design invariant:
All math (PnL, win rate, drawdown, latency decay, copyability score) is computed
strictly in Python here. The LLM only interprets these verified numbers.
"""

from __future__ import annotations

import bisect
import statistics
import time
from collections import defaultdict

from polymarket_agent.config import CopyConstraints
from polymarket_agent.models import (
    FilterVerdict,
    MarketSummary,
    Position,
    QuantMetrics,
    Trade,
)


def _lookup_delayed_price(
    history: list[tuple[int, float]],
    target_ts: int,
    max_gap_seconds: int = 7200,
) -> float | None:
    """在有序历史价格序列中二分查找 `target_ts` 之后首个市场成交价。

    Args:
        history: 按时间戳升序排列的 `(timestamp, price)` 列表。
        target_ts: 模拟跟单的目标时间戳（原交易时间 + 延迟秒数）。
        max_gap_seconds: 允许匹配价格点的最大时间偏差（秒）。

    Returns:
        命中有效历史价格点时返回价格（0~1），否则返回 `None`。
    """
    if not history:
        return None
    timestamps = [pt[0] for pt in history]
    idx = bisect.bisect_left(timestamps, target_ts)
    if idx < len(history) and history[idx][0] - target_ts <= max_gap_seconds:
        return history[idx][1]
    if idx > 0 and target_ts - history[idx - 1][0] <= max_gap_seconds:
        return history[idx - 1][1]
    return None


def _estimate_fallback_slippage(
    *,
    liquidity_usd: float,
    holding_hours: float,
    delay_seconds: int,
) -> float:
    """在缺少 CLOB 历史价格曲线时，按流动性、持仓时长与延迟估算保守滑点。

    Args:
        liquidity_usd: 市场流动性（美元）。
        holding_hours: 交易员在该市场的中位持仓时长（小时）。
        delay_seconds: 模拟跟单延迟（秒）。

    Returns:
        估算的不利价格偏移量（单位为价格点数，例如 `0.01` 表示 1 美分，封顶 `0.12`）。
    """
    base = 0.006  # 0.6 cents base spread/latency friction
    if delay_seconds >= 300:
        base += 0.008
    elif delay_seconds >= 60:
        base += 0.004

    if holding_hours < 1.0:
        base += 0.025
    elif holding_hours < 4.0:
        base += 0.010

    if 0 < liquidity_usd < 15000:
        base += 0.020
    elif 0 < liquidity_usd < 50000:
        base += 0.008
    return min(base, 0.12)


def _clamp(value: float, low: float, high: float) -> float:
    """将数值限制在 `[low, high]` 闭区间内，防止评分或比率越界。"""
    return max(low, min(high, value))


def analyze_trader(
    *,
    address: str,
    trades: list[Trade],
    open_positions: list[Position],
    closed_positions: list[Position] | None = None,
    price_histories: dict[str, list[tuple[int, float]]] | None = None,
    constraints: CopyConstraints | None = None,
    reference_now_ts: int | None = None,
) -> tuple[QuantMetrics, list[MarketSummary]]:
    """执行交易员全套确定性量化分析：按市场聚合、模拟延迟跟单、硬风控过滤与可跟单打分。

    Args:
        address: 目标交易员钱包地址。
        trades: 历史成交流水列表。
        open_positions: 当前未平仓持仓列表。
        closed_positions: 已结算/已平仓历史仓位列表（优先用于准确计算结算后收益）。
        price_histories: 按 `asset_id` 索引的 CLOB 历史价格序列，用于延迟回测。
        constraints: 用户自定义跟单约束；未传时使用默认 `CopyConstraints()`。
        reference_now_ts: 基准当前时间戳（秒），传入固定值可保证回测与测试可复现。

    Returns:
        `(metrics, market_summaries)` 二元组，分别是整体量化指标卡片和单市场汇总列表。
    """
    cfg = constraints or CopyConstraints()
    histories = price_histories or {}
    closed_list = closed_positions or []
    now_ts = reference_now_ts or int(time.time())

    if not trades:
        empty_verdict = FilterVerdict(
            passed=False,
            tag="ONE_HIT_LOTTERY",
            reasons=["未检索到有效历史成交记录"],
        )
        empty_metrics = QuantMetrics(
            address=address.lower(),
            total_trades=0,
            unique_markets=0,
            active_days=0,
            trades_per_day=0.0,
            total_buy_volume_usd=0.0,
            total_realized_pnl_usd=0.0,
            total_unrealized_pnl_usd=0.0,
            total_pnl_usd=0.0,
            overall_roi=0.0,
            win_rate=0.0,
            profit_factor=0.0,
            max_drawdown_usd=0.0,
            median_holding_hours=0.0,
            avg_entry_price=0.0,
            both_sides_market_ratio=0.0,
            top_market_profit_share=0.0,
            median_market_liquidity_usd=0.0,
            sim_delay_seconds=cfg.sim_delay_seconds,
            delayed_total_pnl_usd=0.0,
            delayed_roi=0.0,
            delay_retention_ratio=0.0,
            category_breakdown={},
            copyability_score=0.0,
            filter_verdict=empty_verdict,
            recent_volume_days=cfg.recent_active_days if cfg.recent_active_days > 0 else 7,
            recent_volume_usd=0.0,
            recent_trades_count=0,
            recent_pnl_days=cfg.recent_pnl_days if cfg.recent_pnl_days > 0 else 30,
            recent_pnl_usd=0.0,
        )
        return empty_metrics, []

    # Index positions by condition_id so realized + unrealized PnL capture settlement payouts
    pos_by_condition: dict[str, list[Position]] = defaultdict(list)
    for pos in open_positions:
        pos_by_condition[pos.condition_id].append(pos)
    for pos in closed_list:
        pos_by_condition[pos.condition_id].append(pos)

    trades_by_condition: dict[str, list[Trade]] = defaultdict(list)
    for t in trades:
        trades_by_condition[t.condition_id].append(t)

    market_summaries: list[MarketSummary] = []
    total_realized_pnl = 0.0
    total_unrealized_pnl = 0.0
    weighted_entry_num = 0.0
    weighted_entry_den = 0.0

    for cid, m_trades in trades_by_condition.items():
        m_trades_sorted = sorted(m_trades, key=lambda x: x.timestamp)
        first_ts = m_trades_sorted[0].timestamp
        last_ts = m_trades_sorted[-1].timestamp

        title = m_trades_sorted[0].market_title
        category = m_trades_sorted[0].category or "Unknown"
        liquidity = max((t.market_liquidity_usd for t in m_trades_sorted), default=0.0)

        buy_trades = [t for t in m_trades_sorted if t.side == "BUY"]
        sell_trades = [t for t in m_trades_sorted if t.side == "SELL"]
        buy_volume = sum(t.usdc_value for t in buy_trades)
        sell_volume = sum(t.usdc_value for t in sell_trades)

        # Detect both-sides market making (buying multiple distinct outcomes in the same market)
        buy_vol_by_outcome: dict[str, float] = defaultdict(float)
        for t in buy_trades:
            buy_vol_by_outcome[t.outcome] += t.usdc_value
        outcomes_traded = sorted({t.outcome for t in m_trades_sorted})

        is_both_sides = False
        if len(buy_vol_by_outcome) >= 2:
            vols = sorted(buy_vol_by_outcome.values(), reverse=True)
            # Both outcomes have meaningful volume (smaller side >= 20% of larger side)
            if vols[0] > 0 and (vols[1] / vols[0]) >= 0.20:
                is_both_sides = True

        # Holding duration estimate
        title_low = title.lower()
        is_ultra_short_market = any(
            k in title_low for k in ("up or down", "5m", "15m", "5-min", "15-min", "next 5", "next 15")
        )
        if buy_trades and sell_trades:
            holding_hours = max(0.02, (sell_trades[-1].timestamp - buy_trades[0].timestamp) / 3600.0)
        elif buy_trades:
            # 只有 BUY 没有 SELL：要么仍在持仓，要么买入后持有至结算（最典型的稳健可跟单波段风格）
            has_open_pos = any(not p.closed for p in pos_by_condition.get(cid, []))
            if has_open_pos:
                end_ref = max(last_ts, now_ts)
                holding_hours = max(0.25, (end_ref - buy_trades[0].timestamp) / 3600.0)
            else:
                span_h = (last_ts - buy_trades[0].timestamp) / 3600.0
                if is_ultra_short_market:
                    holding_hours = max(0.15, span_h)
                else:
                    # 非超短 5m/15m 盘口的“买入持有至结算”不应因单笔建仓(last_ts==first_ts)被误判为 0.25h 高频短线
                    holding_hours = max(12.0, span_h)
        else:
            holding_hours = max(0.05, (last_ts - first_ts) / 3600.0)

        # Average entry price
        m_entry_num = sum(t.price * t.usdc_value for t in buy_trades)
        avg_entry = (m_entry_num / buy_volume) if buy_volume > 0 else 0.0
        weighted_entry_num += m_entry_num
        weighted_entry_den += buy_volume

        # Net PnL from position records when available, else cashflow + mark-to-last-price
        m_positions = pos_by_condition.get(cid, [])
        if m_positions:
            m_realized = sum(p.realized_pnl for p in m_positions)
            m_unrealized = sum(p.unrealized_pnl for p in m_positions)
            net_pnl = m_realized + m_unrealized
            total_realized_pnl += m_realized
            total_unrealized_pnl += m_unrealized
        else:
            # Fallback mark-to-market per outcome
            shares_by_outcome: dict[str, float] = defaultdict(float)
            last_price_by_outcome: dict[str, float] = {}
            for t in m_trades_sorted:
                if t.side == "BUY":
                    shares_by_outcome[t.outcome] += t.size
                else:
                    shares_by_outcome[t.outcome] -= t.size
                last_price_by_outcome[t.outcome] = t.price
            remaining_value = sum(
                max(0.0, sh) * last_price_by_outcome.get(out, 0.0)
                for out, sh in shares_by_outcome.items()
            )
            net_pnl = (sell_volume + remaining_value) - buy_volume
            total_realized_pnl += net_pnl

        # Latency decay simulation: re-price every BUY/SELL at t + sim_delay_seconds
        slippage_cost = 0.0
        for t in m_trades_sorted:
            hist = histories.get(t.asset_id, [])
            delayed_p = _lookup_delayed_price(hist, t.timestamp + cfg.sim_delay_seconds)
            if delayed_p is not None:
                if t.side == "BUY":
                    adverse = max(0.0, delayed_p - t.price)
                else:
                    adverse = max(0.0, t.price - delayed_p)
            else:
                adverse = _estimate_fallback_slippage(
                    liquidity_usd=liquidity,
                    holding_hours=holding_hours,
                    delay_seconds=cfg.sim_delay_seconds,
                )
            slippage_cost += adverse * t.size

        delayed_pnl = net_pnl - slippage_cost
        denom = buy_volume if buy_volume > 0 else max(1.0, sell_volume)
        roi = net_pnl / denom
        delayed_roi = delayed_pnl / denom

        market_summaries.append(
            MarketSummary(
                condition_id=cid,
                market_title=title,
                category=category,
                liquidity_usd=round(liquidity, 2),
                trade_count=len(m_trades_sorted),
                outcomes_traded=outcomes_traded,
                buy_volume_usd=round(buy_volume, 2),
                sell_volume_usd=round(sell_volume, 2),
                net_pnl_usd=round(net_pnl, 2),
                roi=round(roi, 4),
                holding_hours=round(holding_hours, 2),
                first_trade_ts=first_ts,
                last_trade_ts=last_ts,
                avg_entry_price=round(avg_entry, 4),
                delayed_pnl_usd=round(delayed_pnl, 2),
                delayed_roi=round(delayed_roi, 4),
                is_both_sides=is_both_sides,
            )
        )

    # Aggregate portfolio metrics
    unique_markets = len(market_summaries)
    all_ts = [t.timestamp for t in trades]
    span_days = max(1.0, (max(all_ts) - min(all_ts)) / 86400.0)
    active_days = len({int(ts // 86400) for ts in all_ts})
    trades_per_day = len(trades) / max(1.0, span_days)

    total_buy_volume = sum(m.buy_volume_usd for m in market_summaries)
    total_pnl = sum(m.net_pnl_usd for m in market_summaries)
    delayed_total_pnl = sum(m.delayed_pnl_usd for m in market_summaries)

    overall_roi = (total_pnl / total_buy_volume) if total_buy_volume > 0 else 0.0
    delayed_roi = (delayed_total_pnl / total_buy_volume) if total_buy_volume > 0 else 0.0

    if total_pnl > 0:
        delay_retention = _clamp(delayed_total_pnl / total_pnl, -1.0, 1.2)
    else:
        delay_retention = 0.0

    wins = [m for m in market_summaries if m.net_pnl_usd > 0]
    losses = [m for m in market_summaries if m.net_pnl_usd < 0]
    win_rate = len(wins) / unique_markets if unique_markets else 0.0

    gross_profit = sum(m.net_pnl_usd for m in wins)
    gross_loss = abs(sum(m.net_pnl_usd for m in losses))
    if gross_loss > 0:
        profit_factor = gross_profit / gross_loss
    else:
        profit_factor = 9.99 if gross_profit > 0 else 0.0

    # Equity curve max drawdown across markets ordered by last_trade_ts
    cum_pnl = 0.0
    peak_pnl = 0.0
    max_dd = 0.0
    for m in sorted(market_summaries, key=lambda x: x.last_trade_ts):
        cum_pnl += m.net_pnl_usd
        peak_pnl = max(peak_pnl, cum_pnl)
        max_dd = max(max_dd, peak_pnl - cum_pnl)

    holding_list = [m.holding_hours for m in market_summaries]
    median_holding = statistics.median(holding_list) if holding_list else 0.0

    both_sides_count = sum(1 for m in market_summaries if m.is_both_sides)
    both_sides_ratio = both_sides_count / unique_markets if unique_markets else 0.0

    positive_pnls = [m.net_pnl_usd for m in market_summaries if m.net_pnl_usd > 0]
    if gross_profit > 0 and positive_pnls:
        top_market_profit_share = max(positive_pnls) / gross_profit
    else:
        top_market_profit_share = 0.0

    liq_values = [m.liquidity_usd for m in market_summaries if m.liquidity_usd > 0]
    median_liq = statistics.median(liq_values) if liq_values else 0.0

    avg_entry_price = (weighted_entry_num / weighted_entry_den) if weighted_entry_den > 0 else 0.0

    # Category breakdown
    cat_groups: dict[str, list[MarketSummary]] = defaultdict(list)
    for m in market_summaries:
        cat_groups[m.category].append(m)
    category_breakdown: dict[str, dict[str, float]] = {}
    for cat, items in sorted(cat_groups.items(), key=lambda kv: -len(kv[1])):
        cat_wins = sum(1 for x in items if x.net_pnl_usd > 0)
        cat_pnl = sum(x.net_pnl_usd for x in items)
        cat_vol = sum(x.buy_volume_usd for x in items)
        category_breakdown[cat] = {
            "markets": float(len(items)),
            "win_rate": round(cat_wins / len(items), 4),
            "pnl_usd": round(cat_pnl, 2),
            "roi": round(cat_pnl / cat_vol, 4) if cat_vol > 0 else 0.0,
        }

    # Recent activity volume & recent PnL window calculations
    vol_window_days = cfg.recent_active_days if cfg.recent_active_days > 0 else 7
    vol_cutoff_ts = now_ts - vol_window_days * 86400
    recent_vol_trades = [t for t in trades if t.timestamp >= vol_cutoff_ts]
    recent_trades_count = len(recent_vol_trades)
    recent_volume_usd = sum(t.usdc_value for t in recent_vol_trades)

    pnl_window_days = cfg.recent_pnl_days if cfg.recent_pnl_days > 0 else 30
    pnl_cutoff_ts = now_ts - pnl_window_days * 86400
    recent_pnl_usd = sum(m.net_pnl_usd for m in market_summaries if m.last_trade_ts >= pnl_cutoff_ts)

    # --- Hard anti-pattern filters ---
    reasons: list[str] = []
    tag = "COPYABLE"

    if cfg.recent_active_days > 0:
        min_vol_req = max(0.0, float(cfg.min_recent_volume_usd))
        if recent_trades_count == 0 or recent_volume_usd <= 0.0:
            tag = "INACTIVE_RECENT"
            reasons.append(
                f"近 {vol_window_days} 天无有效交易量（成交 0 笔，$0.00），不满足近期活跃要求"
            )
        elif min_vol_req > 0.0 and recent_volume_usd < min_vol_req:
            tag = "INACTIVE_RECENT"
            reasons.append(
                f"近 {vol_window_days} 天交易量不足：${recent_volume_usd:,.2f}（要求 >= ${min_vol_req:,.2f}）"
            )

    if cfg.require_positive_recent_pnl and cfg.recent_pnl_days > 0:
        if recent_pnl_usd <= 0.0:
            if tag == "COPYABLE":
                tag = "RECENT_LOSS"
            reasons.append(
                f"近 {pnl_window_days} 天净收益未达正值：${recent_pnl_usd:,.2f}（要求近 {pnl_window_days} 天收益 > 0）"
            )

    if both_sides_ratio > cfg.max_both_sides_ratio:
        tag = "MM_BOT"
        reasons.append(
            f"疑似做市/双边吃点差账号：{both_sides_ratio:.0%} 的市场同时买入多方向（阈值 {cfg.max_both_sides_ratio:.0%}）"
        )
    if trades_per_day > cfg.max_trades_per_day:
        if tag == "COPYABLE":
            tag = "HIGH_FREQ"
        reasons.append(
            f"日均成交频率过高：{trades_per_day:.1f} 笔/天（阈值 {cfg.max_trades_per_day:.1f}）"
        )
    if median_holding < cfg.min_median_holding_hours:
        if tag == "COPYABLE":
            tag = "HIGH_FREQ"
        reasons.append(
            f"中位持仓时长过短：{median_holding:.2f} 小时（阈值 {cfg.min_median_holding_hours:.1f} 小时），跟单易被甩下车"
        )
    if unique_markets < cfg.min_markets:
        if tag == "COPYABLE":
            tag = "ONE_HIT_LOTTERY"
        reasons.append(
            f"样本市场数不足：仅参与 {unique_markets} 个市场（要求 >= {cfg.min_markets} 个）"
        )
    if total_pnl > 0 and top_market_profit_share > cfg.max_single_market_profit_share:
        if tag == "COPYABLE":
            tag = "ONE_HIT_LOTTERY"
        reasons.append(
            f"收益高度集中于单笔押注：最大单一市场贡献了 {top_market_profit_share:.0%} 的毛利润（阈值 {cfg.max_single_market_profit_share:.0%}）"
        )
    if 0 < median_liq < cfg.min_market_liquidity_usd:
        if tag == "COPYABLE":
            tag = "LOW_LIQUIDITY"
        reasons.append(
            f"偏好极低流动性盘口：中位流动性仅 ${median_liq:,.0f}（阈值 ${cfg.min_market_liquidity_usd:,.0f}），跟单滑点大"
        )
    if total_pnl <= 0:
        if tag == "COPYABLE":
            tag = "NEGATIVE_EDGE"
        reasons.append(f"历史总净收益为负：${total_pnl:,.2f}")
    elif delayed_total_pnl <= 0 or delay_retention < 0.25:
        if tag == "COPYABLE":
            tag = "HIGH_SLIPPAGE"
        reasons.append(
            f"延迟 {cfg.sim_delay_seconds}s 跟单衰减过重：原收益 ${total_pnl:,.2f} -> 模拟跟单收益 ${delayed_total_pnl:,.2f}（留存率 {delay_retention:.0%}）"
        )

    passed = len(reasons) == 0

    # --- Copyability Score (0 ~ 100) ---
    # 1. Delayed ROI (30 pts): 0% -> 0, 25%+ -> 30
    score_roi = _clamp(delayed_roi / 0.25, 0.0, 1.0) * 30.0
    # 2. Delay retention (25 pts): 0.2 -> 0, 0.9+ -> 25
    score_retention = _clamp((delay_retention - 0.20) / 0.70, 0.0, 1.0) * 25.0
    # 3. Win rate & profit factor (20 pts)
    score_win = _clamp((win_rate - 0.35) / 0.40, 0.0, 1.0) * 10.0
    score_pf = _clamp((profit_factor - 1.0) / 2.0, 0.0, 1.0) * 10.0
    # 4. Sample breadth & diversification (15 pts)
    score_breadth = _clamp(unique_markets / 25.0, 0.0, 1.0) * 8.0
    score_div = _clamp((0.80 - top_market_profit_share) / 0.60, 0.0, 1.0) * 7.0
    # 5. Liquidity & holding comfort (10 pts)
    liq_norm = 1.0 if median_liq <= 0 else _clamp(median_liq / 150000.0, 0.0, 1.0)
    hold_norm = _clamp(median_holding / 48.0, 0.0, 1.0)
    score_comfort = liq_norm * 5.0 + hold_norm * 5.0

    raw_score = score_roi + score_retention + score_win + score_pf + score_breadth + score_div + score_comfort
    if not passed:
        final_score = round(min(raw_score, 45.0), 1)
    else:
        final_score = round(_clamp(raw_score, 0.0, 100.0), 1)
        if final_score < 60.0:
            tag = "WATCH"
            reasons.append("通过硬性风控过滤，但综合可跟单分偏中等，建议先观察")

    verdict = FilterVerdict(passed=passed, tag=tag, reasons=reasons)

    metrics = QuantMetrics(
        address=address.lower(),
        total_trades=len(trades),
        unique_markets=unique_markets,
        active_days=active_days,
        trades_per_day=round(trades_per_day, 2),
        total_buy_volume_usd=round(total_buy_volume, 2),
        total_realized_pnl_usd=round(total_realized_pnl, 2),
        total_unrealized_pnl_usd=round(total_unrealized_pnl, 2),
        total_pnl_usd=round(total_pnl, 2),
        overall_roi=round(overall_roi, 4),
        win_rate=round(win_rate, 4),
        profit_factor=round(min(profit_factor, 99.99), 2),
        max_drawdown_usd=round(max_dd, 2),
        median_holding_hours=round(median_holding, 2),
        avg_entry_price=round(avg_entry_price, 4),
        both_sides_market_ratio=round(both_sides_ratio, 4),
        top_market_profit_share=round(top_market_profit_share, 4),
        median_market_liquidity_usd=round(median_liq, 2),
        sim_delay_seconds=cfg.sim_delay_seconds,
        delayed_total_pnl_usd=round(delayed_total_pnl, 2),
        delayed_roi=round(delayed_roi, 4),
        delay_retention_ratio=round(delay_retention, 4),
        category_breakdown=category_breakdown,
        copyability_score=final_score,
        filter_verdict=verdict,
        recent_volume_days=vol_window_days,
        recent_volume_usd=round(recent_volume_usd, 2),
        recent_trades_count=recent_trades_count,
        recent_pnl_days=pnl_window_days,
        recent_pnl_usd=round(recent_pnl_usd, 2),
    )

    return metrics, market_summaries


def sample_representative_markets(
    market_summaries: list[MarketSummary], top_n: int = 5
) -> tuple[list[MarketSummary], list[MarketSummary]]:
    """抽取盈利最高和亏损最大的代表性市场样本，避免将上千条原始记录塞爆 LLM 上下文。

    Args:
        market_summaries: 全量单市场汇总列表。
        top_n: 盈利与亏损各自抽取的条数上限，默认各 5 条。

    Returns:
        `(top_winners, top_losers)` 二元组。
    """
    winners = sorted(
        [m for m in market_summaries if m.net_pnl_usd > 0],
        key=lambda x: x.net_pnl_usd,
        reverse=True,
    )[:top_n]
    losers = sorted(
        [m for m in market_summaries if m.net_pnl_usd < 0],
        key=lambda x: x.net_pnl_usd,
    )[:top_n]
    return winners, losers
