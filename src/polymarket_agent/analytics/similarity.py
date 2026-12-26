"""交易员多维画像向量化与确定性相似度计算引擎（供批量海选“以人找人”模式使用）。"""

from __future__ import annotations

import math
from typing import Any

from polymarket_agent.prompts.loader import CATEGORY_TO_LEADERBOARD


def _gaussian_sim(a: float, b: float, scale: float) -> float:
    """使用高斯核函数计算两个标量特征之间的相似度（返回值位于 `[0.0, 1.0]`）。

    Args:
        a: 种子交易员特征值。
        b: 候选交易员特征值。
        scale: 特征允许差异的标准尺度（越大越宽容）。

    Returns:
        归一化的相似度得分（1.0 表示完全一致，越接近 0 表示差异越大）。
    """
    if scale <= 0:
        return 1.0 if a == b else 0.0
    diff = (a - b) / scale
    return math.exp(-0.5 * diff * diff)


def _category_vector(category_breakdown: dict[str, Any]) -> dict[str, float]:
    """将交易员的细分板块字典转为按市场数归一化的概率分布向量。"""
    weights: dict[str, float] = {}
    for cat, stats in (category_breakdown or {}).items():
        key = str(cat).strip().lower()
        if not key or key == "unknown":
            continue
        m_cnt = max(0.0, float(stats.get("markets", 0.0) or 0.0))
        if m_cnt > 0:
            weights[key] = weights.get(key, 0.0) + m_cnt
    total = sum(weights.values())
    if total <= 0:
        return {}
    return {k: v / total for k, v in weights.items()}


