"""真实跟单（Live Copy-Trading）核心业务引擎：同比例同步、强金额额度熔断与 4h AI 复盘守护。"""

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
from polymarket_agent.live_trading.executor import PolymarketCLOBExecutor
from polymarket_agent.prompts.loader import load_prompt_template, parse_copy_review_json
from polymarket_agent.storage.sqlite_store import SQLiteStore


def compute_proportional_plan(
    paper_sub: dict[str, Any],
    max_usage_budget_usd: float,
    *,
    daily_cap_ratio: float = 0.5,
) -> dict[str, Any]:
    """按用户设定的真实最大使用金额额度，从模拟跟单参数精确计算同比例实盘策略方案。

    同比例换算规则：
    - `scale_ratio = max_usage_budget_usd / paper_allocation_usd`
    - 相对比例类参数（单市场仓位上限 %、最大延迟、最大滑点、单笔止损 %、组合最大回撤熔断 %、
      避开板块黑名单、4h 复盘周期）与模拟盘保持 **1:1 同比例继承**；
    - 绝对金额类限额严格按 `scale_ratio` 同比例缩放：
      - `max_order_usd = round(max(1.0, paper_max_order_usd * scale_ratio), 2)`（等价于 `max_usage_budget_usd * max_position_pct / 100`）
      - `daily_spend_cap_usd = round(max(5.0, min(max_usage_budget_usd, max_usage_budget_usd * daily_cap_ratio)), 2)`
      - `max_loss_stop_usd = round(max_usage_budget_usd * max_drawdown_stop_pct, 2)`

    Args:
        paper_sub: 模拟跟单订阅字典。
        max_usage_budget_usd: 用户在真实跟单中强制设定的最大使用金额额度（USD）。
        daily_cap_ratio: 单日最大可用额度占总额度的默认比例（默认 `0.5`，即 50%）。

    Returns:
        包含同比例缩放系数、模拟盘对比值与实盘生效参数的完整方案字典。

    Raises:
        ValueError: 当 `max_usage_budget_usd < 10` 时抛出。
    """
    budget = round(float(max_usage_budget_usd), 2)
    if budget < 10.0:
        raise ValueError("真实跟单最大使用金额额度不能低于 10 USD")

    paper_alloc = max(1.0, float(paper_sub.get("allocation_usd") or 1000.0))
    scale_ratio = round(budget / paper_alloc, 6)

    max_pos_pct = max(1.0, min(25.0, float(paper_sub.get("max_position_pct", 5.0))))
    paper_max_order = round(paper_alloc * (max_pos_pct / 100.0), 2)
    # 实盘单笔上限按资金比例同比例缩放，同时保证不超过总额度且不低于 $1
    live_max_order = round(min(budget, max(1.0, paper_max_order * scale_ratio)), 2)

    dd_stop_pct = max(0.05, min(0.50, float(paper_sub.get("max_drawdown_stop_pct", 0.15))))
    paper_loss_stop_usd = round(paper_alloc * dd_stop_pct, 2)
    live_loss_stop_usd = round(budget * dd_stop_pct, 2)

    clamped_daily_ratio = max(0.1, min(1.0, float(daily_cap_ratio)))
    daily_spend_cap = round(min(budget, max(live_max_order, budget * clamped_daily_ratio)), 2)

    return {
        "source_paper_sub_id": str(paper_sub.get("sub_id") or ""),
        "address": str(paper_sub.get("address") or "").lower(),
        "display_name": str(paper_sub.get("display_name") or ""),
        "paper_allocation_usd": round(paper_alloc, 2),
        "max_usage_budget_usd": budget,
        "scale_ratio": scale_ratio,
        "scale_pct": round(scale_ratio * 100.0, 2),
        "paper_max_order_usd": paper_max_order,
        "max_order_usd": live_max_order,
        "daily_spend_cap_usd": daily_spend_cap,
        "paper_max_loss_stop_usd": paper_loss_stop_usd,
        "max_loss_stop_usd": live_loss_stop_usd,
        "max_position_pct": max_pos_pct,
        "max_delay_seconds": max(5, min(3600, int(paper_sub.get("max_delay_seconds", 60)))),
        "max_slippage_cents": max(0.005, min(0.10, float(paper_sub.get("max_slippage_cents", 0.025)))),
        "stop_loss_pct": max(0.05, min(0.80, float(paper_sub.get("stop_loss_pct", 0.30)))),
        "max_drawdown_stop_pct": dd_stop_pct,
        "avoid_categories": sorted(set(str(c).strip() for c in (paper_sub.get("avoid_categories") or []) if str(c).strip())),
        "review_interval_hours": max(0.1, min(168.0, float(paper_sub.get("review_interval_hours", 4.0)))),
        "auto_apply_ai": bool(paper_sub.get("auto_apply_ai", True)),
        "baseline_metrics": dict(paper_sub.get("baseline_metrics") or {}),
    }


def _extract_live_tunable_params(sub: dict[str, Any]) -> dict[str, Any]:
    """提取真实跟单允许由 AI 或人工收紧调整的核心风控参数子集（不含总额度上限）。"""
    return {
        "max_position_pct": float(sub["max_position_pct"]),
        "max_delay_seconds": int(sub["max_delay_seconds"]),
        "max_slippage_cents": float(sub["max_slippage_cents"]),
        "stop_loss_pct": float(sub["stop_loss_pct"]),
        "max_drawdown_stop_pct": float(sub["max_drawdown_stop_pct"]),
        "avoid_categories": list(sub.get("avoid_categories") or []),
    }


