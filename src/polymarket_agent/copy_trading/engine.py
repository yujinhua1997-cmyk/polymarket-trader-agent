"""智能模拟跟单引擎：模拟镜像成交、滑点/板块拦截、绩效漂移统计与 DeepSeek 4h 自动风控复盘。"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections import defaultdict
from typing import Any

from polymarket_agent.clients.deepseek import DeepSeekAPIError, DeepSeekClient
from polymarket_agent.clients.polymarket import PolymarketAPIError, PolymarketClient
from polymarket_agent.config import AppConfig
from polymarket_agent.demo_data import get_demo_cases
from polymarket_agent.prompts.loader import load_prompt_template, parse_copy_review_json
from polymarket_agent.storage.sqlite_store import SQLiteStore


def _extract_tunable_params(sub: dict[str, Any]) -> dict[str, Any]:
    """从订阅记录中提取可由 AI 或人工调整的核心跟单风控参数子集。"""
    return {
        "max_position_pct": float(sub["max_position_pct"]),
        "max_delay_seconds": int(sub["max_delay_seconds"]),
        "max_slippage_cents": float(sub["max_slippage_cents"]),
        "stop_loss_pct": float(sub["stop_loss_pct"]),
        "max_drawdown_stop_pct": float(sub["max_drawdown_stop_pct"]),
        "avoid_categories": list(sub.get("avoid_categories") or []),
    }


def _deterministic_copy_review(
    sub: dict[str, Any],
    post_metrics: dict[str, Any],
    force_stop_reason: str | None = None,
) -> dict[str, Any]:
    """无 DeepSeek Key 或调用异常时的确定性规则复盘兜底器，保证每 4 小时风控不中断。

    Args:
        sub: 当前模拟跟单订阅字典。
        post_metrics: Python 引擎计算出的跟单后绩效与漂移指标字典。
        force_stop_reason: 触发代码硬熔断时的原因字符串。

    Returns:
        符合 `copy_review_v1` Schema 的结构化决策字典。
    """
    cur = _extract_tunable_params(sub)
    rec = dict(cur)
    rec["avoid_categories"] = list(cur["avoid_categories"])
    signals: list[str] = []

    dd = float(post_metrics["max_drawdown_pct"])
    dd_limit = float(sub["max_drawdown_stop_pct"])
    avg_slip = float(post_metrics["avg_slippage_cents"])
    paper_roi = float(post_metrics["paper_roi"])
    losing_cats: list[str] = list(post_metrics.get("losing_categories") or [])
    skipped_slip = int(post_metrics.get("skipped_slippage_count", 0))
    filled_count = int(post_metrics.get("filled_orders", 0))

    if force_stop_reason or dd >= dd_limit:
        reason = force_stop_reason or f"模拟最大回撤 {dd:.1%} 已触及熔断上限 {dd_limit:.1%}"
        signals.append(reason)
        return {
            "action": "STOP",
            "summary": f"【触发风控停止】{reason}，当前模拟收益率 {paper_roi:.1%}，系统判定立即停止模拟跟单以锁定风险。",
            "drift_signals": signals,
            "recommended_params": rec,
            "confidence": "HIGH",
        }

    adjusted = False
    if losing_cats:
        new_avoids = [c for c in losing_cats if c not in rec["avoid_categories"]]
        if new_avoids:
            rec["avoid_categories"] = sorted(set(rec["avoid_categories"]) | set(new_avoids))
            signals.append(f"检测到新增亏损板块 {', '.join(new_avoids)}，建议加入避开板块黑名单")
            adjusted = True

    if avg_slip > float(cur["max_slippage_cents"]) * 0.85 or skipped_slip >= 2:
        new_pos = max(2.0, round(float(rec["max_position_pct"]) * 0.75, 2))
        new_slip = max(0.01, round(float(rec["max_slippage_cents"]) * 0.85, 4))
        rec["max_position_pct"] = new_pos
        rec["max_slippage_cents"] = new_slip
        signals.append(
            f"实际平均滑点 {avg_slip:.3f} 偏高（已拦截 {skipped_slip} 笔），建议收紧单笔仓位至 {new_pos}%、滑点上限至 {new_slip}"
        )
        adjusted = True

    if dd >= dd_limit * 0.65:
        new_pos = max(2.0, round(float(rec["max_position_pct"]) * 0.7, 2))
        new_sl = max(0.15, round(float(rec["stop_loss_pct"]) * 0.85, 3))
        rec["max_position_pct"] = new_pos
        rec["stop_loss_pct"] = new_sl
        signals.append(f"当前回撤 {dd:.1%} 已超过熔断线 65%，主动收缩仓位上限至 {new_pos}%、止损收紧至 {new_sl:.0%}")
        adjusted = True

    if paper_roi <= -0.08 and filled_count >= 3:
        signals.append(f"连续 {filled_count} 笔跟单后模拟收益率跌至 {paper_roi:.1%}，建议暂停跟单观察")
        return {
            "action": "PAUSE",
            "summary": f"跟单后组合收益率滑落至 {paper_roi:.1%}（最大回撤 {dd:.1%}），建议暂停跟单并等待交易员状态企稳。",
            "drift_signals": signals,
            "recommended_params": rec,
            "confidence": "HIGH",
        }

    if adjusted:
        return {
            "action": "ADJUST_PARAMS",
            "summary": f"模拟跟单整体可控（ROI {paper_roi:.1%}，回撤 {dd:.1%}），但检测到局部漂移或滑点升高，已给出收紧参数建议。",
            "drift_signals": signals,
            "recommended_params": rec,
            "confidence": "MEDIUM",
        }

    signals.append(f"模拟跟单运行平稳：已成交 {filled_count} 笔，模拟 ROI {paper_roi:.1%}，最大回撤 {dd:.1%}")
    return {
        "action": "KEEP",
        "summary": f"近 4 小时模拟跟单表现符合预期（模拟 ROI {paper_roi:.1%}，最大回撤 {dd:.1%}，平均滑点 {avg_slip:.3f}），建议保持当前参数继续跟单。",
        "drift_signals": signals,
        "recommended_params": rec,
        "confidence": "HIGH" if filled_count >= 2 else "MEDIUM",
    }


class CopyTradingEngine:
    """管理交易员模拟跟单全生命周期的核心引擎（入池、镜像成交、4h AI 复盘与调参）。"""

    def __init__(self, config: AppConfig, store: SQLiteStore) -> None:
        """初始化智能模拟跟单引擎。

        Args:
            config: 全局应用配置。
            store: SQLite 持久化仓库。
        """
        self.config = config
        self.store = store

    def enroll_trader(self, payload: dict[str, Any]) -> dict[str, Any]:
        """将已分析的交易员加入智能模拟跟单池，并可选执行一次初始同步。

        Args:
            payload: 入池配置字典（地址、名称、分配资金、单笔仓位上限、延迟、滑点、止损、避开板块、复盘周期等）。

        Returns:
            创建并完成初始同步后的订阅详情字典。

        Raises:
            ValueError: 缺少合法钱包地址或资金参数无效时抛出。
        """
        address = str(payload.get("address") or "").strip().lower()
        if not address.startswith("0x") or len(address) < 10:
            raise ValueError("请输入合法的 0x 开头钱包地址")

        allocation = float(payload.get("allocation_usd", 1000.0))
        if allocation < 50.0:
            raise ValueError("模拟跟单分配资金不能低于 50 USD")

        demo_cases = get_demo_cases()
        demo_key = str(payload.get("demo_key") or "").strip()
        if not demo_key:
            for k, c in demo_cases.items():
                if c.address.lower() == address:
                    demo_key = k
                    break

        source = "demo" if demo_key else str(payload.get("source") or "live")
        display_name = str(payload.get("display_name") or demo_key or f"{address[:10]}...{address[-4:]}").strip()

        sub_id = f"copy_{uuid.uuid4().hex[:10]}"
        now = int(time.time())
        interval_hours = max(0.1, min(168.0, float(payload.get("review_interval_hours", 4.0))))

        avoid_raw = payload.get("avoid_categories") or []
        if isinstance(avoid_raw, str):
            avoid_cats = [x.strip() for x in avoid_raw.split(",") if x.strip()]
        else:
            avoid_cats = [str(x).strip() for x in avoid_raw if str(x).strip()]

        sub = self.store.create_copy_subscription(
            {
                "sub_id": sub_id,
                "address": address,
                "display_name": display_name,
                "source": source,
                "demo_key": demo_key,
                "status": "active",
                "allocation_usd": round(allocation, 2),
                "max_position_pct": max(1.0, min(25.0, float(payload.get("max_position_pct", 5.0)))),
                "max_delay_seconds": max(5, min(3600, int(payload.get("max_delay_seconds", 60)))),
                "max_slippage_cents": max(0.005, min(0.10, float(payload.get("max_slippage_cents", 0.025)))),
                "stop_loss_pct": max(0.05, min(0.80, float(payload.get("stop_loss_pct", 0.30)))),
                "max_drawdown_stop_pct": max(0.05, min(0.50, float(payload.get("max_drawdown_stop_pct", 0.15)))),
                "avoid_categories": sorted(set(avoid_cats)),
                "auto_apply_ai": bool(payload.get("auto_apply_ai", True)),
                "review_interval_hours": interval_hours,
                "baseline_metrics": payload.get("baseline_metrics") or {},
                "last_synced_ts": now - 86400 * 3,  # 允许首次同步镜像近 3 天活跃开仓作为初始体验
                "next_review_at": now + int(interval_hours * 3600),
            }
        )

        # 入池后初始同步：样例池 1ms 内同步完成；实时链上地址改由后台线程异步执行，避免阻塞入池按钮卡死
        if payload.get("initial_sync", True):
            if source == "demo" or bool(payload.get("sync_blocking", False)):
                try:
                    self.sync_subscription(sub_id, scenario="normal")
                except Exception:
                    pass
            else:
                def _bg_initial_sync() -> None:
                    """在后台线程执行首次实时跟单成交同步，确保前端入池操作毫秒级返回。"""
                    try:
                        self.sync_subscription(sub_id, scenario="normal")
                    except Exception:
                        pass

                threading.Thread(
                    target=_bg_initial_sync,
                    name=f"copy-init-sync-{sub_id}",
                    daemon=True,
                ).start()
        return self.get_subscription_detail(sub_id) or sub

    def _apply_paper_order(
        self,
        sub: dict[str, Any],
        *,
        source_trade_id: str,
        condition_id: str,
        market_title: str,
        category: str,
        outcome: str,
        side: str,
        trader_price: float,
        sim_fill_price: float,
        pnl_ratio: float,
        trade_ts: int,
    ) -> tuple[dict[str, Any], float]:
        """按当前模拟跟单风控参数执行或拦截单笔镜像订单，并计算该笔模拟盈亏。

        Args:
            sub: 当前订阅记录字典。
            source_trade_id: 源交易唯一 ID（用于幂等去重）。
            condition_id: 市场 ID。
            market_title: 市场标题。
            category: 市场板块。
            outcome: 押注方向（如 Yes/No）。
            side: 交易方向（BUY/SELL）。
            trader_price: 交易员原始成交价。
            sim_fill_price: 模拟延迟后的跟单成交价。
            pnl_ratio: 该笔模拟交易的阶段盈亏比率（用于更新模拟账本净值）。
            trade_ts: 成交时间戳。

        Returns:
            `(order_dict, realized_pnl_delta)` 二元组。
        """
        avoid_set = {c.lower() for c in (sub.get("avoid_categories") or [])}
        slippage_cents = round(abs(sim_fill_price - trader_price), 4)
        max_slip = float(sub["max_slippage_cents"])
        stop_loss_pct = float(sub["stop_loss_pct"])

        max_notional = float(sub["allocation_usd"]) * (float(sub["max_position_pct"]) / 100.0)
        notional = round(min(max_notional, max(25.0, float(sub["cash_usd"]) * 0.25)), 2)

        status = "FILLED"
        skip_reason = ""
        pnl_usd = 0.0
        shares = round(notional / max(0.02, sim_fill_price), 2)

        if category.lower() in avoid_set:
            status = "SKIPPED_AVOID_CATEGORY"
            skip_reason = f"板块 {category} 位于避开黑名单"
            notional = 0.0
            shares = 0.0
        elif slippage_cents > max_slip:
            status = "SKIPPED_SLIPPAGE"
            skip_reason = f"模拟滑点 {slippage_cents:.3f} 超过上限 {max_slip:.3f}"
            notional = 0.0
            shares = 0.0
        elif notional < 10.0:
            status = "SKIPPED_CAP"
            skip_reason = "可用模拟保证金不足"
            notional = 0.0
            shares = 0.0
        else:
            # 应用单笔止损保护
            effective_ratio = pnl_ratio
            if effective_ratio < -stop_loss_pct:
                effective_ratio = -stop_loss_pct
                status = "STOPPED_OUT"
                skip_reason = f"触发单笔止损线 -{stop_loss_pct:.0%}"
            pnl_usd = round(notional * effective_ratio, 2)

        order = {
            "sub_id": sub["sub_id"],
            "source_trade_id": source_trade_id,
            "condition_id": condition_id,
            "market_title": market_title,
            "category": category,
            "outcome": outcome,
            "side": side,
            "trader_price": round(trader_price, 4),
            "sim_fill_price": round(sim_fill_price, 4),
            "slippage_cents": slippage_cents,
            "shares": shares,
            "notional_usd": notional,
            "status": status,
            "skip_reason": skip_reason,
            "pnl_usd": pnl_usd,
            "trade_ts": trade_ts,
        }
        return order, pnl_usd

    def _open_paper_buy_order(
        self,
        sub: dict[str, Any],
        *,
        available_cash: float,
        source_trade_id: str,
        condition_id: str,
        market_title: str,
        category: str,
        outcome: str,
        trader_price: float,
        sim_fill_price: float,
        trade_ts: int,
    ) -> tuple[dict[str, Any], float]:
        """参考 `polymarket-rust-copy-bot` 账本模型执行一笔真实模拟跟单 `BUY` 开仓（初始状态为未平仓 `OPEN`）。

        Args:
            sub: 当前订阅记录字典。
            available_cash: 当前账户可用空闲模拟现金（已扣除其他未平仓单占用的本金）。
            source_trade_id: 源交易唯一 ID（幂等去重）。
            condition_id: 市场 ID。
            market_title: 市场标题。
            category: 市场板块。
            outcome: 押注方向（Yes/No 等）。
            trader_price: 交易员原始买入价。
            sim_fill_price: 叠加延迟滑点后的模拟买入成交价。
            trade_ts: 源成交时间戳。

        Returns:
            `(order_dict, cash_used_usd)` 二元组；开仓阶段已实现盈亏固定为 `0.0`，平仓或结算后才结算盈亏。
        """
        avoid_set = {c.lower() for c in (sub.get("avoid_categories") or [])}
        slippage_cents = round(abs(sim_fill_price - trader_price), 4)
        max_slip = float(sub["max_slippage_cents"])

        max_notional = float(sub["allocation_usd"]) * (float(sub["max_position_pct"]) / 100.0)
        notional = round(min(max_notional, available_cash), 2)

        status = "OPEN"
        position_status = "OPEN"
        skip_reason = ""
        shares = 0.0
        cash_used = 0.0

        if category.lower() in avoid_set:
            status = "SKIPPED_AVOID_CATEGORY"
            position_status = "SKIPPED"
            skip_reason = f"板块 {category} 位于避开黑名单"
            notional = 0.0
        elif slippage_cents > max_slip:
            status = "SKIPPED_SLIPPAGE"
            position_status = "SKIPPED"
            skip_reason = f"模拟滑点 {slippage_cents:.3f} 超过上限 {max_slip:.3f}"
            notional = 0.0
        elif notional < 10.0:
            status = "SKIPPED_CAP"
            position_status = "SKIPPED"
            skip_reason = f"可用空闲模拟现金不足（当前可用 ${available_cash:,.2f}）"
            notional = 0.0
        else:
            shares = round(notional / max(0.02, sim_fill_price), 4)
            cash_used = notional

        order = {
            "sub_id": sub["sub_id"],
            "source_trade_id": source_trade_id,
            "condition_id": condition_id,
            "market_title": market_title,
            "category": category,
            "outcome": outcome,
            "side": "BUY",
            "trader_price": round(trader_price, 4),
            "sim_fill_price": round(sim_fill_price, 4),
            "slippage_cents": slippage_cents,
            "shares": shares,
            "notional_usd": notional,
            "status": status,
            "position_status": position_status,
            "exit_price": 0.0,
            "closed_at": 0,
            "skip_reason": skip_reason,
            "pnl_usd": 0.0,
            "trade_ts": trade_ts,
        }
        return order, cash_used

    def sync_subscription(
        self,
        sub_id: str,
        *,
        scenario: str = "normal",
        injected_trades: list[Any] | None = None,
        injected_resolutions: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """同步目标交易员最新开平仓与市场结算（参考 `polymarket-rust-copy-bot`：BUY 开仓为未平仓 OPEN，跟卖或市场结算后平仓并结算盈亏）。

        Args:
            sub_id: 订阅 ID。
            scenario: 仅对 `source='demo'` 单元测试样例生效的模拟情景。
            injected_trades: 可选注入 `Trade` 列表（便于确定性测试开仓与跟卖平仓闭环）。
            injected_resolutions: 可选注入市场结算结果映射（便于确定性测试市场结算平仓）。

        Returns:
            包含 `new_orders`、`closed_orders` 与最新 `subscription` 状态的字典。
        """
        sub = self.store.get_copy_subscription(sub_id)
        if not sub:
            raise ValueError(f"模拟跟单不存在: {sub_id}")
        if sub["status"] != "active":
            return {"sub_id": sub_id, "new_orders": 0, "closed_orders": 0, "subscription": sub}

        now = int(time.time())
        step = int(sub["sim_step_count"]) + 1
        new_orders_count = 0
        closed_orders_count = 0
        pnl_delta_total = 0.0
        latest_ts = int(sub["last_synced_ts"])

        if sub["source"] == "demo" and injected_trades is None:
            batch = self._generate_demo_copy_trades(sub, step=step, scenario=scenario, now_ts=now)
            for item in batch:
                order, pnl_delta = self._apply_paper_order(sub, **item)
                if self.store.insert_copy_order(order):
                    new_orders_count += 1
                    pnl_delta_total += pnl_delta
                latest_ts = max(latest_ts, int(item["trade_ts"]))

            realized = round(float(sub["realized_pnl_usd"]) + pnl_delta_total, 2)
            equity = round(max(0.0, float(sub["allocation_usd"]) + realized), 2)
            peak = max(float(sub["peak_equity_usd"]), equity)
            dd_pct = round(max(float(sub["max_drawdown_pct"]), (peak - equity) / peak if peak > 0 else 0.0), 4)
            updated = self.store.update_copy_subscription(
                sub_id,
                {
                    "realized_pnl_usd": realized,
                    "cash_usd": equity,
                    "equity_usd": equity,
                    "peak_equity_usd": peak,
                    "max_drawdown_pct": dd_pct,
                    "sim_step_count": step,
                    "last_synced_ts": latest_ts,
                },
            )
            return {"sub_id": sub_id, "new_orders": new_orders_count, "closed_orders": 0, "subscription": updated}

        # --- 真实交易员模拟盘：BUY 开仓(OPEN) -> SELL 跟卖平仓(CLOSED_SOLD) -> 市场结算平仓(CLOSED_SETTLED) ---
        pm: PolymarketClient | None = None
        if injected_trades is not None:
            trades = list(injected_trades)
        else:
            pm = PolymarketClient(timeout=min(float(self.config.http_timeout), 12.0), store=self.store)
            try:
                trades = pm.fetch_trades(sub["address"], max_trades=80)
            except PolymarketAPIError as exc:
                raise RuntimeError(f"同步真实交易员 {sub['address']} 成交失败：{exc}") from exc

        # 按时间升序筛选新增的 BUY / SELL 成交（单次最多处理 12 笔保持稳定节奏）
        fresh_trades = sorted(
            [t for t in trades if t.timestamp > latest_ts and t.side in ("BUY", "SELL")],
            key=lambda x: (x.timestamp, x.trade_id),
        )[-12:]
        if fresh_trades and pm is not None:
            pm.enrich_markets(fresh_trades)

        delay_factor = min(0.04, 0.004 + (int(sub["max_delay_seconds"]) / 600.0) * 0.015)
        available_cash = float(sub["cash_usd"])

        for t in fresh_trades:
            if t.side == "BUY":
                sim_buy_price = min(0.98, round(t.price + delay_factor, 4))
                order, cash_used = self._open_paper_buy_order(
                    sub,
                    available_cash=available_cash,
                    source_trade_id=t.trade_id,
                    condition_id=t.condition_id,
                    market_title=t.market_title,
                    category=t.category,
                    outcome=t.outcome,
                    trader_price=t.price,
                    sim_fill_price=sim_buy_price,
                    trade_ts=t.timestamp,
                )
                if self.store.insert_copy_order(order):
                    new_orders_count += 1
                    available_cash = round(max(0.0, available_cash - cash_used), 2)
            elif t.side == "SELL":
                # 目标交易员卖出时，关闭同订阅下对应 (condition_id, outcome) 的未平仓单并精确结算盈亏
                open_matches = [
                    o
                    for o in self.store.list_open_copy_orders(sub_id)
                    if o["condition_id"] == t.condition_id and str(o["outcome"]).lower() == str(t.outcome).lower()
                ]
                if open_matches:
                    sim_sell_price = max(0.01, round(t.price - delay_factor, 4))
                    for o in open_matches:
                        proceeds = round(float(o["shares"]) * sim_sell_price, 2)
                        pnl_usd = round(proceeds - float(o["notional_usd"]), 2)
                        closed = self.store.close_copy_order(
                            int(o["id"]),
                            status="CLOSED_SOLD",
                            exit_price=sim_sell_price,
                            pnl_usd=pnl_usd,
                            closed_at=t.timestamp,
                            skip_reason=f"跟随交易员卖出平仓 (原卖价 {t.price:.3f} → 模拟卖价 {sim_sell_price:.3f})",
                        )
                        if closed:
                            closed_orders_count += 1
                            available_cash = round(available_cash + proceeds, 2)
            latest_ts = max(latest_ts, t.timestamp)

        # 检查剩余未平仓单是否已市场结算（只查未平仓市场，不做高频浮盈盯市）
        open_orders = self.store.list_open_copy_orders(sub_id)
        if open_orders:
            open_cids = [o["condition_id"] for o in open_orders]
            if injected_resolutions is not None:
                resolutions = injected_resolutions
            else:
                if pm is None:
                    pm = PolymarketClient(timeout=min(float(self.config.http_timeout), 12.0), store=self.store)
                resolutions = pm.fetch_market_resolutions(open_cids)

            for o in open_orders:
                res = resolutions.get(o["condition_id"])
                if not res or not res.get("resolved"):
                    continue
                payout_map = res.get("outcome_payouts") or {}
                payout_price = float(payout_map.get(str(o["outcome"]).lower(), 0.0))
                payout = round(float(o["shares"]) * payout_price, 2)
                pnl_usd = round(payout - float(o["notional_usd"]), 2)
                reason = "市场已结算·盈利 (赔付 $1.00/份)" if payout_price >= 0.99 else "市场已结算·归零 (赔付 $0.00/份)"
                if self.store.close_copy_order(
                    int(o["id"]),
                    status="CLOSED_SETTLED",
                    exit_price=payout_price,
                    pnl_usd=pnl_usd,
                    closed_at=now,
                    skip_reason=reason,
                ):
                    closed_orders_count += 1

        # 基于完整订单台账精确重算账本（零累加漂移：未平仓按成本计价，仅已平仓计入 realized_pnl）
        all_orders = self.store.list_copy_orders(sub_id, limit=500)
        closed_list = [
            o
            for o in all_orders
            if o.get("position_status") == "CLOSED"
            or o["status"] in ("CLOSED_SOLD", "CLOSED_SETTLED", "FILLED", "STOPPED_OUT")
        ]
        open_list = [
            o for o in all_orders if o.get("position_status") == "OPEN" or o["status"] == "OPEN"
        ]
        allocation = float(sub["allocation_usd"])
        realized = round(sum(float(o["pnl_usd"]) for o in closed_list), 2)
        open_cost = round(sum(float(o["notional_usd"]) for o in open_list), 2)
        equity = round(max(0.0, allocation + realized), 2)
        cash_free = round(max(0.0, equity - open_cost), 2)
        peak = max(float(sub["peak_equity_usd"]), equity)
        dd_pct = round(max(float(sub["max_drawdown_pct"]), (peak - equity) / peak if peak > 0 else 0.0), 4)

        updated = self.store.update_copy_subscription(
            sub_id,
            {
                "realized_pnl_usd": realized,
                "cash_usd": cash_free,
                "equity_usd": equity,
                "peak_equity_usd": peak,
                "max_drawdown_pct": dd_pct,
                "sim_step_count": step,
                "last_synced_ts": latest_ts,
            },
        )
        return {
            "sub_id": sub_id,
            "new_orders": new_orders_count,
            "closed_orders": closed_orders_count,
            "subscription": updated,
        }

    @staticmethod
    def _generate_demo_copy_trades(
        sub: dict[str, Any], *, step: int, scenario: str, now_ts: int
    ) -> list[dict[str, Any]]:
        """为演示模式生成贴合所选情景的下一窗口模拟成交批次，便于直观验证 4h AI 复盘。"""
        base_id = f"demo_{sub['sub_id']}_s{step}"
        if scenario == "drift_category":
            return [
                {
                    "source_trade_id": f"{base_id}_1",
                    "condition_id": f"cid_drift_{step}_1",
                    "market_title": f"Will MemeCoin pump 40% in 24h? (Step {step})",
                    "category": "Crypto",
                    "outcome": "Yes",
                    "side": "BUY",
                    "trader_price": 0.42,
                    "sim_fill_price": 0.442,
                    "pnl_ratio": -0.26,
                    "trade_ts": now_ts - 3600,
                },
                {
                    "source_trade_id": f"{base_id}_2",
                    "condition_id": f"cid_drift_{step}_2",
                    "market_title": f"Will BTC touch intraday high before UTC midnight? (Step {step})",
                    "category": "Crypto",
                    "outcome": "Yes",
                    "side": "BUY",
                    "trader_price": 0.51,
                    "sim_fill_price": 0.531,
                    "pnl_ratio": -0.22,
                    "trade_ts": now_ts - 1800,
                },
                {
                    "source_trade_id": f"{base_id}_3",
                    "condition_id": f"cid_drift_{step}_3",
                    "market_title": f"Will Senate pass amendment this week? (Step {step})",
                    "category": "Politics",
                    "outcome": "Yes",
                    "side": "BUY",
                    "trader_price": 0.48,
                    "sim_fill_price": 0.486,
                    "pnl_ratio": 0.14,
                    "trade_ts": now_ts - 600,
                },
            ]

        if scenario == "severe_drawdown":
            return [
                {
                    "source_trade_id": f"{base_id}_dd1",
                    "condition_id": f"cid_dd_{step}_1",
                    "market_title": f"High-volatility Breaking Geopolitics Bet #{step}A",
                    "category": "Politics",
                    "outcome": "Yes",
                    "side": "BUY",
                    "trader_price": 0.55,
                    "sim_fill_price": 0.570,
                    "pnl_ratio": -0.45,
                    "trade_ts": now_ts - 3000,
                },
                {
                    "source_trade_id": f"{base_id}_dd2",
                    "condition_id": f"cid_dd_{step}_2",
                    "market_title": f"Emergency Rate Cut Surprise Market #{step}B",
                    "category": "Macro",
                    "outcome": "Yes",
                    "side": "BUY",
                    "trader_price": 0.49,
                    "sim_fill_price": 0.508,
                    "pnl_ratio": -0.50,
                    "trade_ts": now_ts - 1800,
                },
                {
                    "source_trade_id": f"{base_id}_dd3",
                    "condition_id": f"cid_dd_{step}_3",
                    "market_title": f"Late-session Volatility Reversal #{step}C",
                    "category": "Macro",
                    "outcome": "No",
                    "side": "BUY",
                    "trader_price": 0.52,
                    "sim_fill_price": 0.540,
                    "pnl_ratio": -0.48,
                    "trade_ts": now_ts - 900,
                },
                {
                    "source_trade_id": f"{base_id}_dd4",
                    "condition_id": f"cid_dd_{step}_4",
                    "market_title": f"Overnight Poll Swing Hedge #{step}D",
                    "category": "Politics",
                    "outcome": "Yes",
                    "side": "BUY",
                    "trader_price": 0.60,
                    "sim_fill_price": 0.618,
                    "pnl_ratio": -0.42,
                    "trade_ts": now_ts - 300,
                },
            ]

        # normal: 稳健延续优势
        return [
            {
                "source_trade_id": f"{base_id}_n1",
                "condition_id": f"cid_norm_{step}_1",
                "market_title": f"Will Fed hold/cut rates per FOMC dot plot? (Window #{step})",
                "category": "Macro",
                "outcome": "Yes",
                "side": "BUY",
                "trader_price": 0.46,
                "sim_fill_price": 0.465,
                "pnl_ratio": 0.18,
                "trade_ts": now_ts - 2400,
            },
            {
                "source_trade_id": f"{base_id}_n2",
                "condition_id": f"cid_norm_{step}_2",
                "market_title": f"Will House committee advance trade bill? (Window #{step})",
                "category": "Politics",
                "outcome": "Yes",
                "side": "BUY",
                "trader_price": 0.52,
                "sim_fill_price": 0.526,
                "pnl_ratio": 0.12 if step % 3 != 0 else -0.09,
                "trade_ts": now_ts - 900,
            },
        ]

    @staticmethod
    def compute_post_copy_metrics(sub: dict[str, Any], orders: list[dict[str, Any]]) -> dict[str, Any]:
        """纯 Python 计算模拟跟单后的绩效、滑点、拦截率与板块漂移指标（供 4h AI 复盘）。

        Args:
            sub: 当前模拟跟单订阅详情。
            orders: 该订阅的历史模拟订单列表。

        Returns:
            包含 `paper_roi`、`max_drawdown_pct`、`avg_slippage_cents`、`category_pnl`、`losing_categories` 的字典。
        """
        allocation = max(1.0, float(sub["allocation_usd"]))
        equity = float(sub["equity_usd"])
        paper_pnl = round(equity - allocation, 2)
        paper_roi = round(paper_pnl / allocation, 4)

        open_orders = [o for o in orders if o.get("position_status") == "OPEN" or o["status"] == "OPEN"]
        closed_orders = [
            o
            for o in orders
            if o.get("position_status") == "CLOSED"
            or o["status"] in ("CLOSED_SOLD", "CLOSED_SETTLED", "FILLED", "STOPPED_OUT")
        ]
        executed_all = open_orders + closed_orders
        skipped_slip = [o for o in orders if o["status"] == "SKIPPED_SLIPPAGE"]
        skipped_cat = [o for o in orders if o["status"] == "SKIPPED_AVOID_CATEGORY"]
        stopped_out = [o for o in orders if o["status"] == "STOPPED_OUT"]
        closed_sold = [o for o in closed_orders if o["status"] == "CLOSED_SOLD"]
        closed_settled = [o for o in closed_orders if o["status"] == "CLOSED_SETTLED"]

        open_cost_usd = round(sum(float(o["notional_usd"]) for o in open_orders), 2)
        wins = [o for o in closed_orders if float(o["pnl_usd"]) > 0]
        win_rate = round(len(wins) / len(closed_orders), 4) if closed_orders else 0.0
        avg_slip = (
            round(sum(float(o["slippage_cents"]) for o in executed_all) / len(executed_all), 4)
            if executed_all
            else 0.0
        )

        cat_pnl: dict[str, float] = defaultdict(float)
        cat_count: dict[str, int] = defaultdict(int)
        for o in closed_orders:
            cat = str(o.get("category") or "Unknown")
            cat_pnl[cat] += float(o["pnl_usd"])
            cat_count[cat] += 1

        category_summary = {
            cat: {"orders": cat_count[cat], "pnl_usd": round(pnl, 2)}
            for cat, pnl in sorted(cat_pnl.items(), key=lambda kv: kv[1])
        }
        losing_categories = [
            cat for cat, pnl in cat_pnl.items() if pnl < 0 and cat_count[cat] >= 1
        ]

        baseline = sub.get("baseline_metrics") or {}
        base_win = float(baseline.get("win_rate", 0.0)) if isinstance(baseline, dict) else 0.0

        return {
            "allocation_usd": allocation,
            "equity_usd": equity,
            "paper_pnl_usd": paper_pnl,
            "paper_roi": paper_roi,
            "max_drawdown_pct": float(sub["max_drawdown_pct"]),
            "max_drawdown_stop_pct": float(sub["max_drawdown_stop_pct"]),
            "total_orders": len(orders),
            "open_orders": len(open_orders),
            "open_cost_usd": open_cost_usd,
            "closed_orders": len(closed_orders),
            "closed_sold_orders": len(closed_sold),
            "closed_settled_orders": len(closed_settled),
            "filled_orders": len(closed_orders),
            "stopped_out_orders": len(stopped_out),
            "skipped_slippage_count": len(skipped_slip),
            "skipped_avoid_category_count": len(skipped_cat),
            "paper_win_rate": win_rate,
            "baseline_win_rate": base_win,
            "win_rate_drift": round(win_rate - base_win, 4) if (closed_orders and base_win > 0) else 0.0,
            "avg_slippage_cents": avg_slip,
            "category_summary": category_summary,
            "losing_categories": losing_categories,
        }

    def run_ai_review(
        self,
        sub_id: str,
        *,
        trigger_type: str = "scheduled_4h",
        use_deepseek: bool = True,
        sync_before_review: bool = True,
        demo_scenario: str = "normal",
    ) -> dict[str, Any]:
        """执行一次完整的 4 小时 AI 复盘：同步最新状态 -> 算绩效漂移 -> DeepSeek 决策 -> 自动/待确认生效。

        Args:
            sub_id: 目标模拟跟单 ID。
            trigger_type: 触发来源（`scheduled_4h` 定时任务 或 `manual` 手动立即复盘）。
            use_deepseek: 是否优先调用真实 DeepSeek API。
            sync_before_review: 复盘前是否先拉取/模拟一次最新成交。
            demo_scenario: 当 `source='demo'` 且 `sync_before_review=True` 时使用的模拟情景。

        Returns:
            包含本次 `review` 详情与更新后 `subscription` 的字典。
        """
        sub = self.store.get_copy_subscription(sub_id)
        if not sub:
            raise ValueError(f"模拟跟单不存在: {sub_id}")

        if sync_before_review and sub["status"] == "active":
            try:
                self.sync_subscription(sub_id, scenario=demo_scenario)
                sub = self.store.get_copy_subscription(sub_id) or sub
            except Exception:
                pass

        orders = self.store.list_copy_orders(sub_id, limit=50)
        past_reviews = self.store.list_copy_reviews(sub_id, limit=1)
        last_review = past_reviews[0] if past_reviews else None

        post_metrics = self.compute_post_copy_metrics(sub, orders)
        before_params = _extract_tunable_params(sub)

        # 代码级硬熔断判断：达到或超过最大回撤红线必须强制 STOP
        force_stop_reason: str | None = None
        if float(sub["max_drawdown_pct"]) >= float(sub["max_drawdown_stop_pct"]):
            force_stop_reason = (
                f"模拟账户最大回撤 {float(sub['max_drawdown_pct']):.1%} "
                f"已触发硬熔断上限 {float(sub['max_drawdown_stop_pct']):.1%}"
            )

        can_call_ds = use_deepseek and bool(
            self.config.deepseek_api_key and not self.config.deepseek_api_key.startswith("sk-your-")
        )
        model_used = "rule-fallback"
        token_usage: dict[str, int] = {}

        if can_call_ds:
            try:
                tpl = load_prompt_template(self.config.prompts_dir, "copy_review", "v1")
                msgs = tpl.render_messages(
                    {
                        "subscription_json": {
                            "sub_id": sub["sub_id"],
                            "display_name": sub["display_name"],
                            "address": sub["address"],
                            "status": sub["status"],
                            "current_params": before_params,
                            "review_interval_hours": sub["review_interval_hours"],
                            "auto_apply_ai": sub["auto_apply_ai"],
                        },
                        "post_copy_metrics_json": post_metrics,
                        "recent_orders_json": orders[:15],
                        "last_review_json": {
                            "action": last_review["action"],
                            "summary": last_review["summary"],
                        }
                        if last_review
                        else {},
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
                    trace_type="copy_review_4h",
                    prompt_version=tpl.version,
                    temperature=0.15,
                )
                decision = parse_copy_review_json(
                    raw_json,
                    before_params,
                    force_stop_reason=force_stop_reason,
                )
                model_used = self.config.deepseek_model
            except (DeepSeekAPIError, ValueError, json.JSONDecodeError):
                decision = _deterministic_copy_review(sub, post_metrics, force_stop_reason=force_stop_reason)
        else:
            decision = _deterministic_copy_review(sub, post_metrics, force_stop_reason=force_stop_reason)

        now = int(time.time())
        interval_sec = max(60, int(float(sub["review_interval_hours"]) * 3600))
        action = decision["action"]
        rec_params = decision["recommended_params"]
        after_params = dict(before_params)
        applied = False

        update_fields: dict[str, Any] = {
            "last_review_at": now,
            "next_review_at": now + interval_sec,
        }

        # 自动执行模式或触发硬熔断时直接应用 AI 决策
        should_apply = bool(sub["auto_apply_ai"]) or (force_stop_reason is not None)
        if should_apply:
            applied = True
            if action == "STOP":
                update_fields["status"] = "stopped"
                update_fields["stop_reason"] = decision["summary"]
            elif action == "PAUSE":
                update_fields["status"] = "paused"
                update_fields["stop_reason"] = decision["summary"]
            elif action == "ADJUST_PARAMS":
                update_fields.update(rec_params)
                after_params = dict(rec_params)

        updated_sub = self.store.update_copy_subscription(sub_id, update_fields) or sub

        review_id = self.store.insert_copy_review(
            {
                "sub_id": sub_id,
                "trigger_type": trigger_type,
                "action": action,
                "summary": decision["summary"],
                "drift_signals": decision["drift_signals"],
                "before_params": before_params,
                "recommended_params": rec_params,
                "after_params": after_params,
                "applied": applied,
                "model": model_used,
                "token_usage": token_usage,
                "metrics_snapshot": post_metrics,
            }
        )
        saved_reviews = self.store.list_copy_reviews(sub_id, limit=1)
        review_record = saved_reviews[0] if saved_reviews else {"id": review_id, **decision}

        # V3 情景记忆沉淀：每当 4h AI 复盘触发调参、暂停或停止，自动沉淀一条历史教训供未来对话检索
        if action in ("ADJUST_PARAMS", "PAUSE", "STOP"):
            self.store.add_episodic_memory(
                title=f"模拟跟单复盘({action}) · {sub['display_name']}",
                address=sub["address"],
                outcome_tag=action,
                lesson=decision["summary"],
                metrics={
                    "paper_roi": post_metrics["paper_roi"],
                    "max_drawdown_pct": post_metrics["max_drawdown_pct"],
                    "avg_slippage_cents": post_metrics["avg_slippage_cents"],
                },
            )

        return {"subscription": updated_sub, "review": review_record}

    def apply_review_decision(self, sub_id: str, review_id: int) -> dict[str, Any]:
        """当用户关闭自动生效时，支持在前端手动一键采纳某条历史 AI 复盘建议。

        Args:
            sub_id: 订阅 ID。
            review_id: 待采纳的复盘记录 ID。

        Returns:
            更新后的订阅详情字典。
        """
        sub = self.store.get_copy_subscription(sub_id)
        if not sub:
            raise ValueError(f"模拟跟单不存在: {sub_id}")
        reviews = self.store.list_copy_reviews(sub_id, limit=50)
        target = next((r for r in reviews if int(r["id"]) == int(review_id)), None)
        if not target:
            raise ValueError(f"未找到复盘记录 #{review_id}")

        action = target["action"]
        rec_params = target["recommended_params"] or {}
        update_fields: dict[str, Any] = {}
        if action == "STOP":
            update_fields["status"] = "stopped"
            update_fields["stop_reason"] = target["summary"]
        elif action == "PAUSE":
            update_fields["status"] = "paused"
            update_fields["stop_reason"] = target["summary"]
        elif action == "ADJUST_PARAMS":
            update_fields.update(rec_params)

        updated = self.store.update_copy_subscription(sub_id, update_fields) or sub
        self.store.mark_copy_review_applied(review_id, _extract_tunable_params(updated))
        return self.get_subscription_detail(sub_id) or updated

    def update_params(self, sub_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        """人工手动修改模拟跟单参数、状态或 4 小时复盘周期。

        Args:
            sub_id: 订阅 ID。
            updates: 待更新字段字典。

        Returns:
            更新后的完整订阅详情。
        """
        sub = self.store.get_copy_subscription(sub_id)
        if not sub:
            raise ValueError(f"模拟跟单不存在: {sub_id}")

        clean: dict[str, Any] = {}
        if "max_position_pct" in updates:
            clean["max_position_pct"] = max(1.0, min(25.0, float(updates["max_position_pct"])))
        if "max_delay_seconds" in updates:
            clean["max_delay_seconds"] = max(5, min(3600, int(updates["max_delay_seconds"])))
        if "max_slippage_cents" in updates:
            clean["max_slippage_cents"] = max(0.005, min(0.10, float(updates["max_slippage_cents"])))
        if "stop_loss_pct" in updates:
            clean["stop_loss_pct"] = max(0.05, min(0.80, float(updates["stop_loss_pct"])))
        if "max_drawdown_stop_pct" in updates:
            clean["max_drawdown_stop_pct"] = max(0.05, min(0.50, float(updates["max_drawdown_stop_pct"])))
        if "avoid_categories" in updates:
            raw = updates["avoid_categories"]
            if isinstance(raw, str):
                clean["avoid_categories"] = sorted({x.strip() for x in raw.split(",") if x.strip()})
            elif isinstance(raw, list):
                clean["avoid_categories"] = sorted({str(x).strip() for x in raw if str(x).strip()})
        if "auto_apply_ai" in updates:
            clean["auto_apply_ai"] = bool(updates["auto_apply_ai"])
        if "review_interval_hours" in updates:
            hours = max(0.1, min(168.0, float(updates["review_interval_hours"])))
            clean["review_interval_hours"] = hours
            base = int(sub["last_review_at"]) or int(time.time())
            clean["next_review_at"] = base + int(hours * 3600)
        if "status" in updates:
            st = str(updates["status"]).lower().strip()
            if st in ("active", "paused", "stopped"):
                clean["status"] = st
                if st == "active":
                    clean["stop_reason"] = ""
                    clean["next_review_at"] = int(time.time()) + int(
                        float(clean.get("review_interval_hours", sub["review_interval_hours"])) * 3600
                    )
                elif "stop_reason" in updates:
                    clean["stop_reason"] = str(updates["stop_reason"])

        self.store.update_copy_subscription(sub_id, clean)
        return self.get_subscription_detail(sub_id) or sub

    def get_subscription_detail(self, sub_id: str) -> dict[str, Any] | None:
        """组装单个模拟跟单账户的完整视图（账户现状 + 绩效统计 + 模拟订单 + AI 复盘时间线）。"""
        sub = self.store.get_copy_subscription(sub_id)
        if not sub:
            return None
        orders = self.store.list_copy_orders(sub_id, limit=60)
        reviews = self.store.list_copy_reviews(sub_id, limit=25)
        metrics = self.compute_post_copy_metrics(sub, orders)
        return {
            **sub,
            "post_copy_metrics": metrics,
            "orders": orders,
            "reviews": reviews,
        }

    def get_portfolio_overview(self) -> dict[str, Any]:
        """汇总全部模拟跟单账户的总资金、总净值、总盈亏与最新 AI 复盘记录。"""
        subs = self.store.list_copy_subscriptions()
        total_alloc = sum(float(s["allocation_usd"]) for s in subs)
        total_equity = sum(float(s["equity_usd"]) for s in subs)
        total_pnl = round(total_equity - total_alloc, 2)
        total_roi = round(total_pnl / total_alloc, 4) if total_alloc > 0 else 0.0
        active_count = sum(1 for s in subs if s["status"] == "active")
        paused_count = sum(1 for s in subs if s["status"] == "paused")
        stopped_count = sum(1 for s in subs if s["status"] == "stopped")

        return {
            "summary": {
                "total_subscriptions": len(subs),
                "active_count": active_count,
                "paused_count": paused_count,
                "stopped_count": stopped_count,
                "total_allocation_usd": round(total_alloc, 2),
                "total_equity_usd": round(total_equity, 2),
                "total_pnl_usd": total_pnl,
                "total_roi": total_roi,
            },
            "subscriptions": subs,
            "recent_reviews": self.store.list_copy_reviews(limit=15),
        }
