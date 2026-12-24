"""Core typed data models for Polymarket trader research."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class Trade:
    """单笔 Polymarket 历史成交记录。"""

    trade_id: str
    address: str
    condition_id: str
    asset_id: str
    market_title: str
    category: str
    outcome: str  # e.g., "Yes" / "No" / team name
    side: str  # "BUY" or "SELL"
    price: float  # 0.0 ~ 1.0
    size: float  # share count
    usdc_value: float
    timestamp: int  # unix epoch seconds
    market_liquidity_usd: float = 0.0
    tx_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        """将当前成交对象序列化为普通字典，便于 JSON 输出或落库。"""
        return asdict(self)


@dataclass
class Position:
    """交易员在单个市场方向上的当前持仓或已结算历史仓位。"""

    condition_id: str
    asset_id: str
    market_title: str
    category: str
    outcome: str
    size: float
    avg_price: float
    current_price: float
    initial_value: float
    current_value: float
    realized_pnl: float
    unrealized_pnl: float
    closed: bool = False

    def to_dict(self) -> dict[str, Any]:
        """将仓位对象序列化为普通字典。"""
        return asdict(self)


@dataclass
class MarketSummary:
    """单个预测市场（按 `condition_id` 聚合）的盈亏与跟单衰减汇总。"""

    condition_id: str
    market_title: str
    category: str
    liquidity_usd: float
    trade_count: int
    outcomes_traded: list[str]
    buy_volume_usd: float
    sell_volume_usd: float
    net_pnl_usd: float
    roi: float
    holding_hours: float
    first_trade_ts: int
    last_trade_ts: int
    avg_entry_price: float
    delayed_pnl_usd: float
    delayed_roi: float
    is_both_sides: bool = False

    def to_dict(self) -> dict[str, Any]:
        """将单市场统计摘要序列化为普通字典。"""
        return asdict(self)


@dataclass
class FilterVerdict:
    """硬风控过滤结论（是否通过、风险标签与具体拦截原因）。"""

    passed: bool
    tag: str  # COPYABLE | WATCH | MM_BOT | ARB_BOT | ONE_HIT_LOTTERY | LOW_LIQUIDITY | HIGH_FREQ | NEGATIVE_EDGE
    reasons: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """将风控结论序列化为普通字典。"""
        return asdict(self)


@dataclass
class QuantMetrics:
    """完全由 Python 精确计算出的交易员量化指标（禁止交由 LLM 估算）。"""

    address: str
    total_trades: int
    unique_markets: int
    active_days: int
    trades_per_day: float
    total_buy_volume_usd: float
    total_realized_pnl_usd: float
    total_unrealized_pnl_usd: float
    total_pnl_usd: float
    overall_roi: float
    win_rate: float
    profit_factor: float
    max_drawdown_usd: float
    median_holding_hours: float
    avg_entry_price: float
    both_sides_market_ratio: float
    top_market_profit_share: float
    median_market_liquidity_usd: float
    sim_delay_seconds: int
    delayed_total_pnl_usd: float
    delayed_roi: float
    delay_retention_ratio: float  # delayed_pnl / original_pnl
    category_breakdown: dict[str, dict[str, float]]
    copyability_score: float  # 0 ~ 100
    filter_verdict: FilterVerdict
    recent_volume_days: int = 7
    recent_volume_usd: float = 0.0
    recent_trades_count: int = 0
    recent_pnl_days: int = 30
    recent_pnl_usd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """将量化指标卡片序列化为字典，供 Prompt 注入或 JSON 导出。"""
        data = asdict(self)
        return data


@dataclass
class LLMProfile:
    """由 DeepSeek 返回并经 Schema 校验后的交易员定性画像。"""

    verdict: str  # "RECOMMEND" | "WATCH" | "AVOID"
    style_summary: str
    edge_hypothesis: str
    strengths: list[str]
    red_flags: list[str]
    copy_advice: dict[str, Any]
    confidence: str  # "HIGH" | "MEDIUM" | "LOW"
    prompt_version: str = "v1"
    model: str = "deepseek-chat"
    token_usage: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """将定性画像序列化为普通字典。"""
        return asdict(self)


@dataclass
class TraderResearchReport:
    """单交易员完整调研报告（量化指标 + 代表案例 + 未平仓位 + LLM 画像）。"""

    address: str
    analyzed_at: int
    metrics: QuantMetrics
    top_winning_markets: list[MarketSummary]
    top_losing_markets: list[MarketSummary]
    open_positions: list[Position]
    llm_profile: LLMProfile | None = None

    def to_dict(self) -> dict[str, Any]:
        """将整份调研报告递归序列化为可 JSON 化的字典结构。"""
        return {
            "address": self.address,
            "analyzed_at": self.analyzed_at,
            "metrics": self.metrics.to_dict(),
            "top_winning_markets": [m.to_dict() for m in self.top_winning_markets],
            "top_losing_markets": [m.to_dict() for m in self.top_losing_markets],
            "open_positions": [p.to_dict() for p in self.open_positions],
            "llm_profile": self.llm_profile.to_dict() if self.llm_profile else None,
        }