def _deterministic_live_review(
    sub: dict[str, Any],
    post_metrics: dict[str, Any],
    force_stop_reason: str | None = None,
    budget_exhausted_reason: str | None = None,
) -> dict[str, Any]:
    """真实跟单无 LLM 或调用异常时的保守确定性复盘兜底器，保证每 4 小时实盘风控不间断。"""
    cur = _extract_live_tunable_params(sub)
    rec = dict(cur)
    rec["avoid_categories"] = list(cur["avoid_categories"])
    signals: list[str] = []

    dd = float(post_metrics["max_drawdown_pct"])
    dd_limit = float(sub["max_drawdown_stop_pct"])
    avg_slip = float(post_metrics["avg_slippage_cents"])
    live_roi = float(post_metrics["live_roi"])
    util_pct = float(post_metrics["budget_utilization_pct"])
    rem_usd = float(post_metrics["remaining_budget_usd"])
    losing_cats: list[str] = list(post_metrics.get("losing_categories") or [])
    skipped_slip = int(post_metrics.get("skipped_slippage_count", 0))
    filled_count = int(post_metrics.get("filled_orders", 0))

    if force_stop_reason or dd >= dd_limit:
        reason = force_stop_reason or f"实盘最大回撤 {dd:.1%} 已触及熔断上限 {dd_limit:.1%}"
        signals.append(reason)
        return {
            "action": "STOP",
            "summary": f"【实盘硬熔断停止】{reason}，已使用额度 {util_pct:.0%}（剩余 ${rem_usd:,.2f}），系统判定立即停止真实跟单以保护本金。",
            "drift_signals": signals,
            "recommended_params": rec,
            "confidence": "HIGH",
        }

    if budget_exhausted_reason or rem_usd < 1.0:
        reason = budget_exhausted_reason or f"最大使用金额额度 ${sub['max_usage_budget_usd']:,.2f} 已耗尽（剩余 ${rem_usd:,.2f}）"
        signals.append(reason)
        return {
            "action": "PAUSE",
            "summary": f"【额度耗尽自动暂停】{reason}，当前实盘收益率 {live_roi:.1%}。AI 严禁自行提高额度，已暂停真实跟单等待人工核验是否追加额度。",
            "drift_signals": signals,
            "recommended_params": rec,
            "confidence": "HIGH",
        }

    adjusted = False
    if losing_cats:
        new_avoids = [c for c in losing_cats if c not in rec["avoid_categories"]]
        if new_avoids:
            rec["avoid_categories"] = sorted(set(rec["avoid_categories"]) | set(new_avoids))
            signals.append(f"实盘检测到亏损板块 {', '.join(new_avoids)}，建议立即加入避开黑名单")
            adjusted = True

    if avg_slip > float(cur["max_slippage_cents"]) * 0.80 or skipped_slip >= 2:
        new_pos = max(1.0, round(float(rec["max_position_pct"]) * 0.75, 2))
        new_slip = max(0.01, round(float(rec["max_slippage_cents"]) * 0.85, 4))
        rec["max_position_pct"] = new_pos
        rec["max_slippage_cents"] = new_slip
        signals.append(f"实盘滑点偏高（均值 {avg_slip:.3f}，拦截 {skipped_slip} 笔），收紧单市场仓位至 {new_pos}%、滑点至 {new_slip}")
        adjusted = True

    if dd >= dd_limit * 0.60:
        new_pos = max(1.0, round(float(rec["max_position_pct"]) * 0.70, 2))
        new_sl = max(0.10, round(float(rec["stop_loss_pct"]) * 0.85, 3))
        rec["max_position_pct"] = new_pos
        rec["stop_loss_pct"] = new_sl
        signals.append(f"实盘回撤 {dd:.1%} 已超过熔断线 60%，主动收缩单市场仓位至 {new_pos}% 并收紧止损至 {new_sl:.0%}")
        adjusted = True

    if live_roi <= -0.06 and filled_count >= 2:
        signals.append(f"实盘连续 {filled_count} 笔成交后净收益率为 {live_roi:.1%}，建议暂停实盘跟单")
        return {
            "action": "PAUSE",
            "summary": f"实盘跟单收益滑落至 {live_roi:.1%}（回撤 {dd:.1%}，已用额度 {util_pct:.0%}），建议暂停真实跟单等待人工复核。",
            "drift_signals": signals,
            "recommended_params": rec,
            "confidence": "HIGH",
        }

    if adjusted:
        return {
            "action": "ADJUST_PARAMS",
            "summary": f"实盘跟单整体可控（ROI {live_roi:.1%}，已用额度 {util_pct:.0%}，剩余 ${rem_usd:,.2f}），已针对滑点/亏损板块自动收紧仓位与风控参数。",
            "drift_signals": signals,
            "recommended_params": rec,
            "confidence": "MEDIUM",
        }

    signals.append(f"实盘运行平稳：成交 {filled_count} 笔，ROI {live_roi:.1%}，回撤 {dd:.1%}，额度已用 {util_pct:.0%}")
    return {
        "action": "KEEP",
        "summary": f"近 4 小时真实跟单表现平稳（ROI {live_roi:.1%}，回撤 {dd:.1%}，已用额度 {util_pct:.0%} / 剩余 ${rem_usd:,.2f}），维持当前参数继续跟单。",
        "drift_signals": signals,
        "recommended_params": rec,
        "confidence": "HIGH" if filled_count >= 2 else "MEDIUM",
    }