def _cosine_similarity(vec_a: dict[str, float], vec_b: dict[str, float]) -> float:
    """计算两个稀疏字典向量之间的余弦相似度（范围 `[0.0, 1.0]`）。"""
    if not vec_a or not vec_b:
        return 0.5  # 缺失板块标签时返回中性分，避免误杀
    dot = sum(v * vec_b.get(k, 0.0) for k, v in vec_a.items())
    norm_a = math.sqrt(sum(v * v for v in vec_a.values()))
    norm_b = math.sqrt(sum(v * v for v in vec_b.values()))
    if norm_a <= 0 or norm_b <= 0:
        return 0.5
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def extract_seed_signature(
    *,
    address: str,
    display_name: str,
    metrics: dict[str, Any],
    llm_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """从种子交易员的量化指标与 AI 画像中提炼结构化特征摘要与推荐检索板块。

    Args:
        address: 种子交易员钱包地址。
        display_name: 种子交易员展示名称。
        metrics: 种子交易员的 `QuantMetrics.to_dict()` 字典。
        llm_profile: 可选的 `LLMProfile.to_dict()` 定性画像。

    Returns:
        结构化的种子交易员画像卡片字典（含主赛道、对应排行榜频道与核心行为特征）。
    """
    cats = metrics.get("category_breakdown") or {}
    # 按「盈利为正优先 + 市场数降序」挑出种子交易员的核心优势赛道
    ranked_cats = sorted(
        (
            (str(k), float(v.get("markets", 0)), float(v.get("pnl_usd", 0.0)))
            for k, v in cats.items()
            if str(k).strip() and str(k).strip().lower() != "unknown"
        ),
        key=lambda item: (1 if item[2] > 0 else 0, item[1], item[2]),
        reverse=True,
    )
    dominant_categories = [c[0] for c in ranked_cats[:3]]

    leaderboard_channels: list[str] = []
    for cat in dominant_categories:
        mapped = CATEGORY_TO_LEADERBOARD.get(cat.lower())
        if mapped and mapped not in leaderboard_channels:
            leaderboard_channels.append(mapped)
    if not leaderboard_channels:
        leaderboard_channels = ["OVERALL"]

    return {
        "address": address.lower(),
        "display_name": display_name or f"{address[:10]}...{address[-4:]}",
        "dominant_categories": dominant_categories,
        "leaderboard_categories": leaderboard_channels,
        "copyability_score": float(metrics.get("copyability_score", 0.0)),
        "median_holding_hours": float(metrics.get("median_holding_hours", 0.0)),
        "trades_per_day": float(metrics.get("trades_per_day", 0.0)),
        "avg_entry_price": float(metrics.get("avg_entry_price", 0.5)),
        "win_rate": float(metrics.get("win_rate", 0.0)),
        "profit_factor": float(metrics.get("profit_factor", 1.0)),
        "median_market_liquidity_usd": float(metrics.get("median_market_liquidity_usd", 0.0)),
        "top_market_profit_share": float(metrics.get("top_market_profit_share", 0.0)),
        "overall_roi": float(metrics.get("overall_roi", 0.0)),
        "category_breakdown": cats,
        "style_summary": str((llm_profile or {}).get("style_summary") or ""),
        "edge_hypothesis": str((llm_profile or {}).get("edge_hypothesis") or ""),
    }


def compute_trader_similarity(
    seed_metrics: dict[str, Any],
    candidate_metrics: dict[str, Any],
) -> dict[str, Any]:
    """计算候选交易员与种子交易员在 6 大量化画像维度上的综合相似度（0 ~ 100 分）。

    权重设计：
    1. 赛道/板块分布余弦相似度：30%
    2. 持仓周期风格（log1p 持仓时长）：20%
    3. 交易频率节奏（log1p 日均笔数）：15%
    4. 入场赔率区间偏好（avg_entry_price）：15%
    5. 胜率与盈亏比结构（win_rate + profit_factor）：12%
    6. 流动性与集中度偏好：8%

    Args:
        seed_metrics: 种子交易员的量化指标字典。
        candidate_metrics: 候选交易员的量化指标字典。

    Returns:
        包含 `similarity_score`（0~100）、`dimension_scores`、`shared_categories`、
        `match_reasons` 与 `diff_notes` 的可解释相似度报告。
    """
    # 1. 赛道分布余弦相似度 (30%)
    vec_seed = _category_vector(seed_metrics.get("category_breakdown") or {})
    vec_cand = _category_vector(candidate_metrics.get("category_breakdown") or {})
    sim_cat = _cosine_similarity(vec_seed, vec_cand)

    seed_cat_names = {str(k).lower(): str(k) for k in (seed_metrics.get("category_breakdown") or {})}
    cand_cat_names = {str(k).lower(): str(k) for k in (candidate_metrics.get("category_breakdown") or {})}
    shared_keys = sorted((set(vec_seed.keys()) & set(vec_cand.keys())))
    shared_categories = [seed_cat_names.get(k, cand_cat_names.get(k, k)) for k in shared_keys]

    # 2. 持仓周期风格 (20%)
    seed_hold = max(0.0, float(seed_metrics.get("median_holding_hours", 0.0)))
    cand_hold = max(0.0, float(candidate_metrics.get("median_holding_hours", 0.0)))
    sim_hold = _gaussian_sim(math.log1p(seed_hold), math.log1p(cand_hold), scale=1.15)

    # 3. 交易频率节奏 (15%)
    seed_freq = max(0.0, float(seed_metrics.get("trades_per_day", 0.0)))
    cand_freq = max(0.0, float(candidate_metrics.get("trades_per_day", 0.0)))
    sim_freq = _gaussian_sim(math.log1p(seed_freq), math.log1p(cand_freq), scale=0.95)

    # 4. 入场赔率区间偏好 (15%)
    seed_price = float(seed_metrics.get("avg_entry_price", 0.5))
    cand_price = float(candidate_metrics.get("avg_entry_price", 0.5))
    sim_price = _gaussian_sim(seed_price, cand_price, scale=0.18)

    # 5. 胜率与盈亏比结构 (12%)
    seed_wr = float(seed_metrics.get("win_rate", 0.5))
    cand_wr = float(candidate_metrics.get("win_rate", 0.5))
    seed_pf = min(8.0, max(0.0, float(seed_metrics.get("profit_factor", 1.0))))
    cand_pf = min(8.0, max(0.0, float(candidate_metrics.get("profit_factor", 1.0))))
    sim_win_pf = 0.6 * _gaussian_sim(seed_wr, cand_wr, scale=0.18) + 0.4 * _gaussian_sim(
        math.log1p(seed_pf), math.log1p(cand_pf), scale=0.65
    )

    # 6. 流动性与集中度偏好 (8%)
    seed_liq = max(0.0, float(seed_metrics.get("median_market_liquidity_usd", 0.0)))
    cand_liq = max(0.0, float(candidate_metrics.get("median_market_liquidity_usd", 0.0)))
    sim_liq = 1.0 if (seed_liq <= 0 or cand_liq <= 0) else _gaussian_sim(
        math.log1p(seed_liq), math.log1p(cand_liq), scale=1.6
    )
    seed_conc = float(seed_metrics.get("top_market_profit_share", 0.3))
    cand_conc = float(candidate_metrics.get("top_market_profit_share", 0.3))
    sim_conc = _gaussian_sim(seed_conc, cand_conc, scale=0.25)
    sim_liq_conc = 0.5 * sim_liq + 0.5 * sim_conc

    total_sim = (
        0.30 * sim_cat
        + 0.20 * sim_hold
        + 0.15 * sim_freq
        + 0.15 * sim_price
        + 0.12 * sim_win_pf
        + 0.08 * sim_liq_conc
    )
    score = round(max(0.0, min(100.0, total_sim * 100.0)), 1)

    reasons: list[str] = []
    diffs: list[str] = []

    if shared_categories and sim_cat >= 0.60:
        reasons.append(f"核心赛道高度重合（{', '.join(shared_categories[:3])}）")
    elif sim_cat < 0.35:
        diffs.append("主攻板块分布差异较大")

    if sim_hold >= 0.72:
        reasons.append(f"持仓周期风格一致（{cand_hold:.1f}h vs 种子 {seed_hold:.1f}h）")
    elif sim_hold < 0.45:
        diffs.append(f"持仓时长差异明显（{cand_hold:.1f}h vs 种子 {seed_hold:.1f}h）")

    if sim_price >= 0.75:
        reasons.append(f"入场赔率偏好接近（均价 {cand_price:.2f} vs 种子 {seed_price:.2f}）")
    elif sim_price < 0.45:
        diffs.append(f"入场赔率区间不同（{cand_price:.2f} vs 种子 {seed_price:.2f}）")

    if sim_freq >= 0.72:
        reasons.append(f"交易节奏接近（{cand_freq:.1f} 笔/天）")
    elif sim_freq < 0.45:
        diffs.append(f"交易频率差异较大（{cand_freq:.1f} vs 种子 {seed_freq:.1f} 笔/天）")

    if sim_win_pf >= 0.75:
        reasons.append(f"胜率/盈亏比形态相近（{cand_wr:.0%} / PF {cand_pf:.2f}）")

    if not reasons:
        reasons.append("部分行为特征具备一定参考相似性")

    return {
        "similarity_score": score,
        "dimension_scores": {
            "category": round(sim_cat * 100.0, 1),
            "holding_style": round(sim_hold * 100.0, 1),
            "trade_frequency": round(sim_freq * 100.0, 1),
            "entry_price_style": round(sim_price * 100.0, 1),
            "win_pf_structure": round(sim_win_pf * 100.0, 1),
            "liquidity_concentration": round(sim_liq_conc * 100.0, 1),
        },
        "shared_categories": shared_categories,
        "match_reasons": reasons[:4],
        "diff_notes": diffs[:3],
    }
