"""每 4 小时自动复盘后台守护调度器（驱动 DeepSeek 定期巡检所有活跃模拟跟单）。"""

from __future__ import annotations

import threading
import time
from typing import Any

from polymarket_agent.copy_trading.engine import CopyTradingEngine
from polymarket_agent.live_trading.engine import LiveCopyTradingEngine


class CopyReviewScheduler:
    """周期性检查到期的活跃模拟跟单与真实跟单，并触发每 4 小时 AI 复盘的后台线程调度器。"""

    def __init__(
        self,
        engine: CopyTradingEngine,
        *,
        live_engine: LiveCopyTradingEngine | None = None,
        poll_interval_seconds: float = 30.0,
        use_deepseek: bool = True,
    ) -> None:
        """初始化 4 小时双盘复盘调度器。

        Args:
            engine: `CopyTradingEngine` 模拟跟单引擎实例。
            live_engine: 可选 `LiveCopyTradingEngine` 真实跟单引擎实例；传入后一并每 4 小时巡检实盘。
            poll_interval_seconds: 后台检查 SQLite `next_review_at` 的轮询间隔（秒），默认 30 秒。
            use_deepseek: 定时复盘触发时是否优先调用真实 DeepSeek API。
        """
        self.engine = engine
        self.live_engine = live_engine
        self.poll_interval_seconds = max(1.0, poll_interval_seconds)
        self.use_deepseek = use_deepseek
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_tick_at: int = 0
        self._last_live_sync_at: int = 0
        self._last_paper_sync_at: int = 0
        self._total_auto_reviews: int = 0
        self._total_live_auto_reviews: int = 0
        self._total_live_auto_orders: int = 0
        self._total_paper_auto_orders: int = 0
        self._last_error: str = ""

    def start(self) -> None:
        """启动后台守护线程（幂等操作，重复调用不会创建多个线程）。"""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="pm-copy-4h-scheduler",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """发送停止信号并优雅结束后台巡检线程。"""
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def run_due_once(self, now_ts: int | None = None) -> list[dict[str, Any]]:
        """立即检查并执行当前所有已到复盘时间的活跃模拟跟单（便于测试与手动触发）。

        Args:
            now_ts: 可选指定基准时间戳（秒）；未传时取当前系统时间。

        Returns:
            本次实际触发并完成的复盘结果列表。
        """
        self._last_tick_at = now_ts if now_ts is not None else int(time.time())
        due_subs = self.engine.store.list_due_copy_subscriptions(now_ts=self._last_tick_at)
        executed: list[dict[str, Any]] = []
        for sub in due_subs:
            if self._stop_event.is_set():
                break
            try:
                res = self.engine.run_ai_review(
                    sub["sub_id"],
                    trigger_type="scheduled_4h",
                    use_deepseek=self.use_deepseek,
                    sync_before_review=True,
                    demo_scenario="normal",
                )
                self._total_auto_reviews += 1
                self._last_error = ""
                executed.append(res)
            except Exception as exc:
                self._last_error = f"{sub['sub_id']}: {exc}"

        # 同时巡检到期的活跃真实跟单（同样每 4 小时自动复盘守护）
        if self.live_engine is not None:
            due_live = self.live_engine.store.list_due_live_subscriptions(now_ts=self._last_tick_at)
            for lsub in due_live:
                if self._stop_event.is_set():
                    break
                try:
                    res = self.live_engine.run_ai_review(
                        lsub["live_sub_id"],
                        trigger_type="scheduled_4h",
                        use_deepseek=self.use_deepseek,
                        sync_before_review=True,
                    )
                    self._total_auto_reviews += 1
                    self._total_live_auto_reviews += 1
                    self._last_error = ""
                    executed.append(res)
                except Exception as exc:
                    self._last_error = f"{lsub['live_sub_id']}: {exc}"
        return executed

    def sync_active_live_once(self) -> int:
        """高频巡检全部处于 `active` 状态的真实链上跟单订阅，自动同步最新成交信号。

        Returns:
            本轮后台自动同步新增处理的订单/拦截记录总数。
        """
        if self.live_engine is None:
            return 0
        self._last_live_sync_at = int(time.time())
        active_live = self.live_engine.store.list_live_subscriptions(status="active")
        total_new = 0
        for lsub in active_live:
            if self._stop_event.is_set():
                break
            try:
                res = self.live_engine.sync_subscription(lsub["live_sub_id"])
                added = int(res.get("new_orders", 0) or 0)
                total_new += added
                self._total_live_auto_orders += added
            except Exception as exc:
                self._last_error = f"sync:{lsub['live_sub_id']}: {exc}"
        return total_new

    def sync_active_paper_live_once(self) -> int:
        """周期性自动同步模拟盘中全部处于 `active` 状态的真实链上交易员（跳过虚拟 demo 样例）。

        Returns:
            本轮模拟盘自动同步新增的镜像订单总数。
        """
        self._last_paper_sync_at = int(time.time())
        active_subs = self.engine.store.list_copy_subscriptions(status="active")
        total_new = 0
        for sub in active_subs:
            if self._stop_event.is_set():
                break
            if str(sub.get("source") or "").lower() != "live":
                continue
            try:
                res = self.engine.sync_subscription(sub["sub_id"], scenario="normal")
                added = int(res.get("new_orders", 0) or 0)
                total_new += added
                self._total_paper_auto_orders += added
            except Exception as exc:
                self._last_error = f"paper_sync:{sub['sub_id']}: {exc}"
        return total_new

    def _run_loop(self) -> None:
        """调度器主循环：每轮自动同步活跃实盘信号，每 2 轮同步活跃真实模拟盘，并检查 4 小时到期复盘。"""
        tick = 0
        while not self._stop_event.is_set():
            self.sync_active_live_once()
            if tick % 2 == 0:
                self.sync_active_paper_live_once()
            self.run_due_once()
            tick += 1
            self._stop_event.wait(timeout=self.poll_interval_seconds)

    def get_status(self) -> dict[str, Any]:
        """返回调度器实时健康状态，供前端展示 30s 实盘/60s 模拟盘自动同步与 4h AI 复盘指示灯。"""
        return {
            "running": bool(self._thread and self._thread.is_alive()),
            "poll_interval_seconds": self.poll_interval_seconds,
            "last_tick_at": self._last_tick_at,
            "last_live_sync_at": self._last_live_sync_at,
            "last_paper_sync_at": self._last_paper_sync_at,
            "total_auto_reviews": self._total_auto_reviews,
            "total_live_auto_reviews": self._total_live_auto_reviews,
            "total_live_auto_orders": self._total_live_auto_orders,
            "total_paper_auto_orders": self._total_paper_auto_orders,
            "last_error": self._last_error,
        }