class LiveCopyTradingEngine:
    """真实跟单核心引擎：支持从模拟盘一键同比例同步、强资金额度硬熔断、CLOB 下单与每 4 小时 AI 复盘。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: SQLiteStore,
        executor: PolymarketCLOBExecutor | None = None,
        account_cache_ttl_seconds: float = 300.0,
    ) -> None:
        """初始化真实跟单业务引擎及 5 分钟周期账号资产缓存。

        Args:
            config: 全局应用配置。
            store: SQLite 持久化仓库。
            executor: 可选自定义 CLOB 执行器适配器（便于单元测试注入）。
            account_cache_ttl_seconds: 真实账号余额与持仓价值的后台缓存刷新周期（默认 300 秒 = 5 分钟）。
        """
        self.config = config
        self.store = store
        self.executor = executor or PolymarketCLOBExecutor(config)
        self.account_cache_ttl_seconds = max(10.0, float(account_cache_ttl_seconds))
        self._account_cache_lock = threading.Lock()
        self._account_stop_event = threading.Event()
        self._account_thread: threading.Thread | None = None
        exec_status = self.executor.get_status()
        self._account_cache: dict[str, Any] = {
            "available": False,
            "wallet_address_masked": exec_status["funder_address_masked"],
            "signature_type": exec_status["signature_type"],
            "cash_usd": None,
            "position_value_usd": None,
            "total_equity_usd": None,
            "updated_at": 0,
            "next_refresh_at": 0,
            "cache_ttl_seconds": int(self.account_cache_ttl_seconds),
            "refreshing": False,
            "error": "" if exec_status["ready_for_live_clob"] else "；".join(exec_status["missing_requirements"]),
        }

    def start_account_cache_refresher(self) -> None:
        """启动每 5 分钟刷新一次当前真实账号余额与持仓价值的后台守护线程（幂等）。"""
        if self._account_thread and self._account_thread.is_alive():
            return
        self._account_stop_event.clear()

        def _loop() -> None:
            """后台周期刷新线程：启动即异步拉取一次，随后每 5 分钟更新缓存。"""
            while not self._account_stop_event.is_set():
                try:
                    self.refresh_account_snapshot_now()
                except Exception:
                    pass
                self._account_stop_event.wait(timeout=self.account_cache_ttl_seconds)

        self._account_thread = threading.Thread(
            target=_loop,
            name="pm-live-account-cache-5m",
            daemon=True,
        )
        self._account_thread.start()

    def stop_account_cache_refresher(self) -> None:
        """优雅停止 5 分钟账号资产缓存后台刷新线程。"""
        self._account_stop_event.set()
        if self._account_thread and self._account_thread.is_alive():
            self._account_thread.join(timeout=2.0)

    def refresh_account_snapshot_now(self) -> dict[str, Any]:
        """立即执行一次真实账号余额与持仓查询并更新内存缓存（失败时保留上一次成功数值）。"""
        with self._account_cache_lock:
            self._account_cache["refreshing"] = True

        fresh = self.executor.fetch_account_snapshot()
        now = int(time.time())
        next_at = now + int(self.account_cache_ttl_seconds)

        with self._account_cache_lock:
            prev = dict(self._account_cache)
            if fresh.get("available"):
                self._account_cache = {
                    **fresh,
                    "cache_ttl_seconds": int(self.account_cache_ttl_seconds),
                    "next_refresh_at": next_at,
                    "refreshing": False,
                }
            else:
                # 某次网络抖动时保留上次有效缓存数字，仅更新 error 与下次重试时间
                self._account_cache = {
                    **prev,
                    "wallet_address_masked": fresh.get("wallet_address_masked") or prev.get("wallet_address_masked", "未配置"),
                    "signature_type": fresh.get("signature_type") or prev.get("signature_type", "eoa"),
                    "cache_ttl_seconds": int(self.account_cache_ttl_seconds),
                    "next_refresh_at": next_at,
                    "refreshing": False,
                    "error": str(fresh.get("error") or ""),
                }
            return dict(self._account_cache)

    def get_cached_account_snapshot(self) -> dict[str, Any]:
        """毫秒级读取当前缓存的实盘账号余额与持仓价值（不阻塞触发实时网络请求）。"""
        with self._account_cache_lock:
            return dict(self._account_cache)

    def get_executor_status(self) -> dict[str, Any]:
        """返回实盘 CLOB 下单执行器就绪状态。"""
        return self.executor.get_status()

    def preview_promote_from_paper(
        self,
        paper_sub_id: str,
        max_usage_budget_usd: float,
        *,
        daily_cap_ratio: float = 0.5,
    ) -> dict[str, Any]:
        """预览从指定模拟跟单同比例同步到真实跟单后的完整换算方案（不写库）。

        Args:
            paper_sub_id: 源模拟跟单订阅 ID。
            max_usage_budget_usd: 用户在真实跟单中设定的最大使用金额额度（USD）。
            daily_cap_ratio: 单日最大额度比例（默认 0.5）。

        Returns:
            包含缩放比例、单笔上限、日上限、熔断额与同比例继承参数的预览字典。
        """
        paper_sub = self.store.get_copy_subscription(paper_sub_id)
        if not paper_sub:
            raise ValueError(f"源模拟跟单不存在: {paper_sub_id}")
        plan = compute_proportional_plan(
            paper_sub, max_usage_budget_usd, daily_cap_ratio=daily_cap_ratio
        )
        plan["executor_status"] = self.executor.get_status()
        return plan

    def promote_from_paper(self, paper_sub_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """一键将模拟跟单中的某个交易员同步到真实跟单，强制限制最大使用金额额度并同比例调整策略。

        Args:
            paper_sub_id: 源模拟跟单订阅 ID。
            payload: 同步参数字典，**必须**提供 `max_usage_budget_usd`（>= 10 USD），
                可选 `execution_mode`（`"dry_run"` 或 `"live_clob"`）、`daily_cap_ratio`、`auto_apply_ai`、`initial_sync`。

        Returns:
            新建的真实跟单详情字典（含同比例缩放摘要）。

        Raises:
            ValueError: 源模拟跟单不存在、未提供合法最大使用金额额度或模式非法时抛出。
        """
        paper_sub = self.store.get_copy_subscription(paper_sub_id)
        if not paper_sub:
            raise ValueError(f"源模拟跟单不存在: {paper_sub_id}")

        if payload.get("max_usage_budget_usd") is None:
            raise ValueError("同步到真实跟单时必须明确限制最大使用金额额度（max_usage_budget_usd）")

        budget = float(payload["max_usage_budget_usd"])
        daily_cap_ratio = float(payload.get("daily_cap_ratio", 0.5))
        plan = compute_proportional_plan(paper_sub, budget, daily_cap_ratio=daily_cap_ratio)

        # 允许用户在同比例基线上手动指定自定义日限额（但绝不能大于总额度）
        daily_cap = plan["daily_spend_cap_usd"]
        if payload.get("daily_spend_cap_usd") is not None:
            req_daily = float(payload["daily_spend_cap_usd"])
            if req_daily < 1.0:
                raise ValueError("单日使用额度上限不能低于 1 USD")
            daily_cap = round(min(plan["max_usage_budget_usd"], req_daily), 2)

        execution_mode = str(payload.get("execution_mode") or "dry_run").strip().lower()
        if execution_mode not in ("dry_run", "live_clob"):
            raise ValueError("execution_mode 只能是 dry_run 或 live_clob")

        demo_addrs = {c.address.lower() for c in get_demo_cases().values()}
        is_demo_trader = str(paper_sub.get("source") or "").lower() == "demo" or plan["address"].lower() in demo_addrs
        if is_demo_trader and execution_mode == "live_clob":
            raise ValueError(
                "内置虚拟演示样例（demo）在 Polymarket 链上不存在真实成交，禁止开启 live_clob 真实下单！"
                "如需演练额度与 4h 复盘请选 dry_run；如需真实下单，请选择带 [live] 标签的真实 Polymarket 交易员。"
            )

        if execution_mode == "live_clob" and not self.executor.get_status()["ready_for_live_clob"]:
            if not bool(payload.get("allow_unarmed_live_mode", False)):
                missing = "；".join(self.executor.get_status()["missing_requirements"])
                raise ValueError(f"无法直接开启 live_clob 真实链上下单：{missing}。请先选择 dry_run 实盘预演，或完成 .env 私钥与 SDK 配置。")

        live_sub_id = f"live_{uuid.uuid4().hex[:10]}"
        now = int(time.time())
        interval_hours = float(payload.get("review_interval_hours") or plan["review_interval_hours"])
        interval_hours = max(0.1, min(168.0, interval_hours))

        created = self.store.create_live_subscription(
            {
                "live_sub_id": live_sub_id,
                "address": plan["address"],
                "display_name": str(payload.get("display_name") or plan["display_name"]).strip(),
                "source_paper_sub_id": plan["source_paper_sub_id"],
                "paper_allocation_usd": plan["paper_allocation_usd"],
                "scale_ratio": plan["scale_ratio"],
                "execution_mode": execution_mode,
                "status": "active",
                "max_usage_budget_usd": plan["max_usage_budget_usd"],
                "daily_spend_cap_usd": daily_cap,
                "max_order_usd": plan["max_order_usd"],
                "max_position_pct": plan["max_position_pct"],
                "max_delay_seconds": plan["max_delay_seconds"],
                "max_slippage_cents": plan["max_slippage_cents"],
                "stop_loss_pct": plan["stop_loss_pct"],
                "max_drawdown_stop_pct": plan["max_drawdown_stop_pct"],
                "avoid_categories": plan["avoid_categories"],
                "auto_apply_ai": bool(payload.get("auto_apply_ai", plan["auto_apply_ai"])),
                "review_interval_hours": interval_hours,
                "baseline_metrics": plan["baseline_metrics"],
                "last_synced_ts": now - 3600 * 6,  # 实盘默认仅镜像最近 6 小时内新单，避免追高陈旧历史单
                "next_review_at": now + int(interval_hours * 3600),
            }
        )

        # 实盘同步默认后台异步执行，确保前端一键同步毫秒级响应；单测可传 sync_blocking=True
        if payload.get("initial_sync", True):
            if bool(payload.get("sync_blocking", False)):
                try:
                    self.sync_subscription(live_sub_id)
                except Exception:
                    pass
            else:
                def _bg_live_sync() -> None:
                    """在后台线程执行首次真实跟单镜像检查，避免阻塞 HTTP 响应。"""
                    try:
                        self.sync_subscription(live_sub_id)
                    except Exception:
                        pass

                threading.Thread(
                    target=_bg_live_sync,
                    name=f"live-init-sync-{live_sub_id}",
                    daemon=True,
                ).start()

        detail = self.get_subscription_detail(live_sub_id) or created
        detail["proportional_plan"] = plan
        return detail

    def enroll_live_trader(self, payload: dict[str, Any]) -> dict[str, Any]:
        """直接新增一名交易员到真实跟单（同样强制校验最大使用金额额度）。"""
        address = str(payload.get("address") or "").strip().lower()
        if not address.startswith("0x") or len(address) < 10:
            raise ValueError("请输入合法的 0x 开头钱包地址")
        if payload.get("max_usage_budget_usd") is None:
            raise ValueError("真实跟单必须设置最大使用金额额度（max_usage_budget_usd）")

        budget = round(float(payload["max_usage_budget_usd"]), 2)
        if budget < 10.0:
            raise ValueError("真实跟单最大使用金额额度不能低于 10 USD")

        max_pos_pct = max(1.0, min(25.0, float(payload.get("max_position_pct", 5.0))))
        max_order_usd = round(min(budget, max(1.0, budget * (max_pos_pct / 100.0))), 2)
        daily_cap = round(
            min(budget, max(max_order_usd, float(payload.get("daily_spend_cap_usd", budget * 0.5)))), 2
        )
        execution_mode = str(payload.get("execution_mode") or "dry_run").strip().lower()
        if execution_mode not in ("dry_run", "live_clob"):
            raise ValueError("execution_mode 只能是 dry_run 或 live_clob")

        demo_addrs = {c.address.lower() for c in get_demo_cases().values()}
        is_demo_trader = str(paper_sub.get("source") or "").lower() == "demo" or plan["address"].lower() in demo_addrs
        if is_demo_trader and execution_mode == "live_clob":
            raise ValueError(
                "内置虚拟演示样例（demo）在 Polymarket 链上不存在真实成交，禁止开启 live_clob 真实下单！"
                "如需演练额度与 4h 复盘请选 dry_run；如需真实下单，请选择带 [live] 标签的真实 Polymarket 交易员。"
            )

        if execution_mode == "live_clob" and not self.executor.get_status()["ready_for_live_clob"]:
            if not bool(payload.get("allow_unarmed_live_mode", False)):
                missing = "；".join(self.executor.get_status()["missing_requirements"])
                raise ValueError(f"无法直接开启 live_clob 真实链上下单：{missing}")

        avoid_raw = payload.get("avoid_categories") or []
        avoid_cats = (
            [x.strip() for x in avoid_raw.split(",") if x.strip()]
            if isinstance(avoid_raw, str)
            else [str(x).strip() for x in avoid_raw if str(x).strip()]
        )

        live_sub_id = f"live_{uuid.uuid4().hex[:10]}"
        now = int(time.time())
        interval_hours = max(0.1, min(168.0, float(payload.get("review_interval_hours", 4.0))))

        created = self.store.create_live_subscription(
            {
                "live_sub_id": live_sub_id,
                "address": address,
                "display_name": str(payload.get("display_name") or f"{address[:10]}...{address[-4:]}").strip(),
                "source_paper_sub_id": "",
                "paper_allocation_usd": 0.0,
                "scale_ratio": 1.0,
                "execution_mode": execution_mode,
                "status": "active",
                "max_usage_budget_usd": budget,
                "daily_spend_cap_usd": daily_cap,
                "max_order_usd": max_order_usd,
                "max_position_pct": max_pos_pct,
                "max_delay_seconds": max(5, min(3600, int(payload.get("max_delay_seconds", 60)))),
                "max_slippage_cents": max(0.005, min(0.10, float(payload.get("max_slippage_cents", 0.025)))),
                "stop_loss_pct": max(0.05, min(0.80, float(payload.get("stop_loss_pct", 0.30)))),
                "max_drawdown_stop_pct": max(0.05, min(0.50, float(payload.get("max_drawdown_stop_pct", 0.15)))),
                "avoid_categories": sorted(set(avoid_cats)),
                "auto_apply_ai": bool(payload.get("auto_apply_ai", True)),
                "review_interval_hours": interval_hours,
                "baseline_metrics": payload.get("baseline_metrics") or {},
                "last_synced_ts": now - 3600 * 6,
                "next_review_at": now + int(interval_hours * 3600),
            }
        )
        return self.get_subscription_detail(live_sub_id) or created

    def _execute_single_live_signal(
        self,
        sub: dict[str, Any],
        *,
        remaining_budget: float,
        remaining_daily: float,
        source_trade_id: str,
        condition_id: str,
        asset_id: str,
        market_title: str,
        category: str,
        outcome: str,
        side: str,
        trader_price: float,
        limit_price: float,
        pnl_ratio: float,
        trade_ts: int,
    ) -> tuple[dict[str, Any], float, float]:
        """对单笔源交易执行全套实盘硬风控（黑名单/滑点/总额度/日限额）并路由至 CLOB 执行器。

        Returns:
            `(order_dict, spent_delta_usd, realized_pnl_delta_usd)` 三元组。
        """
        avoid_set = {c.lower() for c in (sub.get("avoid_categories") or [])}
        slippage_cents = round(abs(limit_price - trader_price), 4)
        max_slip = float(sub["max_slippage_cents"])
        stop_loss_pct = float(sub["stop_loss_pct"])

        # 同比例计算本笔目标金额：受限于 max_order_usd、剩余总额度与剩余日额度三者的最小值
        target_notional = round(
            min(float(sub["max_order_usd"]), float(sub["max_usage_budget_usd"]) * (float(sub["max_position_pct"]) / 100.0)),
            2,
        )
        allowed_notional = round(min(target_notional, remaining_budget, remaining_daily), 2)

        status = ""
        skip_reason = ""
        exchange_order_id = ""
        notional = 0.0
        shares = 0.0
        pnl_usd = 0.0

        if category.lower() in avoid_set:
            status = "SKIPPED_AVOID_CATEGORY"
            skip_reason = f"板块 {category} 位于实盘避开黑名单"
        elif slippage_cents > max_slip:
            status = "SKIPPED_SLIPPAGE"
            skip_reason = f"实盘滑点 {slippage_cents:.3f} 超过上限 {max_slip:.3f}"
        elif remaining_budget < 1.0:
            status = "BLOCKED_BUDGET_CAP"
            skip_reason = f"已达最大使用金额额度上限 ${sub['max_usage_budget_usd']:,.2f}（剩余 ${remaining_budget:,.2f}），硬拦截拒绝超额下单"
        elif remaining_daily < 1.0:
            status = "BLOCKED_DAILY_CAP"
            skip_reason = f"已达单日使用额度上限 ${sub['daily_spend_cap_usd']:,.2f}（今日剩余 ${remaining_daily:,.2f}）"
        elif allowed_notional < 1.0:
            status = "BLOCKED_BUDGET_CAP"
            skip_reason = "可用下单金额不足 $1.00"
        else:
            notional = allowed_notional
            shares = round(notional / max(0.02, limit_price), 2)
            exec_res = self.executor.place_order(
                execution_mode=str(sub["execution_mode"]),
                asset_id=asset_id,
                side=side,
                limit_price=limit_price,
                shares=shares,
                notional_usd=notional,
            )
            status = str(exec_res["status"])
            exchange_order_id = str(exec_res.get("exchange_order_id") or "")
            if not exec_res["executed"]:
                skip_reason = str(exec_res.get("message") or "下单未执行")
                notional = 0.0
                shares = 0.0
            else:
                effective_ratio = pnl_ratio
                if effective_ratio < -stop_loss_pct:
                    effective_ratio = -stop_loss_pct
                    status = "STOPPED_OUT"
                    skip_reason = f"触发单笔止损线 -{stop_loss_pct:.0%}"
                pnl_usd = round(notional * effective_ratio, 2)

        order = {
            "live_sub_id": sub["live_sub_id"],
            "source_trade_id": source_trade_id,
            "condition_id": condition_id,
            "asset_id": asset_id,
            "market_title": market_title,
            "category": category,
            "outcome": outcome,
            "side": side,
            "trader_price": round(trader_price, 4),
            "limit_price": round(limit_price, 4),
            "slippage_cents": slippage_cents,
            "shares": shares,
            "notional_usd": notional,
            "execution_mode": str(sub["execution_mode"]),
            "exchange_order_id": exchange_order_id,
            "status": status,
            "skip_reason": skip_reason,
            "pnl_usd": pnl_usd,
            "trade_ts": trade_ts,
        }
        return order, notional, pnl_usd

    def sync_subscription(
        self,
        live_sub_id: str,
        *,
        injected_signals: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """同步目标交易员最新成交并在严格额度与风控护栏下执行/预演真实跟单。

        Args:
            live_sub_id: 真实跟单订阅 ID。
            injected_signals: 可选注入信号列表（供测试或离线仿真确定性验证额度与风控拦截）。

        Returns:
            包含 `new_orders`、`spent_delta_usd`、`subscription` 的同步结果字典。
        """
        sub = self.store.get_live_subscription(live_sub_id)
        if not sub:
            raise ValueError(f"真实跟单不存在: {live_sub_id}")
        if sub["status"] != "active":
            return {"live_sub_id": live_sub_id, "new_orders": 0, "spent_delta_usd": 0.0, "subscription": sub}

        now = int(time.time())
        step = int(sub["sync_step_count"]) + 1
        latest_ts = int(sub["last_synced_ts"])
        remaining_budget = round(max(0.0, float(sub["max_usage_budget_usd"]) - float(sub["spent_usd"])), 2)
        daily_spent = self.store.sum_live_orders_spent_since(live_sub_id, now - 86400)
        remaining_daily = round(max(0.0, float(sub["daily_spend_cap_usd"]) - daily_spent), 2)

        signals: list[dict[str, Any]] = []
        demo_addrs = {c.address.lower() for c in get_demo_cases().values()}
        is_demo_addr = str(sub["address"]).lower() in demo_addrs
        if injected_signals is not None:
            signals = list(injected_signals)
        elif is_demo_addr:
            if str(sub["execution_mode"]).lower() == "live_clob":
                # 虚拟样例地址在链上无真实盘口，live_clob 严禁虚构订单，直接返回 0 笔
                signals = []
            else:
                # 仅 dry_run 演练模式下，为内置虚拟样例生成一条逼真预演信号便于体验额度拦截与 4h 复盘
                signals = [
                    {
                        "source_trade_id": f"dry_demo_{sub['live_sub_id']}_step{step}",
                        "condition_id": f"cond_demo_live_{step}",
                        "asset_id": "",
                        "market_title": f"[虚拟预演] 宏观/政治波段信号 #{step}",
                        "category": "Macro" if step % 2 == 1 else "Politics",
                        "outcome": "Yes",
                        "side": "BUY",
                        "trader_price": 0.56,
                        "limit_price": 0.57,
                        "pnl_ratio": 0.08 if step % 3 != 0 else -0.05,
                        "trade_ts": now,
                    }
                ]
        else:
            pm = PolymarketClient(timeout=min(float(self.config.http_timeout), 12.0), store=self.store)
            try:
                trades = pm.fetch_trades(sub["address"], max_trades=60)
                fresh_trades = [t for t in trades if t.timestamp > latest_ts and t.side == "BUY"][-8:]
                positions = []
                if fresh_trades:
                    pm.enrich_markets(fresh_trades)
                    positions = pm.fetch_positions(sub["address"], limit=100)
            except PolymarketAPIError as exc:
                raise RuntimeError(f"同步真实跟单目标 {sub['address']} 成交失败：{exc}") from exc

            pos_price_map = {
                (p.condition_id, p.outcome): p.current_price
                for p in positions
                if p.current_price > 0
            }
            for t in fresh_trades:
                delay_factor = min(0.04, 0.004 + (int(sub["max_delay_seconds"]) / 600.0) * 0.015)
                limit_price = min(0.98, round(t.price + delay_factor, 4))
                cur_p = pos_price_map.get((t.condition_id, t.outcome), limit_price)
                pnl_ratio = (cur_p - limit_price) / max(0.05, limit_price)
                signals.append(
                    {
                        "source_trade_id": t.trade_id,
                        "condition_id": t.condition_id,
                        "asset_id": t.asset_id,
                        "market_title": t.market_title,
                        "category": t.category,
                        "outcome": t.outcome,
                        "side": t.side,
                        "trader_price": t.price,
                        "limit_price": limit_price,
                        "pnl_ratio": pnl_ratio,
                        "trade_ts": t.timestamp,
                    }
                )

        new_orders_count = 0
        spent_delta_total = 0.0
        pnl_delta_total = 0.0

        for sig in signals:
            order, spent_delta, pnl_delta = self._execute_single_live_signal(
                sub,
                remaining_budget=remaining_budget,
                remaining_daily=remaining_daily,
                source_trade_id=str(sig["source_trade_id"]),
                condition_id=str(sig["condition_id"]),
                asset_id=str(sig.get("asset_id") or ""),
                market_title=str(sig["market_title"]),
                category=str(sig.get("category") or "Unknown"),
                outcome=str(sig.get("outcome") or "Yes"),
                side=str(sig.get("side") or "BUY"),
                trader_price=float(sig["trader_price"]),
                limit_price=float(sig["limit_price"]),
                pnl_ratio=float(sig.get("pnl_ratio", 0.0)),
                trade_ts=int(sig.get("trade_ts") or now),
            )
            if self.store.insert_live_order(order):
                new_orders_count += 1
                if spent_delta > 0:
                    spent_delta_total = round(spent_delta_total + spent_delta, 2)
                    remaining_budget = round(max(0.0, remaining_budget - spent_delta), 2)
                    remaining_daily = round(max(0.0, remaining_daily - spent_delta), 2)
                pnl_delta_total = round(pnl_delta_total + pnl_delta, 2)
            latest_ts = max(latest_ts, int(sig.get("trade_ts") or now))

        new_spent = round(float(sub["spent_usd"]) + spent_delta_total, 2)
        new_realized = round(float(sub["realized_pnl_usd"]) + pnl_delta_total, 2)
        new_equity = round(max(0.0, float(sub["max_usage_budget_usd"]) + new_realized), 2)
        new_peak = max(float(sub["peak_equity_usd"]), new_equity)
        new_dd = round(max(float(sub["max_drawdown_pct"]), (new_peak - new_equity) / new_peak if new_peak > 0 else 0.0), 4)

        update_fields: dict[str, Any] = {
            "spent_usd": new_spent,
            "realized_pnl_usd": new_realized,
            "equity_usd": new_equity,
            "peak_equity_usd": new_peak,
            "max_drawdown_pct": new_dd,
            "sync_step_count": step,
            "last_synced_ts": latest_ts,
        }
        # 实盘硬风控：同步后即刻检查是否击穿最大回撤红线
        if new_dd >= float(sub["max_drawdown_stop_pct"]):
            update_fields["status"] = "stopped"
            update_fields["stop_reason"] = f"实盘最大回撤 {new_dd:.1%} 触发熔断红线 {float(sub['max_drawdown_stop_pct']):.1%}，已硬止停"

        updated = self.store.update_live_subscription(live_sub_id, update_fields)
        return {
            "live_sub_id": live_sub_id,
            "new_orders": new_orders_count,
            "spent_delta_usd": spent_delta_total,
            "subscription": updated,
        }

    def compute_post_live_metrics(
        self, sub: dict[str, Any], orders: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """用确定性 Python 计算真实跟单后的额度使用、实盘 ROI、回撤、滑点与板块盈亏分布。"""
        filled = [o for o in orders if o["status"] in ("LIVE_FILLED", "DRY_RUN_FILLED", "STOPPED_OUT")]
        skipped_avoid = [o for o in orders if o["status"] == "SKIPPED_AVOID_CATEGORY"]
        skipped_slip = [o for o in orders if o["status"] == "SKIPPED_SLIPPAGE"]
        blocked_budget = [o for o in orders if o["status"] in ("BLOCKED_BUDGET_CAP", "BLOCKED_DAILY_CAP")]
        stopped_out = [o for o in orders if o["status"] == "STOPPED_OUT"]

        wins = sum(1 for o in filled if float(o["pnl_usd"]) > 0)
        win_rate = round(wins / len(filled), 4) if filled else 0.0
        avg_slip = (
            round(sum(float(o["slippage_cents"]) for o in filled) / len(filled), 4)
            if filled
            else 0.0
        )

        cat_pnl: dict[str, float] = defaultdict(float)
        cat_cnt: dict[str, int] = defaultdict(int)
        for o in filled:
            cat_pnl[o["category"]] += float(o["pnl_usd"])
            cat_cnt[o["category"]] += 1

        category_stats = {
            cat: {"orders": cat_cnt[cat], "pnl_usd": round(pnl, 2)}
            for cat, pnl in sorted(cat_pnl.items(), key=lambda kv: kv[1])
        }
        losing_cats = [cat for cat, pnl in cat_pnl.items() if pnl < -3.0]

        budget = float(sub["max_usage_budget_usd"])
        spent = float(sub["spent_usd"])
        rem_budget = round(max(0.0, budget - spent), 2)
        util_pct = round(min(1.0, spent / budget), 4) if budget > 0 else 0.0
        realized = float(sub["realized_pnl_usd"])
        live_roi = round(realized / budget, 4) if budget > 0 else 0.0
        daily_spent = self.store.sum_live_orders_spent_since(sub["live_sub_id"], int(time.time()) - 86400)

        return {
            "execution_mode": sub["execution_mode"],
            "max_usage_budget_usd": budget,
            "spent_usd": spent,
            "remaining_budget_usd": rem_budget,
            "budget_utilization_pct": util_pct,
            "daily_spent_usd": daily_spent,
            "daily_spend_cap_usd": float(sub["daily_spend_cap_usd"]),
            "total_orders": len(orders),
            "filled_orders": len(filled),
            "stopped_out_orders": len(stopped_out),
            "skipped_avoid_count": len(skipped_avoid),
            "skipped_slippage_count": len(skipped_slip),
            "blocked_budget_count": len(blocked_budget),
            "win_rate": win_rate,
            "avg_slippage_cents": avg_slip,
            "realized_pnl_usd": round(realized, 2),
            "equity_usd": float(sub["equity_usd"]),
            "live_roi": live_roi,
            "max_drawdown_pct": float(sub["max_drawdown_pct"]),
            "category_stats": category_stats,
            "losing_categories": losing_cats,
        }

    def run_ai_review(
        self,
        live_sub_id: str,
        *,
        trigger_type: str = "manual",
        use_deepseek: bool = True,
        sync_before_review: bool = False,
    ) -> dict[str, Any]:
        """对指定真实跟单执行一次 4 小时周期或手动 AI 风控复盘，严禁 AI 调高总额度上限。

        Args:
            live_sub_id: 真实跟单订阅 ID。
            trigger_type: `"scheduled_4h"` 或 `"manual"`。
            use_deepseek: 是否优先调用 DeepSeek API。
            sync_before_review: 复盘前是否先同步一次最新链上成交。

        Returns:
            包含复盘决策、实盘指标快照与更新后订阅状态的字典。
        """
        sub = self.store.get_live_subscription(live_sub_id)
        if not sub:
            raise ValueError(f"真实跟单不存在: {live_sub_id}")

        if sync_before_review and sub["status"] == "active":
            try:
                self.sync_subscription(live_sub_id)
                sub = self.store.get_live_subscription(live_sub_id) or sub
            except Exception:
                pass

        orders = self.store.list_live_orders(live_sub_id, limit=100)
        prev_reviews = self.store.list_live_reviews(live_sub_id, limit=5)
        post_metrics = self.compute_post_live_metrics(sub, orders)
        cur_params = _extract_live_tunable_params(sub)

        dd_breached = float(post_metrics["max_drawdown_pct"]) >= float(sub["max_drawdown_stop_pct"])
        budget_exhausted = float(post_metrics["remaining_budget_usd"]) < 1.0
        force_stop_reason = (
            f"实盘最大回撤 {post_metrics['max_drawdown_pct']:.1%} 已触及熔断上限 {float(sub['max_drawdown_stop_pct']):.1%}"
            if dd_breached
            else None
        )
        budget_reason = (
            f"实盘最大使用金额额度 ${sub['max_usage_budget_usd']:,.2f} 已耗尽（剩余 ${post_metrics['remaining_budget_usd']:,.2f}）"
            if budget_exhausted
            else None
        )

        can_call_llm = (
            use_deepseek
            and bool(self.config.deepseek_api_key)
            and not self.config.deepseek_api_key.startswith("sk-your-")
        )
        model_used = "deterministic-live-guardrail"
        token_usage: dict[str, int] = {}

        if can_call_llm:
            try:
                tpl = load_prompt_template(self.config.prompts_dir, "live_copy_review", "v1")
                compact_orders = [
                    {
                        "market_title": o["market_title"][:60],
                        "category": o["category"],
                        "trader_price": o["trader_price"],
                        "limit_price": o["limit_price"],
                        "slippage_cents": o["slippage_cents"],
                        "notional_usd": o["notional_usd"],
                        "status": o["status"],
                        "skip_reason": o["skip_reason"],
                        "pnl_usd": o["pnl_usd"],
                    }
                    for o in orders[:15]
                ]
                compact_prev = [
                    {"action": r["action"], "summary": r["summary"], "applied": r["applied"]}
                    for r in prev_reviews
                ]
                msgs = tpl.render_messages(
                    {
                        "subscription_json": {
                            "display_name": sub["display_name"],
                            "address": sub["address"],
                            "execution_mode": sub["execution_mode"],
                            "scale_ratio": sub["scale_ratio"],
                            "max_usage_budget_usd": sub["max_usage_budget_usd"],
                            "spent_usd": sub["spent_usd"],
                            "remaining_budget_usd": sub["remaining_budget_usd"],
                            "daily_spend_cap_usd": sub["daily_spend_cap_usd"],
                            "max_order_usd": sub["max_order_usd"],
                            "current_params": cur_params,
                            "baseline_metrics": sub.get("baseline_metrics") or {},
                        },
                        "post_metrics_json": post_metrics,
                        "recent_orders_json": compact_orders,
                        "previous_reviews_json": compact_prev,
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
                    trace_type="live_copy_review",
                    prompt_version=tpl.version,
                    temperature=0.1,
                )
                decision = parse_copy_review_json(
                    raw_json,
                    current_params=cur_params,
                    force_stop_reason=force_stop_reason,
                )
                model_used = self.config.deepseek_model
            except (DeepSeekAPIError, ValueError, json.JSONDecodeError):
                decision = _deterministic_live_review(
                    sub,
                    post_metrics,
                    force_stop_reason=force_stop_reason,
                    budget_exhausted_reason=budget_reason,
                )
        else:
            decision = _deterministic_live_review(
                sub,
                post_metrics,
                force_stop_reason=force_stop_reason,
                budget_exhausted_reason=budget_reason,
            )

        # 代码级实盘双铁律护栏：
        # 1) 额度耗尽时强制至少 PAUSE（防止继续发单）
        if budget_exhausted and decision["action"] in ("KEEP", "ADJUST_PARAMS"):
            decision["action"] = "PAUSE"
            decision["drift_signals"].insert(0, f"【实盘额度护栏】{budget_reason}")
            decision["summary"] = f"【实盘额度耗尽自动暂停】{budget_reason}。" + decision["summary"]

        # 2) AI 在实盘中只能收紧或保持单市场仓位上限，绝不允许擅自放大风险敞口
        rec_params = dict(decision["recommended_params"])
        if float(rec_params["max_position_pct"]) > float(cur_params["max_position_pct"]):
            rec_params["max_position_pct"] = float(cur_params["max_position_pct"])
        decision["recommended_params"] = rec_params

        now = int(time.time())
        interval_sec = max(60, int(float(sub["review_interval_hours"]) * 3600))
        should_apply = bool(sub["auto_apply_ai"]) or dd_breached or budget_exhausted

        after_params = dict(cur_params)
        update_fields: dict[str, Any] = {
            "last_review_at": now,
            "next_review_at": now + interval_sec,
        }

        if should_apply:
            action = decision["action"]
            if action == "STOP":
                update_fields["status"] = "stopped"
                update_fields["stop_reason"] = decision["summary"]
            elif action == "PAUSE":
                update_fields["status"] = "paused"
                update_fields["stop_reason"] = decision["summary"]
            elif action == "ADJUST_PARAMS":
                new_pos_pct = float(rec_params["max_position_pct"])
                # 仓位比例收紧时，按同一最大金额额度同比例重算单笔下单上限
                new_max_order = round(
                    min(float(sub["max_usage_budget_usd"]), max(1.0, float(sub["max_usage_budget_usd"]) * (new_pos_pct / 100.0))),
                    2,
                )
                update_fields.update(
                    {
                        "max_position_pct": new_pos_pct,
                        "max_order_usd": new_max_order,
                        "max_delay_seconds": int(rec_params["max_delay_seconds"]),
                        "max_slippage_cents": float(rec_params["max_slippage_cents"]),
                        "stop_loss_pct": float(rec_params["stop_loss_pct"]),
                        "max_drawdown_stop_pct": float(rec_params["max_drawdown_stop_pct"]),
                        "avoid_categories": list(rec_params["avoid_categories"]),
                    }
                )
                after_params = dict(rec_params)

        updated_sub = self.store.update_live_subscription(live_sub_id, update_fields) or sub
        review_id = self.store.insert_live_review(
            {
                "live_sub_id": live_sub_id,
                "trigger_type": trigger_type,
                "action": decision["action"],
                "summary": decision["summary"],
                "drift_signals": decision["drift_signals"],
                "before_params": cur_params,
                "recommended_params": rec_params,
                "after_params": after_params if should_apply else cur_params,
                "applied": should_apply,
                "model": model_used,
                "token_usage": token_usage,
                "metrics_snapshot": post_metrics,
            }
        )

        # 实盘风控事件自动沉淀至 Episodic Memory，供对话 Agent 跨会话吸取教训
        if decision["action"] in ("ADJUST_PARAMS", "PAUSE", "STOP"):
            try:
                self.store.add_episodic_memory(
                    title=f"[实盘] {sub['display_name']} 4h复盘触发 {decision['action']}",
                    address=sub["address"],
                    outcome_tag=f"live_{decision['action'].lower()}",
                    lesson=(
                        f"实盘触发动作: {decision['action']} | 已用额度 ${post_metrics['spent_usd']:,.2f}/${post_metrics['max_usage_budget_usd']:,.2f} | "
                        f"结论: {decision['summary']} | 信号: {'; '.join(decision['drift_signals'][:3])}"
                    ),
                    context={
                        "live_sub_id": live_sub_id,
                        "execution_mode": sub["execution_mode"],
                        "live_roi": post_metrics["live_roi"],
                        "max_drawdown_pct": post_metrics["max_drawdown_pct"],
                    },
                )
            except Exception:
                pass

        return {
            "review_id": review_id,
            "live_sub_id": live_sub_id,
            "trigger_type": trigger_type,
            "action": decision["action"],
            "applied": should_apply,
            "decision": decision,
            "metrics_snapshot": post_metrics,
            "model": model_used,
            "token_usage": token_usage,
            "subscription": updated_sub,
        }

    def apply_review_decision(self, live_sub_id: str, review_id: int) -> dict[str, Any]:
        """人工审批采纳一条未自动生效的真实跟单 AI 复盘建议。"""
        sub = self.store.get_live_subscription(live_sub_id)
        if not sub:
            raise ValueError(f"真实跟单不存在: {live_sub_id}")
        reviews = self.store.list_live_reviews(live_sub_id, limit=50)
        target = next((r for r in reviews if r["id"] == review_id), None)
        if not target:
            raise ValueError(f"实盘复盘记录不存在: {review_id}")
        if target["applied"]:
            return sub

        rec = target["recommended_params"] or {}
        action = target["action"]
        updates: dict[str, Any] = {}
        if action == "STOP":
            updates["status"] = "stopped"
            updates["stop_reason"] = target["summary"]
        elif action == "PAUSE":
            updates["status"] = "paused"
            updates["stop_reason"] = target["summary"]
        elif action == "ADJUST_PARAMS":
            new_pos_pct = min(float(sub["max_position_pct"]), float(rec.get("max_position_pct", sub["max_position_pct"])))
            new_max_order = round(
                min(float(sub["max_usage_budget_usd"]), max(1.0, float(sub["max_usage_budget_usd"]) * (new_pos_pct / 100.0))),
                2,
            )
            updates.update(
                {
                    "max_position_pct": new_pos_pct,
                    "max_order_usd": new_max_order,
                    "max_delay_seconds": int(rec.get("max_delay_seconds", sub["max_delay_seconds"])),
                    "max_slippage_cents": float(rec.get("max_slippage_cents", sub["max_slippage_cents"])),
                    "stop_loss_pct": float(rec.get("stop_loss_pct", sub["stop_loss_pct"])),
                    "max_drawdown_stop_pct": float(rec.get("max_drawdown_stop_pct", sub["max_drawdown_stop_pct"])),
                    "avoid_categories": list(rec.get("avoid_categories", sub["avoid_categories"])),
                }
            )
        updated = self.store.update_live_subscription(live_sub_id, updates) or sub
        self.store.mark_live_review_applied(review_id, _extract_live_tunable_params(updated))
        return updated

    def update_params(self, live_sub_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        """手动调整真实跟单的最大金额额度（支持自动同比例重算单笔/日上限）、执行模式或启停状态。"""
        sub = self.store.get_live_subscription(live_sub_id)
        if not sub:
            raise ValueError(f"真实跟单不存在: {live_sub_id}")

        clean: dict[str, Any] = {}
        new_budget = float(sub["max_usage_budget_usd"])
        if "max_usage_budget_usd" in updates:
            new_budget = round(float(updates["max_usage_budget_usd"]), 2)
            if new_budget < 10.0:
                raise ValueError("最大使用金额额度不能低于 10 USD")
            if new_budget < float(sub["spent_usd"]):
                raise ValueError(f"新额度 ${new_budget:,.2f} 不能低于已使用金额 ${sub['spent_usd']:,.2f}")
            clean["max_usage_budget_usd"] = new_budget
            if float(sub.get("paper_allocation_usd") or 0.0) > 0:
                clean["scale_ratio"] = round(new_budget / float(sub["paper_allocation_usd"]), 6)

        new_pos_pct = float(sub["max_position_pct"])
        if "max_position_pct" in updates:
            new_pos_pct = max(1.0, min(25.0, float(updates["max_position_pct"])))
            clean["max_position_pct"] = new_pos_pct

        # 只要修改了总额度或单市场仓位比例，自动同比例更新单笔下单上限
        if "max_usage_budget_usd" in updates or "max_position_pct" in updates:
            clean["max_order_usd"] = round(min(new_budget, max(1.0, new_budget * (new_pos_pct / 100.0))), 2)
            if "daily_spend_cap_usd" not in updates:
                old_budget = max(1.0, float(sub["max_usage_budget_usd"]))
                old_daily_ratio = min(1.0, max(0.1, float(sub["daily_spend_cap_usd"]) / old_budget))
                clean["daily_spend_cap_usd"] = round(min(new_budget, max(clean["max_order_usd"], new_budget * old_daily_ratio)), 2)

        if "daily_spend_cap_usd" in updates:
            daily_val = round(float(updates["daily_spend_cap_usd"]), 2)
            if daily_val < 1.0:
                raise ValueError("单日使用额度上限不能低于 1 USD")
            clean["daily_spend_cap_usd"] = min(new_budget, daily_val)

        if "execution_mode" in updates:
            mode = str(updates["execution_mode"]).strip().lower()
            if mode not in ("dry_run", "live_clob"):
                raise ValueError("execution_mode 只能是 dry_run 或 live_clob")
            demo_addrs = {c.address.lower() for c in get_demo_cases().values()}
            if mode == "live_clob" and str(sub["address"]).lower() in demo_addrs:
                raise ValueError("内置虚拟样例（demo）无链上真实成交，不能切换为 live_clob 真实下单，请改用真实交易员。")
            if mode == "live_clob" and not self.executor.get_status()["ready_for_live_clob"]:
                missing = "；".join(self.executor.get_status()["missing_requirements"])
                raise ValueError(f"无法切换至 live_clob 实盘下单：{missing}")
            clean["execution_mode"] = mode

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
            clean["avoid_categories"] = (
                [x.strip() for x in raw.split(",") if x.strip()]
                if isinstance(raw, str)
                else [str(x).strip() for x in (raw or []) if str(x).strip()]
            )
        if "auto_apply_ai" in updates:
            clean["auto_apply_ai"] = bool(updates["auto_apply_ai"])
        if "review_interval_hours" in updates:
            ih = max(0.1, min(168.0, float(updates["review_interval_hours"])))
            clean["review_interval_hours"] = ih
            clean["next_review_at"] = int(time.time()) + int(ih * 3600)
        if "status" in updates and updates["status"] in ("active", "paused", "stopped"):
            clean["status"] = updates["status"]
            if updates["status"] == "active":
                clean["stop_reason"] = ""

        updated = self.store.update_live_subscription(live_sub_id, clean)
        assert updated is not None
        return updated

    def emergency_stop_all(self, reason: str = "用户触发全局一键紧急止停（Kill Switch）") -> dict[str, Any]:
        """全局紧急止停总闸：立即将全部处于 `active` 状态的真实跟单置为 `paused` 并记录原因。"""
        active_subs = self.store.list_live_subscriptions(status="active")
        stopped_ids: list[str] = []
        for s in active_subs:
            self.store.update_live_subscription(
                s["live_sub_id"],
                {"status": "paused", "stop_reason": reason},
            )
            stopped_ids.append(s["live_sub_id"])
        return {"paused_count": len(stopped_ids), "paused_ids": stopped_ids, "reason": reason}

    def get_subscription_detail(self, live_sub_id: str) -> dict[str, Any] | None:
        """获取单条真实跟单完整详情（订阅配置 + 额度使用 + 实盘订单 + 4h AI 复盘历史）。"""
        sub = self.store.get_live_subscription(live_sub_id)
        if not sub:
            return None
        orders = self.store.list_live_orders(live_sub_id, limit=100)
        reviews = self.store.list_live_reviews(live_sub_id, limit=30)
        post_metrics = self.compute_post_live_metrics(sub, orders)
        return {
            **sub,
            "post_metrics": post_metrics,
            "orders": orders,
            "reviews": reviews,
        }

    def get_portfolio_overview(self) -> dict[str, Any]:
        """汇总全部真实跟单的额度使用、实盘盈亏、活跃数量与 CLOB 执行器状态。"""
        subs = self.store.list_live_subscriptions()
        total_budget = round(sum(float(s["max_usage_budget_usd"]) for s in subs), 2)
        total_spent = round(sum(float(s["spent_usd"]) for s in subs), 2)
        total_remaining = round(max(0.0, total_budget - total_spent), 2)
        total_pnl = round(sum(float(s["realized_pnl_usd"]) for s in subs), 2)
        total_roi = round(total_pnl / total_budget, 4) if total_budget > 0 else 0.0
        return {
            "summary": {
                "total_count": len(subs),
                "active_count": sum(1 for s in subs if s["status"] == "active"),
                "paused_count": sum(1 for s in subs if s["status"] == "paused"),
                "stopped_count": sum(1 for s in subs if s["status"] == "stopped"),
                "live_clob_count": sum(1 for s in subs if s["execution_mode"] == "live_clob"),
                "dry_run_count": sum(1 for s in subs if s["execution_mode"] == "dry_run"),
                "total_budget_usd": total_budget,
                "total_spent_usd": total_spent,
                "total_remaining_usd": total_remaining,
                "total_pnl_usd": total_pnl,
                "total_roi": total_roi,
            },
            "executor": self.executor.get_status(),
            "account_snapshot": self.get_cached_account_snapshot(),
            "subscriptions": subs,
        }
