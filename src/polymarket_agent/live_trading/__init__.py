"""真实跟单（Live Copy-Trading）模块：同比例从模拟盘同步、强额度熔断、CLOB 下单适配器与 4h AI 复盘。"""

from polymarket_agent.live_trading.engine import LiveCopyTradingEngine, compute_proportional_plan
from polymarket_agent.live_trading.executor import PolymarketCLOBExecutor

__all__ = ["LiveCopyTradingEngine", "PolymarketCLOBExecutor", "compute_proportional_plan"]
