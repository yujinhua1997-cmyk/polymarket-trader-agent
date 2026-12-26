"""V1 批量海选工作流编排引擎（显式状态机 + Checkpoint 持久化 + Human-in-the-Loop 复核门禁）。"""

from __future__ import annotations

import json
import math
import re
import time
from dataclasses import asdict
from typing import Any, Callable

from polymarket_agent.analytics.similarity import (
    compute_trader_similarity,
    extract_seed_signature,
)
from polymarket_agent.clients.deepseek import DeepSeekAPIError, DeepSeekClient
from polymarket_agent.clients.polymarket import PolymarketAPIError, PolymarketClient
from polymarket_agent.config import AppConfig, CopyConstraints
from polymarket_agent.demo_data import get_demo_cases
from polymarket_agent.prompts.loader import (
    CATEGORY_TO_LEADERBOARD,
    VALID_LEADERBOARD_CATEGORIES,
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


_WALLET_RE = re.compile(r"0x[a-fA-F0-9]{40}")


def _extract_addresses_from_text(text: str) -> list[str]:
    """从自然语言目标文本中提取去重后的标准 0x 钱包地址列表。

    Args:
        text: 用户输入的自然语言文本。

    Returns:
        小写且保持原顺序去重后的钱包地址列表。
    """
    seen: set[str] = set()
    out: list[str] = []
    for match in _WALLET_RE.findall(text or ""):
        addr = match.lower()
        if addr not in seen:
            seen.add(addr)
            out.append(addr)
    return out


def _compute_category_match(
    category_breakdown: dict[str, Any],
    preferred_categories: list[str],
    source_board: str = "",
) -> dict[str, Any]:
    """评估交易员的历史板块分布是否命中用户自然语言指定的目标赛道。

    Args:
        category_breakdown: 量化引擎生成的交易员细分板块收益字典。
        preferred_categories: 意图解析提取的目标板块列表（如 `['Esports', 'Sports']`）。
        source_board: 若来自特定排行榜频道，记录其来源频道（如 `ESPORTS`）。

    Returns:
        包含 `matched`、`matched_categories`、`matched_markets`、`matched_pnl_usd` 的字典。
    """
    if not preferred_categories:
        return {
            "matched": True,
            "matched_categories": [],
            "matched_markets": 0,
            "matched_pnl_usd": 0.0,
            "source_board": source_board,
        }

    alias_map = {
        "esports": {"esports", "esport", "gaming"},
        "sports": {"sports", "sport"},
        "politics": {"politics", "politic"},
        "macro": {"macro", "economics", "economy", "finance"},
        "economics": {"macro", "economics", "economy", "finance"},
        "crypto": {"crypto"},
        "tech": {"tech", "technology", "ai"},
    }
    target_tokens: set[str] = set()
    for pref in preferred_categories:
        low = str(pref).strip().lower()
        target_tokens.add(low)
        target_tokens.update(alias_map.get(low, set()))

    matched_cats: list[str] = []
    matched_markets = 0
    matched_pnl = 0.0
    for cat_name, stats in (category_breakdown or {}).items():
        if str(cat_name).strip().lower() in target_tokens:
            matched_cats.append(str(cat_name))
            matched_markets += int(stats.get("markets", 0) or 0)
            matched_pnl += float(stats.get("pnl_usd", 0.0) or 0.0)

    board_hit = bool(
        source_board
        and source_board.upper() != "OVERALL"
        and source_board.upper() in {CATEGORY_TO_LEADERBOARD.get(p.lower(), p.upper()) for p in preferred_categories}
    )

    return {
        "matched": bool(matched_cats) or board_hit,
        "matched_categories": matched_cats,
        "matched_markets": matched_markets,
        "matched_pnl_usd": round(matched_pnl, 2),
        "source_board": source_board,
    }


def _deterministic_intent_parse(user_goal: str, defaults: dict[str, Any]) -> dict[str, Any]:
    """无 LLM 时的规则兜底意图解析器，从自然语言提取数据源、人数、资金、延迟与多板块偏好。

    Args:
        user_goal: 用户输入的自然语言海选目标。
        defaults: 前端或接口传入的默认筛选参数。

    Returns:
        结构化筛选参数与数据源调度字典。
    """
    raw_goal = user_goal or ""
    text = raw_goal.lower()

    # 1. 提取资金（如 2000 美元 / 2000u / $3000 / 1万美金）
    capital = float(defaults.get("capital_usd", 5000.0))
    m_wan = re.search(r"(\d+(?:\.\d+)?)\s*万\s*(?:美元|美金|usd|u)?", text)
    m_cap = re.search(r"(?:\$\s*(\d+(?:\.\d+)?))|(?:(\d+(?:\.\d+)?)\s*(?:美元|美金|usd|usdc|u\b))", text)
    if m_wan:
        capital = max(100.0, min(10_000_000.0, float(m_wan.group(1)) * 10000.0))
    elif m_cap:
        val = float(m_cap.group(1) or m_cap.group(2))
        capital = max(100.0, min(10_000_000.0, val))

    # 2. 提取延迟（如 5秒 / 15s / 1分钟 / 2min）
    delay = int(defaults.get("sim_delay_seconds", 60))
    delay_explicit = False
    m_sec = re.search(r"(\d+)\s*(?:秒|s\b|sec)", text)
    m_min = re.search(r"(\d+)\s*(?:分钟|分\b|min)", text)
    if m_sec:
        delay = max(5, min(3600, int(m_sec.group(1))))
        delay_explicit = True
    elif m_min:
        delay = max(5, min(3600, int(m_min.group(1)) * 60))
        delay_explicit = True

    # 3. 提取扫描人数上限（如 20名 / 20个 / 前15 / top 20）
    candidate_limit = int(defaults.get("candidate_limit", 10))
    m_cnt = re.search(r"(?:前|top\s*)(\d+)|(\d+)\s*(?:名|个|位|人)", text)
    if m_cnt:
        cnt = int(m_cnt.group(1) or m_cnt.group(2))
        candidate_limit = max(1, min(60, cnt))

    # 4. 提取目标板块与对应 Polymarket 排行榜频道
    preferred_cats: list[str] = list(defaults.get("preferred_categories") or [])
    if not preferred_cats:
        if any(k in text for k in ("电竞", "esport", "lol", "cs2", "dota", "王者", "游戏")):
            preferred_cats.append("Esports")
        if any(k in text for k in ("体育", "sport", "nba", "足球", "篮球", "网球", "nfl", "mlb")):
            preferred_cats.append("Sports")
        if any(k in text for k in ("政治", "选举", "大选", "politic", "trump", "白宫")):
            preferred_cats.append("Politics")
        if any(k in text for k in ("宏观", "经济", "利率", "美联储", "macro", "econom", "fed", "金融")):
            preferred_cats.append("Macro")
        if any(k in text for k in ("加密", "币圈", "crypto", "btc", "eth", "sol")):
            preferred_cats.append("Crypto")
        if any(k in text for k in ("科技", "ai", "人工智能", "tech")):
            preferred_cats.append("Tech")

    leaderboard_categories: list[str] = []
    for cat in preferred_cats:
        mapped = CATEGORY_TO_LEADERBOARD.get(cat.lower())
        if mapped and mapped not in leaderboard_categories:
            leaderboard_categories.append(mapped)
    if not leaderboard_categories:
        lb_default = str(defaults.get("leaderboard_category") or "OVERALL").upper()
        leaderboard_categories = [lb_default if lb_default in VALID_LEADERBOARD_CATEGORIES else "OVERALL"]
    lb_cat = leaderboard_categories[0]

    # 5. 持仓门槛协同：极短延迟或电竞/体育短波段不强行卡死 4h
    min_hold = float(defaults.get("min_median_holding_hours", 2.0))
    is_fast_sector = any(c in ("Esports", "Sports") for c in preferred_cats)
    if delay <= 15 or any(k in text for k in ("自动", "机器人", "bot", "极速")):
        if not delay_explicit:
            delay = min(delay, 15)
        min_hold = min(min_hold, 0.5)
    elif "手动" in text or "manual" in text:
        if not delay_explicit:
            delay = max(delay, 60)
        min_hold = 1.0 if is_fast_sector else max(min_hold, 4.0)
    elif is_fast_sector:
        min_hold = min(min_hold, 1.0)

    # 6. 提取近期活跃度（近 N 天必须有交易量 / 最低成交额）与近期收益为正约束
    recent_active_days = int(defaults.get("recent_active_days", 0))
    min_recent_volume_usd = float(defaults.get("min_recent_volume_usd", 0.0))
    m_vol_days = re.search(
        r"(?:近|最近|过去)\s*(\d+|一|两|半)\s*(天|日|周|星期|个月|月)[^，。；、,\n]{0,12}(?:交易量|成交量|成交|交易|活跃)",
        text,
    )
    if m_vol_days:
        raw_num, unit = m_vol_days.group(1), m_vol_days.group(2)
        num_map = {"一": 1.0, "两": 2.0, "半": 0.5}
        n_val = num_map[raw_num] if raw_num in num_map else float(raw_num)
        if unit in ("周", "星期"):
            recent_active_days = max(1, int(round(n_val * 7)))
        elif unit in ("个月", "月"):
            recent_active_days = max(1, int(round(n_val * 30)))
        else:
            recent_active_days = max(1, int(round(n_val)))
        min_recent_volume_usd = max(min_recent_volume_usd, 1.0)
        # 检查是否还附带了最低成交金额（如 近7天交易量大于1万 / 5000美元）
        m_min_v = re.search(
            r"(?:交易量|成交量)[^，。；、,\n]{0,8}(?:大于|超过|高于|>=|至少|不少于)\s*(\d+(?:\.\d+)?)\s*(万)?",
            text,
        )
        if m_min_v:
            v = float(m_min_v.group(1)) * (10000.0 if m_min_v.group(2) else 1.0)
            min_recent_volume_usd = max(1.0, v)

    recent_pnl_days = int(defaults.get("recent_pnl_days", 0))
    require_positive_recent_pnl = bool(defaults.get("require_positive_recent_pnl", False))
    m_pnl_days = re.search(
        r"(?:近|最近|过去)\s*(\d+|一|两|三|半)\s*(天|日|周|星期|个月|月)[^，。；、,\n]{0,12}(?:收益为正|正收益|盈利|赚钱|收益>0|pnl\s*>\s*0|收益为正的)",
        text,
    )
    if m_pnl_days:
        raw_num, unit = m_pnl_days.group(1), m_pnl_days.group(2)
        num_map = {"一": 1.0, "两": 2.0, "三": 3.0, "半": 0.5}
        n_val = num_map[raw_num] if raw_num in num_map else float(raw_num)
        if unit in ("周", "星期"):
            recent_pnl_days = max(1, int(round(n_val * 7)))
        elif unit in ("个月", "月"):
            recent_pnl_days = max(1, int(round(n_val * 30)))
        else:
            recent_pnl_days = max(1, int(round(n_val)))
        require_positive_recent_pnl = True

    lb_period = str(defaults.get("leaderboard_time_period") or "MONTH").upper()
    if recent_pnl_days > 0:
        if recent_pnl_days <= 1:
            lb_period = "DAY"
        elif recent_pnl_days <= 10:
            lb_period = "WEEK"
        elif recent_pnl_days <= 45:
            lb_period = "MONTH"
        else:
            lb_period = "ALL"

    prefer_high_score = bool(defaults.get("prefer_high_score", False)) or any(
        k in text for k in ("高分", "多一点", "越多越好", "优质")
    )

    # 7. 检测“通过交易员画像搜索类似交易员”意图并推断数据源
    extracted_addrs = _extract_addresses_from_text(raw_goal)
    is_similar_intent = any(
        k in text for k in ("类似", "相似", "同风格", "同类型", "同画像", "画像", "模仿", "similar", "like ")
    )
    similar_to_trader = str(defaults.get("similar_to_trader") or "").strip()
    if not similar_to_trader and is_similar_intent:
        if extracted_addrs:
            similar_to_trader = extracted_addrs[0]
        else:
            # 尝试提取中文/英文名，如“和 fantasy7788 类似”“类似 wangyou1288 风格”“像 swing_alpha 这样”
            m_name = re.search(
                r"(?:和|跟|像|参考|类似|相似|对标)\s*([A-Za-z0-9_.\-]{3,42})\s*(?:类似|相似|风格|画像|这样|同款|交易员)?",
                raw_goal,
            )
            if m_name:
                cand_name = m_name.group(1).strip()
                if cand_name.lower() not in ("polymarket", "usd", "usdc", "top", "bot"):
                    similar_to_trader = cand_name

    if any(k in text for k in ("样例", "demo", "内置池", "测试池", "样例池")):
        source = "demo_pool"
    elif similar_to_trader:
        # 相似画像搜索默认在实时排行榜里“以人找人”，绝不把种子地址当成单钱包 custom_addresses
        source = "leaderboard"
    elif extracted_addrs:
        source = "custom_addresses"
    else:
        source = str(defaults.get("inferred_source") or "leaderboard")

    cats_label = " / ".join(preferred_cats) if preferred_cats else "全板块"
    extra_rules: list[str] = []
    if similar_to_trader:
        extra_rules.append(f"画像相似种子:{similar_to_trader[:14]}")
    if recent_active_days > 0:
        vol_txt = f">=${min_recent_volume_usd:,.0f}" if min_recent_volume_usd > 1 else "有交易量"
        extra_rules.append(f"近{recent_active_days}天{vol_txt}")
    if require_positive_recent_pnl and recent_pnl_days > 0:
        extra_rules.append(f"近{recent_pnl_days}天收益>0")
    extra_suffix = f" | {' & '.join(extra_rules)}" if extra_rules else ""

    return {
        "source": source,
        "candidate_limit": candidate_limit,
        "capital_usd": round(capital, 2),
        "sim_delay_seconds": delay,
        "min_median_holding_hours": round(min_hold, 2),
        "min_market_liquidity_usd": float(defaults.get("min_market_liquidity_usd", 20000.0)),
        "preferred_categories": preferred_cats,
        "leaderboard_categories": leaderboard_categories,
        "leaderboard_category": lb_cat,
        "leaderboard_time_period": lb_period,
        "recent_active_days": recent_active_days,
        "min_recent_volume_usd": round(min_recent_volume_usd, 2),
        "recent_pnl_days": recent_pnl_days,
        "require_positive_recent_pnl": require_positive_recent_pnl,
        "prefer_high_score": prefer_high_score,
        "similar_to_trader": similar_to_trader,
        "summary": (
            f"数据源 {source} | 扫描 {candidate_limit} 人 | 资金 ${capital:,.0f} | "
            f"延迟 {delay}s | 最小持仓 {min_hold}h | 赛道 {cats_label}{extra_suffix}"
        ),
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
    category_match: dict[str, Any] | None = None,
    similarity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """将完整报告压缩为前端候选表与组合对比所需的精简结构，防止 Checkpoint 体积膨胀。

    Args:
        address: 交易员钱包地址。
        display_name: 展示名称或排行榜用户名。
        report_dict: `TraderResearchReport.to_dict()` 输出字典。
        category_match: 交易员与用户自然语言目标板块的匹配度评估字典。
        similarity: 相似画像搜索模式下的 6 维度相似度评估字典（非相似模式为 `None`）。

    Returns:
        精简后的候选人摘要对象（保留完整 metrics、llm_profile、板块匹配、画像相似度与代表性市场）。
    """
    return {
        "address": address.lower(),
        "display_name": display_name,
        "metrics": report_dict["metrics"],
        "category_match": category_match or {"matched": True, "matched_categories": [], "matched_markets": 0, "matched_pnl_usd": 0.0},
        "similarity": similarity,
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

    def _resolve_seed_trader_profile(
        self,
        seed_query: str,
        *,
        base_constraints: CopyConstraints,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """解析种子交易员（支持 demo_key、历史库名称模糊匹配、缓存报告或实时抓取），返回画像摘要与量化指标。

        Args:
            seed_query: 种子交易员的 0x 地址、内置样例 key 或已分析交易员名称。
            base_constraints: 实时抓取种子交易员时使用的量化约束。

        Returns:
            `(seed_profile_summary, seed_metrics_dict)` 二元组。

        Raises:
            RuntimeError: 当种子交易员既无法匹配本地库也不是合法 0x 地址，或实时拉取失败时抛出。
        """
        q = seed_query.strip()
        q_low = q.lower()
        demo_cases = get_demo_cases()

        # 1. 优先匹配内置样例池（按 key 或 address）
        for key, case in demo_cases.items():
            if q_low in (key.lower(), case.address.lower()) or q_low in case.label.lower():
                rep = run_trader_inspection_from_data(
                    address=case.address,
                    trades=case.trades,
                    open_positions=case.open_positions,
                    closed_positions=case.closed_positions,
                    price_histories=case.price_histories,
                    config=self.config,
                    constraints=base_constraints,
                    store=self.store,
                    use_llm=True,
                    use_mock_llm=True,
                    reference_now_ts=case.reference_now_ts,
                )
                rdict = rep.to_dict()
                sig = extract_seed_signature(
                    address=case.address,
                    display_name=f"{case.key} ({case.label.split('（')[0]})",
                    metrics=rdict["metrics"],
                    llm_profile=rdict.get("llm_profile"),
                )
                return sig, rdict["metrics"]

        # 2. 构建本地名称 -> 地址索引（覆盖实盘、模拟盘）并匹配历史已分析报告
        name_to_addr: dict[str, tuple[str, str]] = {}
        addr_to_name: dict[str, str] = {}
        for s in self.store.list_live_subscriptions():
            a = str(s["address"]).lower()
            name_to_addr[str(s["display_name"]).lower()] = (a, str(s["display_name"]))
            addr_to_name[a] = str(s["display_name"])
        for s in self.store.list_copy_subscriptions():
            a = str(s["address"]).lower()
            name_to_addr.setdefault(str(s["display_name"]).lower(), (a, str(s["display_name"])))
            addr_to_name.setdefault(a, str(s["display_name"]))

        resolved_addr = q_low if (q_low.startswith("0x") and len(q_low) >= 40) else ""
        resolved_name = addr_to_name.get(resolved_addr, "")
        if not resolved_addr:
            for lname, (a, orig_name) in name_to_addr.items():
                if q_low in lname or lname in q_low:
                    resolved_addr = a
                    resolved_name = orig_name
                    break

        reports = self.store.list_latest_reports_per_trader(limit=200)
        for rep_row in reports:
            r_addr = str(rep_row["address"]).lower()
            if resolved_addr and r_addr == resolved_addr:
                rdict = rep_row["report"]
                sig = extract_seed_signature(
                    address=r_addr,
                    display_name=resolved_name or f"{r_addr[:10]}...{r_addr[-4:]}",
                    metrics=rdict["metrics"],
                    llm_profile=rdict.get("llm_profile"),
                )
                return sig, rdict["metrics"]

        # 若仍未找到地址，但在历史批量任务卡片中按用户名反查地址
        if not resolved_addr:
            for t in self.store.list_tasks(limit=30):
                cp = t.get("checkpoint") or {}
                for card in cp.get("candidate_cards") or []:
                    dname = str(card.get("display_name") or "")
                    if q_low in dname.lower():
                        resolved_addr = str(card["address"]).lower()
                        resolved_name = dname
                        sig = extract_seed_signature(
                            address=resolved_addr,
                            display_name=dname,
                            metrics=card["metrics"],
                            llm_profile=card.get("llm_profile"),
                        )
                        return sig, card["metrics"]

        # 3. 若有合法 0x 地址但本地未缓存，实时抓取一次种子交易员画像
        if resolved_addr and resolved_addr.startswith("0x") and len(resolved_addr) >= 40:
            rep = run_live_trader_inspection(
                address=resolved_addr,
                config=self.config,
                constraints=base_constraints,
                use_llm=False,
                fetch_price_history=False,
            )
            rdict = rep.to_dict()
            sig = extract_seed_signature(
                address=resolved_addr,
                display_name=resolved_name or f"{resolved_addr[:10]}...{resolved_addr[-4:]}",
                metrics=rdict["metrics"],
                llm_profile=rdict.get("llm_profile"),
            )
            return sig, rdict["metrics"]

        raise RuntimeError(f"未能定位种子交易员「{seed_query}」：请直接输入其 0x 钱包地址，或先在下拉框中选择已分析过的交易员。")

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
        requested_source = str(params.get("source") or "auto").strip().lower()
        defaults = {
            "inferred_source": "leaderboard" if requested_source == "auto" else requested_source,
            "candidate_limit": int(params.get("candidate_limit", 10)),
            "capital_usd": float(params.get("capital_usd", 5000.0)),
            "sim_delay_seconds": int(params.get("sim_delay_seconds", 60)),
            "min_median_holding_hours": float(params.get("min_median_holding_hours", 2.0)),
            "min_market_liquidity_usd": float(params.get("min_market_liquidity_usd", 20000.0)),
            "preferred_categories": params.get("preferred_categories") or [],
            "leaderboard_category": str(params.get("leaderboard_category") or "OVERALL"),
        }

        rule_parsed = _deterministic_intent_parse(user_goal, defaults)
        extracted_addrs = _extract_addresses_from_text(user_goal)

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
                parse_mode_label = f"DeepSeek 意图解析完成（tokens={usage.get('total_tokens', 0)}）"
            except (DeepSeekAPIError, ValueError, json.JSONDecodeError) as exc:
                parsed = rule_parsed
                parse_mode_label = f"DeepSeek 意图解析降级为规则模式（原因：{exc}）"
        else:
            parsed = rule_parsed
            parse_mode_label = "规则意图解析完成"

        # 若自然语言里直接粘贴了 0x 地址，保底保留提取结果
        parsed["extracted_addresses"] = extracted_addrs

        # 双重保险：若正则规则从原文明确抽出了近期活跃/近期正收益/高分偏好而 LLM 漏填，自动补齐
        if int(parsed.get("recent_active_days") or 0) <= 0 and int(rule_parsed.get("recent_active_days") or 0) > 0:
            parsed["recent_active_days"] = int(rule_parsed["recent_active_days"])
            parsed["min_recent_volume_usd"] = max(
                float(parsed.get("min_recent_volume_usd") or 0.0),
                float(rule_parsed.get("min_recent_volume_usd") or 1.0),
            )
        if not parsed.get("require_positive_recent_pnl") and rule_parsed.get("require_positive_recent_pnl"):
            parsed["require_positive_recent_pnl"] = True
            parsed["recent_pnl_days"] = int(rule_parsed.get("recent_pnl_days") or 30)
        if not parsed.get("prefer_high_score") and rule_parsed.get("prefer_high_score"):
            parsed["prefer_high_score"] = True
        if not parsed.get("similar_to_trader") and rule_parsed.get("similar_to_trader"):
            parsed["similar_to_trader"] = rule_parsed["similar_to_trader"]

        # 优先采用前端显式传入的种子交易员，其次采用自然语言解析出的相似种子
        seed_query = str(params.get("similar_to_address") or parsed.get("similar_to_trader") or "").strip()
        seed_profile: dict[str, Any] | None = None
        seed_metrics: dict[str, Any] | None = None

        if seed_query:
            self.emit_event(
                "node_info",
                "parse_intent",
                f"检测到「通过交易员画像搜索类似交易员」模式，正在提取基准种子交易员 [{seed_query}] 的多维画像...",
                {"seed_query": seed_query},
            )
            seed_constraints = CopyConstraints(
                capital_usd=float(parsed["capital_usd"]),
                sim_delay_seconds=int(parsed["sim_delay_seconds"]),
            )
            seed_profile, seed_metrics = self._resolve_seed_trader_profile(
                seed_query,
                base_constraints=seed_constraints,
            )
            checkpoint["seed_trader_profile"] = seed_profile
            parsed["similar_to_trader"] = seed_profile["address"]
            parsed["seed_display_name"] = seed_profile["display_name"]

            # 若用户未手工指定偏好板块，则自动继承种子交易员的核心优势赛道与排行榜频道
            if not parsed.get("preferred_categories") and seed_profile.get("dominant_categories"):
                parsed["preferred_categories"] = list(seed_profile["dominant_categories"])
                parsed["leaderboard_categories"] = list(seed_profile["leaderboard_categories"])
                parsed["leaderboard_category"] = seed_profile["leaderboard_categories"][0]

            self.emit_event(
                "seed_profile_ready",
                "parse_intent",
                (
                    f"种子画像已就绪：{seed_profile['display_name']} | "
                    f"优势赛道={','.join(seed_profile['dominant_categories']) or '全板块'} | "
                    f"中位持仓={seed_profile['median_holding_hours']:.1f}h | "
                    f"均价={seed_profile['avg_entry_price']:.2f} | "
                    f"胜率={seed_profile['win_rate']:.0%} | 可跟单分={seed_profile['copyability_score']:.1f}"
                ),
                {"seed_trader_profile": seed_profile},
            )

        # 计算最终生效的数据源、扫描人数、周期与多板块榜单列表（自然语言意图真正驱动下游节点）
        lock_constraints = bool(params.get("lock_constraints", False))
        if requested_source == "auto":
            if seed_profile is not None:
                # 相似检索模式在 auto 下默认查实时排行榜（除非文案明确说样例池）
                effective_source = "demo_pool" if str(parsed.get("source")) == "demo_pool" else "leaderboard"
            elif extracted_addrs:
                effective_source = "custom_addresses"
            else:
                effective_source = str(parsed.get("source") or "leaderboard")
        else:
            effective_source = requested_source

        if lock_constraints:
            effective_limit = max(1, min(int(params.get("candidate_limit", 10)), 60))
        else:
            effective_limit = max(
                1,
                min(int(parsed.get("candidate_limit") or params.get("candidate_limit", 10)), 60),
            )

        effective_lb_cats: list[str] = list(parsed.get("leaderboard_categories") or [])
        if not effective_lb_cats:
            effective_lb_cats = [str(parsed.get("leaderboard_category") or "OVERALL").upper()]

        # 当用户未指定具体板块（OVERALL 全板块海选）时，主动切换至高 Alpha 垂直分榜轮询，避开 OVERALL 头部刷子与做市机器人霸榜
        if (
            effective_source == "leaderboard"
            and effective_lb_cats == ["OVERALL"]
            and not parsed.get("preferred_categories")
        ):
            effective_lb_cats = ["POLITICS", "ECONOMICS", "TECH", "SPORTS", "ESPORTS", "CRYPTO"]

        effective_time_period = str(
            params.get("time_period") or parsed.get("leaderboard_time_period") or "MONTH"
        ).strip().upper()
        if effective_time_period not in ("DAY", "WEEK", "MONTH", "ALL"):
            effective_time_period = "MONTH"

        # 电竞/体育极短延迟场景下，防止模型机械套用 4h 持仓门槛误杀短波段高手
        if not lock_constraints and int(parsed["sim_delay_seconds"]) <= 15 and float(parsed["min_median_holding_hours"]) > 1.0:
            parsed["min_median_holding_hours"] = 0.5

        parsed["requested_source"] = requested_source
        parsed["effective_source"] = effective_source
        parsed["effective_limit"] = effective_limit
        parsed["effective_leaderboard_categories"] = effective_lb_cats
        parsed["effective_time_period"] = effective_time_period

        recent_tags: list[str] = []
        if int(parsed.get("recent_active_days") or 0) > 0:
            min_v = float(parsed.get("min_recent_volume_usd") or 0.0)
            recent_tags.append(
                f"近{int(parsed['recent_active_days'])}天交易量>={'$'+f'{min_v:,.0f}' if min_v > 1 else '有成交'}"
            )
        if parsed.get("require_positive_recent_pnl") and int(parsed.get("recent_pnl_days") or 0) > 0:
            recent_tags.append(f"近{int(parsed['recent_pnl_days'])}天收益>0")
        if parsed.get("prefer_high_score"):
            recent_tags.append("优先高分扩容")
        recent_desc = f" | 附加硬约束={' & '.join(recent_tags)}" if recent_tags else ""

        self.emit_event(
            "node_info",
            "parse_intent",
            (
                f"{parse_mode_label} -> 生效数据源={effective_source} | 扫描上限={effective_limit}人 | "
                f"资金=${parsed['capital_usd']:,.0f} | 延迟={parsed['sim_delay_seconds']}s | "
                f"持仓>={parsed['min_median_holding_hours']}h | 榜单={','.join(effective_lb_cats)}({effective_time_period}) | "
                f"偏好板块={','.join(parsed.get('preferred_categories') or ['全板块'])}{recent_desc}"
            ),
            {"parsed_constraints": parsed},
        )

        checkpoint["parsed_constraints"] = parsed
        checkpoint["completed_nodes"].append("parse_intent")
        self.store.update_task(task_id, checkpoint=checkpoint)

        # --- Node 2: fetch_candidates ---
        self._check_cancel()
        self.store.update_task(task_id, current_node="fetch_candidates")
        source = effective_source
        limit = effective_limit
        self.emit_event(
            "node_enter",
            "fetch_candidates",
            f"正在按意图从数据源 [{source}] 拉取最多 {limit} 位候选交易员...",
            {"source": source, "limit": limit, "leaderboard_categories": effective_lb_cats},
        )

        candidates_meta: list[dict[str, Any]] = []
        demo_cases = get_demo_cases()
        exclude_seed_addr = seed_profile["address"].lower() if seed_profile else ""

        if source == "demo_pool":
            if limit > len(demo_cases):
                self.emit_event(
                    "node_warn",
                    "fetch_candidates",
                    f"当前数据源被手动锁定为内置样例池（仅含 {len(demo_cases)} 位演示交易员），无法凑满 {limit} 人；如需抓取实时交易员请将数据来源设为「智能识别」或「Polymarket 实时排行榜」。",
                    None,
                )
            for idx, (key, case) in enumerate(list(demo_cases.items()), start=1):
                if exclude_seed_addr and case.address.lower() == exclude_seed_addr:
                    continue
                candidates_meta.append(
                    {
                        "rank": len(candidates_meta) + 1,
                        "address": case.address,
                        "display_name": f"{case.key} ({case.label.split('（')[0]})",
                        "demo_key": key,
                        "source_board": "DEMO",
                    }
                )
                if len(candidates_meta) >= limit:
                    break
        elif source == "custom_addresses":
            raw_addrs = list(params.get("addresses") or [])
            for ext_addr in extracted_addrs:
                if ext_addr not in [str(a).strip().lower() for a in raw_addrs]:
                    raw_addrs.append(ext_addr)
            raw_labels = params.get("address_labels") or {}
            label_map = {str(k).strip().lower(): str(v).strip() for k, v in raw_labels.items()} if isinstance(raw_labels, dict) else {}
            seen_custom: set[str] = set()
            for idx, addr in enumerate(raw_addrs, start=1):
                clean = str(addr).strip().lower()
                if exclude_seed_addr and clean == exclude_seed_addr:
                    continue
                if clean.startswith("0x") and len(clean) >= 10 and clean not in seen_custom:
                    seen_custom.add(clean)
                    label = label_map.get(clean) or f"Wallet #{len(candidates_meta) + 1} ({clean[:10]}...)"
                    candidates_meta.append(
                        {
                            "rank": len(candidates_meta) + 1,
                            "address": clean,
                            "display_name": label,
                            "source_board": "CUSTOM",
                        }
                    )
                    if len(candidates_meta) >= limit:
                        break
        else:
            # Polymarket 实时排行榜：采用「宽进严出高质量过采样漏斗」多板块均衡拉取 + 前置剔除刷子号
            pm = PolymarketClient(timeout=self.config.http_timeout, store=self.store)
            time_period = effective_time_period
            boards_to_fetch = list(effective_lb_cats) or ["POLITICS", "ECONOMICS", "TECH", "SPORTS", "ESPORTS", "CRYPTO"]
            # 为抵消高频机器人/0成交号淘汰，原始候选池自动扩容 2 倍（上限 75 人），找到足够高分可跟单者后智能早停
            raw_pool_target = min(75, max(limit * 2, limit + 10))
            per_board_quota = max(6, min(40, int(math.ceil(raw_pool_target / max(1, len(boards_to_fetch)))) + 6))

            board_buckets: list[tuple[str, list[dict[str, Any]]]] = []
            board_errors: list[str] = []
            for board in boards_to_fetch:
                self._check_cancel()
                try:
                    rows = pm.fetch_leaderboard(
                        limit=per_board_quota,
                        time_period=time_period,
                        category=board,
                        filter_sybil=True,
                    )
                    board_buckets.append((board, rows))
                    self.emit_event(
                        "node_info",
                        "fetch_candidates",
                        f"排行榜 [{board}] 前置清洗拉取成功：{len(rows)} 位有效候选（周期 {time_period}，已过滤刷子与低量号）",
                        {"board": board, "fetched": len(rows)},
                    )
                except PolymarketAPIError as exc:
                    board_errors.append(f"{board}: {exc}")
                    self.emit_event(
                        "node_warn",
                        "fetch_candidates",
                        f"排行榜 [{board}] 拉取失败，已跳过该分榜：{exc}",
                        None,
                    )

            # 若单周期拉取人数仍不足扩容目标，自动补充 ALL 周期历史长青高手池（最易产出稳健 75~95 分交易员）
            merged_count_est = sum(len(r) for _, r in board_buckets)
            if merged_count_est < raw_pool_target and time_period != "ALL":
                for board in boards_to_fetch[:3]:
                    self._check_cancel()
                    try:
                        all_rows = pm.fetch_leaderboard(
                            limit=max(6, per_board_quota // 2),
                            time_period="ALL",
                            category=board,
                            filter_sybil=True,
                        )
                        if all_rows:
                            board_buckets.append((f"{board}-ALL", all_rows))
                    except PolymarketAPIError:
                        continue

            # 按分榜轮询交错合并去重，确保多板块均衡覆盖并排除种子交易员自身
            seen_addrs: set[str] = {exclude_seed_addr} if exclude_seed_addr else set()
            max_len = max((len(rows) for _, rows in board_buckets), default=0)
            for pos in range(max_len):
                for board, rows in board_buckets:
                    if pos >= len(rows):
                        continue
                    row = rows[pos]
                    addr = row["address"]
                    if addr in seen_addrs:
                        continue
                    seen_addrs.add(addr)
                    clean_board = board.replace("-ALL", "")
                    board_tag = f"[{board}] " if len(boards_to_fetch) > 1 or board != "OVERALL" else ""
                    candidates_meta.append(
                        {
                            "rank": len(candidates_meta) + 1,
                            "address": addr,
                            "display_name": f"{board_tag}#{row['rank']} {row['username']}",
                            "leaderboard_pnl": row["leaderboard_pnl"],
                            "source_board": clean_board,
                        }
                    )
                    if len(candidates_meta) >= raw_pool_target:
                        break
                if len(candidates_meta) >= raw_pool_target:
                    break

            # 若分榜去重后人数不足目标数，且未拉过 OVERALL，则用 OVERALL 兜底补齐
            if len(candidates_meta) < limit and "OVERALL" not in boards_to_fetch:
                try:
                    fallback_rows = pm.fetch_leaderboard(
                        limit=min(50, limit + 15),
                        time_period=time_period,
                        category="OVERALL",
                        filter_sybil=True,
                    )
                    for row in fallback_rows:
                        addr = row["address"]
                        if addr in seen_addrs:
                            continue
                        seen_addrs.add(addr)
                        candidates_meta.append(
                            {
                                "rank": len(candidates_meta) + 1,
                                "address": addr,
                                "display_name": f"[OVERALL] #{row['rank']} {row['username']}",
                                "leaderboard_pnl": row["leaderboard_pnl"],
                                "source_board": "OVERALL",
                            }
                        )
                        if len(candidates_meta) >= raw_pool_target:
                            break
                except PolymarketAPIError as exc:
                    board_errors.append(f"OVERALL: {exc}")

            if not candidates_meta and board_errors:
                raise RuntimeError(f"拉取 Polymarket 排行榜失败：{'; '.join(board_errors)}")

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

        # 相似画像模式下，按种子交易员自身的持仓与频次特征自适应校准过滤门槛，避免误杀同类高手
        eff_min_hold = float(
            params.get("min_median_holding_hours")
            if lock_constraints
            else parsed["min_median_holding_hours"]
        )
        eff_max_tpd = float(params.get("max_trades_per_day", 80.0 if int(parsed["sim_delay_seconds"]) <= 15 else 40.0))
        if seed_profile and not lock_constraints:
            seed_hold = float(seed_profile.get("median_holding_hours") or 0.0)
            seed_tpd = float(seed_profile.get("trades_per_day") or 0.0)
            if 0 < seed_hold < eff_min_hold:
                eff_min_hold = round(max(0.1, seed_hold * 0.5), 2)
            if seed_tpd > eff_max_tpd * 0.8:
                eff_max_tpd = round(min(300.0, seed_tpd * 1.8), 1)

        constraints = CopyConstraints(
            capital_usd=float(params.get("capital_usd") if lock_constraints else parsed["capital_usd"]),
            sim_delay_seconds=int(params.get("sim_delay_seconds") if lock_constraints else parsed["sim_delay_seconds"]),
            min_median_holding_hours=eff_min_hold,
            min_market_liquidity_usd=float(
                params.get("min_market_liquidity_usd")
                if lock_constraints
                else parsed["min_market_liquidity_usd"]
            ),
            max_trades_per_day=eff_max_tpd,
            recent_active_days=int(
                params.get("recent_active_days")
                if lock_constraints and "recent_active_days" in params
                else parsed.get("recent_active_days", 0)
            ),
            min_recent_volume_usd=float(
                params.get("min_recent_volume_usd")
                if lock_constraints and "min_recent_volume_usd" in params
                else parsed.get("min_recent_volume_usd", 0.0)
            ),
            recent_pnl_days=int(
                params.get("recent_pnl_days")
                if lock_constraints and "recent_pnl_days" in params
                else parsed.get("recent_pnl_days", 0)
            ),
            require_positive_recent_pnl=bool(
                params.get("require_positive_recent_pnl")
                if lock_constraints and "require_positive_recent_pnl" in params
                else parsed.get("require_positive_recent_pnl", False)
            ),
        )

        candidate_cards: list[dict[str, Any]] = []
        passed_count = 0
        high_score_count = 0
        skipped_empty_count = 0
        total = len(candidates_meta)
        prefer_high_score = bool(parsed.get("prefer_high_score", False))
        default_llm_budget = min(max(10 if prefer_high_score else 6, limit), 18 if prefer_high_score else 12)
        llm_profile_budget = int(params.get("max_llm_profiles") or default_llm_budget)
        llm_profile_used = 0
        preferred_categories: list[str] = list(parsed.get("preferred_categories") or [])
        oversampled_mode = source == "leaderboard" and total > limit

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
                    # 在线真实地址：根据人数动态控制单钱包拉取上限，兼顾样本充分性与批处理速度
                    default_cap = 300 if total >= 12 else 400
                    batch_max_trades = int(params.get("max_trades_per_wallet") or min(self.config.max_trades_per_wallet, default_cap))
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

                # 过采样高质量漏斗：在实时排行榜海选中，若遇到 0 成交的空壳/纯 Split 刷子账号，直接丢弃不污染结果榜
                if oversampled_mode and report.metrics.total_trades == 0:
                    skipped_empty_count += 1
                    self.emit_event(
                        "progress",
                        "analyze_batch",
                        f"[{idx}/{total}] {name} 无有效 CLOB 成交（疑似纯刷单/空壳号），已自动跳过",
                        {"current": idx, "total": total, "address": addr},
                    )
                    continue

                cat_match = _compute_category_match(
                    report.metrics.category_breakdown,
                    preferred_categories,
                    source_board=str(meta.get("source_board") or ""),
                )
                rep_dict = report.to_dict()
                sim_info = (
                    compute_trader_similarity(seed_metrics, rep_dict["metrics"])
                    if seed_metrics is not None
                    else None
                )
                card = _build_compact_candidate_card(
                    address=addr,
                    display_name=name,
                    report_dict=rep_dict,
                    category_match=cat_match,
                    similarity=sim_info,
                )
                candidate_cards.append(card)
                fv = report.metrics.filter_verdict
                if fv.passed:
                    passed_count += 1
                    if report.metrics.copyability_score >= 65.0:
                        high_score_count += 1
                status_word = "通过风控" if fv.passed else f"拦截({fv.tag})"
                sim_word = f" | 画像相似度 {sim_info['similarity_score']:.1f}%" if sim_info else ""
                match_word = (
                    f" | 命中板块:{','.join(cat_match['matched_categories']) or cat_match.get('source_board') or '是'}"
                    if preferred_categories and cat_match["matched"]
                    else (" | 非目标板块" if preferred_categories else "")
                )
                self.emit_event(
                    "candidate_done",
                    "analyze_batch",
                    f"[{idx}/{total}] {name} -> {status_word}{sim_word}{match_word} | 可跟单分 {report.metrics.copyability_score:.1f} | 延迟收益 ${report.metrics.delayed_total_pnl_usd:,.2f}",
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

            # 高质量早停：当在扩容池中已经凑齐目标数量（limit）位 >=65 分的优质通过交易员时，立即结束海选进入复核
            if oversampled_mode and high_score_count >= limit:
                self.emit_event(
                    "node_info",
                    "analyze_batch",
                    f"🎯 高质量漏斗早停：已发掘 {high_score_count} 位高分可跟单交易员（>=65分，满足目标 {limit} 名），提前结束扫描！",
                    {"high_score_count": high_score_count, "target_limit": limit},
                )
                break

        # 相似画像模式：按“通过风控优先 + 0.6*画像相似度 + 0.4*可跟单分”排序；常规模式按“风控 + 板块命中 + 可跟单分”排序
        if seed_profile is not None:
            candidate_cards.sort(
                key=lambda c: (
                    1 if c["metrics"]["filter_verdict"]["passed"] else 0,
                    0.6 * float((c.get("similarity") or {}).get("similarity_score", 0.0))
                    + 0.4 * float(c["metrics"]["copyability_score"]),
                ),
                reverse=True,
            )
        else:
            candidate_cards.sort(
                key=lambda c: (
                    1 if c["metrics"]["filter_verdict"]["passed"] else 0,
                    1 if (preferred_categories and (c.get("category_match") or {}).get("matched")) else 0,
                    float(c["metrics"]["copyability_score"]),
                ),
                reverse=True,
            )

        # 过采样模式下截取最优质的 Top limit 呈现（若通过风控人数多于 limit 则全部保留，把低分垃圾号淘汰出榜单）
        if oversampled_mode and len(candidate_cards) > limit:
            keep_n = max(limit, passed_count)
            candidate_cards = candidate_cards[:keep_n]
        rec_cap = 8 if prefer_high_score else 3
        recommended_addrs = [
            c["address"] for c in candidate_cards if c["metrics"]["filter_verdict"]["passed"]
        ][:rec_cap]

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
        parsed_constraints = dict(checkpoint.get("parsed_constraints") or {})
        seed_profile = checkpoint.get("seed_trader_profile")
        if seed_profile:
            parsed_constraints["seed_trader_profile"] = {
                "display_name": seed_profile.get("display_name"),
                "address": seed_profile.get("address"),
                "dominant_categories": seed_profile.get("dominant_categories"),
                "median_holding_hours": seed_profile.get("median_holding_hours"),
                "avg_entry_price": seed_profile.get("avg_entry_price"),
                "win_rate": seed_profile.get("win_rate"),
                "style_summary": seed_profile.get("style_summary"),
            }

        # 为控制上下文体积，只向 DeepSeek 传入精简指标、相似度与已有画像摘要
        compact_for_llm = [
            {
                "address": c["address"],
                "display_name": c["display_name"],
                "metrics": c["metrics"],
                "similarity": c.get("similarity"),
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
            "seed_trader_profile": seed_profile,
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
