---
name: quant_audit
description: 深度审计 Polymarket 交易员是否真正可跟单（排查做市商、扛单浮亏陷阱、单笔彩票与延迟滑点衰减）
---

# 量化跟单深度审计流程（Quant Audit Skill）

当用户要求深度评估某位交易员或对比多位交易员的跟单质量时，严格执行以下审计步骤：
1. 调用 `get_trader_detail` 获取权威量化指标，重点核对三项“隐蔽陷阱”：
   - **未实现浮亏陷阱**：对比 `total_realized_pnl_usd` 与 `total_unrealized_pnl_usd`，若未实现浮亏吞噬超过 30% 已实现利润，必须重点预警“截断利润、放任扛单”。
   - **延迟衰减陷阱**：核查 `delay_retention_ratio`（60s 手动跟单应 >= 80%，15s 机跟应 >= 85%）。
   - **集中度与流动性陷阱**：检查 `top_market_profit_share`（>50% 需降仓）与 `median_market_liquidity_usd`。
2. 必要时调用 `query_trader_trades` 抽检亏损板块的实际建仓价格与时间间隔。
3. 给出明确的结论分级：**核心重仓 / 卫星分散 / 仅机跟试水 / 严禁跟单**，并附上具体的 `avoid_categories` 建议。
