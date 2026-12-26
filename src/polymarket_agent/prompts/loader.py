"""PromptOps helper: load versioned markdown templates and validate JSON outputs."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from polymarket_agent.models import LLMProfile


@dataclass(frozen=True)
class PromptTemplate:
    """带版本号的 Prompt 模板对象，封装 System 提示词与 User 占位符模板。"""

    name: str
    version: str
    system_prompt: str
    user_template: str

    def render_messages(self, variables: dict[str, Any]) -> list[dict[str, str]]:
        """将业务变量注入模板占位符，渲染为标准 OpenAI/DeepSeek `messages` 数组。

        Args:
            variables: 占位符键值对；字典与列表会自动格式化为缩进 JSON 字符串。

        Returns:
            包含 `system` 与 `user` 两条消息的列表。
        """
        user_content = self.user_template
        for key, value in variables.items():
            placeholder = "{{" + key + "}}"
            if isinstance(value, (dict, list)):
                rendered = json.dumps(value, ensure_ascii=False, indent=2)
            else:
                rendered = str(value)
            user_content = user_content.replace(placeholder, rendered)
        return [
            {"role": "system", "content": self.system_prompt.strip()},
            {"role": "user", "content": user_content.strip()},
        ]


def load_prompt_template(prompts_dir: Path, name: str, version: str = "v1") -> PromptTemplate:
    """从 `prompts/` 目录加载指定名称与版本号的 Markdown Prompt 模板文件。

    Args:
        prompts_dir: Prompt 模板所在目录路径。
        name: 模板逻辑名称（如 `trader_profiler`）。
        version: 模板版本号（如 `v1`），对应文件 `{name}_{version}.md`。

    Returns:
        解析后的 `PromptTemplate` 实例。

    Raises:
        FileNotFoundError: 模板文件不存在时抛出。
        ValueError: 模板缺少 `<!-- SYSTEM -->` 或 `<!-- USER -->` 分隔标记时抛出。
    """
    path = prompts_dir / f"{name}_{version}.md"
    if not path.is_file():
        raise FileNotFoundError(f"Prompt template not found: {path}")

    raw = path.read_text(encoding="utf-8")
    sys_marker = "<!-- SYSTEM -->"
    user_marker = "<!-- USER -->"
    if sys_marker not in raw or user_marker not in raw:
        raise ValueError(f"Prompt template {path} must contain {sys_marker} and {user_marker}")

    _, after_sys = raw.split(sys_marker, 1)
    system_part, user_part = after_sys.split(user_marker, 1)

    version_match = re.search(r"<!--\s*VERSION:\s*([A-Za-z0-9._-]+)\s*-->", raw)
    resolved_version = version_match.group(1) if version_match else version

    return PromptTemplate(
        name=name,
        version=resolved_version,
        system_prompt=system_part.strip(),
        user_template=user_part.strip(),
    )


def _strip_code_fence(text: str) -> str:
    """去除模型偶发输出的 ```json ... ``` Markdown 代码块围栏，便于稳定解析 JSON。"""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def parse_llm_profile(
    raw_text: str,
    *,
    prompt_version: str,
    model: str,
    token_usage: dict[str, int] | None = None,
    enforce_filter_rejection: bool = False,
) -> LLMProfile:
    """将 DeepSeek 返回的原始 JSON 文本解析、校验并转换为强类型 `LLMProfile`。

    Args:
        raw_text: 模型返回的原始字符串。
        prompt_version: 本次调用所用的 Prompt 版本号。
        model: 实际调用的模型名称。
        token_usage: Token 用量字典。
        enforce_filter_rejection: 是否启用硬风控护栏；为 `True` 时强制禁止模型输出 `RECOMMEND`。

    Returns:
        经字段规范化与风控护栏校验后的 `LLMProfile` 对象。

    Raises:
        json.JSONDecodeError: 返回文本不是合法 JSON 时抛出。
        ValueError: 顶层 JSON 不是对象字典时抛出。
    """
    cleaned = _strip_code_fence(raw_text)
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("LLM output must be a JSON object")

    verdict = str(data.get("verdict", "WATCH")).upper().strip()
    if verdict not in ("RECOMMEND", "WATCH", "AVOID"):
        verdict = "WATCH"

    # Hard guardrail: never allow LLM to recommend a wallet rejected by quant filter
    if enforce_filter_rejection and verdict == "RECOMMEND":
        verdict = "AVOID"

    confidence = str(data.get("confidence", "MEDIUM")).upper().strip()
    if confidence not in ("HIGH", "MEDIUM", "LOW"):
        confidence = "MEDIUM"

    style_summary = str(data.get("style_summary") or "未提供风格概述").strip()
    edge_hypothesis = str(data.get("edge_hypothesis") or "未提供盈利归因").strip()

    strengths_raw = data.get("strengths") or []
    red_flags_raw = data.get("red_flags") or []
    strengths = [str(x).strip() for x in strengths_raw if str(x).strip()]
    red_flags = [str(x).strip() for x in red_flags_raw if str(x).strip()]

    copy_advice = data.get("copy_advice")
    if not isinstance(copy_advice, dict):
        copy_advice = {
            "suitable_for_manual_copy": verdict == "RECOMMEND",
            "max_recommended_delay_seconds": 60,
            "suggested_position_cap_pct": 0 if verdict == "AVOID" else 5,
            "preferred_categories": [],
            "execution_notes": "请先小仓位观察验证。",
        }

    return LLMProfile(
        verdict=verdict,
        style_summary=style_summary,
        edge_hypothesis=edge_hypothesis,
        strengths=strengths,
        red_flags=red_flags,
        copy_advice=copy_advice,
        confidence=confidence,
        prompt_version=prompt_version,
        model=model,
        token_usage=token_usage or {},
    )


VALID_LEADERBOARD_CATEGORIES = ("OVERALL", "ESPORTS", "SPORTS", "POLITICS", "CRYPTO", "ECONOMICS", "TECH")
CATEGORY_TO_LEADERBOARD = {
    "esports": "ESPORTS",
    "esport": "ESPORTS",
    "gaming": "ESPORTS",
    "sports": "SPORTS",
    "sport": "SPORTS",
    "politics": "POLITICS",
    "politic": "POLITICS",
    "crypto": "CRYPTO",
    "macro": "ECONOMICS",
    "economics": "ECONOMICS",
    "economy": "ECONOMICS",
    "finance": "ECONOMICS",
    "tech": "TECH",
    "technology": "TECH",
    "ai": "TECH",
}


def parse_intent_json(raw_text: str, defaults: dict[str, Any]) -> dict[str, Any]:
    """解析并校验意图解析节点输出的筛选参数与数据源调度 JSON，缺失字段自动回退默认值。

    Args:
        raw_text: LLM 返回的原始 JSON 文本。
        defaults: 界面或请求传入的默认参数字典。

    Returns:
        规范化后的筛选参数与数据源调度字典。
    """
    cleaned = _strip_code_fence(raw_text)
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Intent parser output must be a JSON object")

    def _num(key: str, fallback: float, low: float, high: float) -> float:
        """安全解析单个数值字段并限制在合法范围 `[low, high]` 内。"""
        try:
            val = float(data.get(key, fallback))
        except (TypeError, ValueError):
            val = fallback
        return max(low, min(high, val))

    cats_raw = data.get("preferred_categories")
    preferred_categories = (
        [str(c).strip() for c in cats_raw if str(c).strip()]
        if isinstance(cats_raw, list)
        else list(defaults.get("preferred_categories") or [])
    )

    lb_cats_raw = data.get("leaderboard_categories")
    leaderboard_categories: list[str] = []
    if isinstance(lb_cats_raw, list):
        for item in lb_cats_raw:
            up = str(item).strip().upper()
            if up in VALID_LEADERBOARD_CATEGORIES and up not in leaderboard_categories:
                leaderboard_categories.append(up)

    if not leaderboard_categories:
        for pref in preferred_categories:
            mapped = CATEGORY_TO_LEADERBOARD.get(pref.lower())
            if mapped and mapped not in leaderboard_categories:
                leaderboard_categories.append(mapped)

    lb_cat = str(data.get("leaderboard_category") or defaults.get("leaderboard_category") or "OVERALL").upper()
    if lb_cat not in VALID_LEADERBOARD_CATEGORIES:
        lb_cat = "OVERALL"

    if not leaderboard_categories:
        leaderboard_categories = [lb_cat]
    elif lb_cat == "OVERALL" and len(leaderboard_categories) >= 1:
        lb_cat = leaderboard_categories[0]

    raw_source = str(data.get("source") or defaults.get("inferred_source") or "leaderboard").strip().lower()
    if raw_source not in ("leaderboard", "demo_pool", "custom_addresses"):
        raw_source = "leaderboard"

    candidate_limit = int(_num("candidate_limit", float(defaults.get("candidate_limit", 10)), 1.0, 60.0))

    recent_active_days = int(_num("recent_active_days", float(defaults.get("recent_active_days", 0)), 0.0, 365.0))
    min_recent_volume_usd = round(
        _num("min_recent_volume_usd", float(defaults.get("min_recent_volume_usd", 0.0)), 0.0, 100_000_000.0), 2
    )
    if recent_active_days > 0 and min_recent_volume_usd <= 0:
        min_recent_volume_usd = 1.0

    recent_pnl_days = int(_num("recent_pnl_days", float(defaults.get("recent_pnl_days", 0)), 0.0, 365.0))
    require_positive_recent_pnl = bool(data.get("require_positive_recent_pnl", defaults.get("require_positive_recent_pnl", False)))
    if require_positive_recent_pnl and recent_pnl_days <= 0:
        recent_pnl_days = 30

    lb_period = str(data.get("leaderboard_time_period") or defaults.get("leaderboard_time_period") or "MONTH").strip().upper()
    if lb_period not in ("DAY", "WEEK", "MONTH", "ALL"):
        lb_period = "MONTH"

    prefer_high_score = bool(data.get("prefer_high_score", defaults.get("prefer_high_score", False)))
    similar_to_trader = str(data.get("similar_to_trader") or defaults.get("similar_to_trader") or "").strip()

    return {
        "source": raw_source,
        "candidate_limit": candidate_limit,
        "capital_usd": round(_num("capital_usd", float(defaults.get("capital_usd", 5000.0)), 100.0, 10_000_000.0), 2),
        "sim_delay_seconds": int(_num("sim_delay_seconds", float(defaults.get("sim_delay_seconds", 60)), 5.0, 3600.0)),
        "min_median_holding_hours": round(
            _num("min_median_holding_hours", float(defaults.get("min_median_holding_hours", 2.0)), 0.1, 720.0), 2
        ),
        "min_market_liquidity_usd": round(
            _num("min_market_liquidity_usd", float(defaults.get("min_market_liquidity_usd", 20000.0)), 0.0, 5_000_000.0),
            2,
        ),
        "preferred_categories": preferred_categories,
        "leaderboard_categories": leaderboard_categories,
        "leaderboard_category": lb_cat,
        "leaderboard_time_period": lb_period,
        "recent_active_days": recent_active_days,
        "min_recent_volume_usd": min_recent_volume_usd,
        "recent_pnl_days": recent_pnl_days,
        "require_positive_recent_pnl": require_positive_recent_pnl,
        "prefer_high_score": prefer_high_score,
        "similar_to_trader": similar_to_trader,
        "summary": str(data.get("summary") or "按用户设定的跟单约束执行批量海选").strip(),
    }


def parse_comparison_json(raw_text: str) -> dict[str, Any]:
    """解析并校验组合对比节点输出的横向对比与资金配比 JSON。

    Args:
        raw_text: DeepSeek 返回的原始 JSON 文本。

    Returns:
        包含 `executive_summary`、`recommended_allocation`、`complementarity_analysis` 等字段的字典。
    """
    cleaned = _strip_code_fence(raw_text)
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Portfolio comparator output must be a JSON object")

    allocations_raw = data.get("recommended_allocation")
    allocations: list[dict[str, Any]] = []
    if isinstance(allocations_raw, list):
        for item in allocations_raw:
            if not isinstance(item, dict):
                continue
            allocations.append(
                {
                    "address": str(item.get("address") or ""),
                    "label": str(item.get("label") or "候选交易员"),
                    "weight_pct": float(item.get("weight_pct") or 0),
                    "rationale": str(item.get("rationale") or ""),
                    "avoid_categories": [
                        str(x) for x in (item.get("avoid_categories") or []) if str(x).strip()
                    ],
                }
            )

    return {
        "executive_summary": str(data.get("executive_summary") or "已完成多交易员横向对比。").strip(),
        "recommended_allocation": allocations,
        "complementarity_analysis": str(data.get("complementarity_analysis") or "").strip(),
        "portfolio_red_flags": [
            str(x).strip() for x in (data.get("portfolio_red_flags") or []) if str(x).strip()
        ],
        "execution_playbook": [
            str(x).strip() for x in (data.get("execution_playbook") or []) if str(x).strip()
        ],
    }


def parse_copy_review_json(
    raw_text: str,
    current_params: dict[str, Any],
    *,
    force_stop_reason: str | None = None,
) -> dict[str, Any]:
    """解析并校验 4 小时模拟跟单 AI 复盘决策 JSON，并对所有参数做安全边界钳制。

    Args:
        raw_text: DeepSeek 返回的原始 JSON 文本。
        current_params: 当前生效的跟单参数字典，用于缺省回退。
        force_stop_reason: 代码级硬熔断原因；非空时无论 LLM 返回什么都强制改写为 `STOP`。

    Returns:
        规范化后的复盘决策字典（`action`、`summary`、`drift_signals`、`recommended_params`、`confidence`）。
    """
    cleaned = _strip_code_fence(raw_text)
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("Copy review output must be a JSON object")

    action = str(data.get("action") or "KEEP").upper().strip()
    if action not in ("KEEP", "ADJUST_PARAMS", "PAUSE", "STOP"):
        action = "KEEP"

    rec_raw = data.get("recommended_params") if isinstance(data.get("recommended_params"), dict) else {}

    def _clamp_num(key: str, low: float, high: float, ndigits: int = 3) -> float:
        """读取推荐数值参数并钳制到安全风控区间内。"""
        fallback = float(current_params.get(key, low))
        try:
            val = float(rec_raw.get(key, fallback))
        except (TypeError, ValueError):
            val = fallback
        return round(max(low, min(high, val)), ndigits)

    avoid_raw = rec_raw.get("avoid_categories", current_params.get("avoid_categories", []))
    avoid_categories = (
        sorted({str(x).strip() for x in avoid_raw if str(x).strip()})
        if isinstance(avoid_raw, list)
        else list(current_params.get("avoid_categories") or [])
    )

    recommended_params = {
        "max_position_pct": _clamp_num("max_position_pct", 1.0, 25.0, 2),
        "max_delay_seconds": int(_clamp_num("max_delay_seconds", 10.0, 600.0, 0)),
        "max_slippage_cents": _clamp_num("max_slippage_cents", 0.005, 0.08, 4),
        "stop_loss_pct": _clamp_num("stop_loss_pct", 0.10, 0.60, 3),
        "max_drawdown_stop_pct": _clamp_num("max_drawdown_stop_pct", 0.05, 0.40, 3),
        "avoid_categories": avoid_categories,
    }

    drift_signals = [
        str(x).strip() for x in (data.get("drift_signals") or []) if str(x).strip()
    ]
    summary = str(data.get("summary") or "已完成 4 小时模拟跟单复盘分析。").strip()

    # 代码级硬熔断护栏：触发最大回撤红线时强制停止跟单
    if force_stop_reason:
        action = "STOP"
        if force_stop_reason not in drift_signals:
            drift_signals.insert(0, force_stop_reason)
        if "熔断" not in summary:
            summary = f"【代码风控硬熔断】{force_stop_reason}。{summary}"

    confidence = str(data.get("confidence") or "MEDIUM").upper().strip()
    if confidence not in ("HIGH", "MEDIUM", "LOW"):
        confidence = "MEDIUM"

    return {
        "action": action,
        "summary": summary,
        "drift_signals": drift_signals,
        "recommended_params": recommended_params,
        "confidence": confidence,
    }
