"""后台异步长任务管理器：支持线程池调度、实时 SSE 订阅、任务取消与 HITL 恢复。"""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterator

from polymarket_agent.config import AppConfig, CopyConstraints
from polymarket_agent.demo_data import get_demo_cases
from polymarket_agent.storage.sqlite_store import SQLiteStore
from polymarket_agent.workflows.batch_workflow import BatchScanWorkflow, TaskCancelledError
from polymarket_agent.workflows.inspect_trader import (
    format_report_markdown,
    run_live_trader_inspection,
    run_trader_inspection_from_data,
)


class TaskManager:
    """管理所有后台异步调研任务与 SSE 实时事件流推送的核心调度器。"""

    TERMINAL_STATUSES = {"completed", "failed", "cancelled"}

    def __init__(self, config: AppConfig, store: SQLiteStore, max_workers: int = 3) -> None:
        """初始化异步任务管理器与后台工作线程池。

        Args:
            config: 全局应用配置。
            store: SQLite 持久化仓库。
            max_workers: 后台并发执行任务的最大线程数。
        """
        self.config = config
        self.store = store
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="pm-worker")
        self._lock = threading.Lock()
        self._cancel_flags: dict[str, threading.Event] = {}
        self._event_cond = threading.Condition()
        self._event_seq = 0

    def _emit_event(
        self,
        task_id: str,
        event_type: str,
        node: str,
        message: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """写入任务进度事件到 SQLite，并唤醒所有正在监听该任务的 SSE 连接。

        Args:
            task_id: 任务 ID。
            event_type: 事件类型。
            node: 工作流节点名。
            message: 可读日志消息。
            payload: 附带结构化载荷。

        Returns:
            写入后的完整事件字典。
        """
        evt = self.store.append_task_event(
            task_id=task_id,
            event_type=event_type,
            node=node,
            message=message,
            payload=payload,
        )
        with self._event_cond:
            self._event_seq += 1
            self._event_cond.notify_all()
        return evt

    def _get_cancel_event(self, task_id: str) -> threading.Event:
        """获取或创建指定任务对应的线程安全取消信号 `threading.Event`。"""
        with self._lock:
            ev = self._cancel_flags.get(task_id)
            if ev is None:
                ev = threading.Event()
                self._cancel_flags[task_id] = ev
            return ev

    def submit_batch_scan(self, params: dict[str, Any]) -> dict[str, Any]:
        """提交一个异步批量海选工作流任务并立即返回任务初始记录。

        Args:
            params: 海选参数（如 `user_goal`、`source`、`candidate_limit`、`sim_delay_seconds`、`use_deepseek`）。

        Returns:
            刚创建的任务元数据字典（含 `task_id`）。
        """
        task_id = f"scan_{uuid.uuid4().hex[:12]}"
        source = str(params.get("source") or "demo_pool")
        goal = str(params.get("user_goal") or "").strip()
        title = goal[:42] if goal else f"批量海选 ({source})"

        self.store.create_task(
            task_id=task_id,
            task_type="batch_scan",
            title=title,
            params=params,
            status="pending",
            current_node="parse_intent",
        )
        self._emit_event(task_id, "created", "init", f"已创建异步海选任务 {task_id}，等待 Worker 调度...")

        cancel_ev = self._get_cancel_event(task_id)
        self._executor.submit(self._run_batch_worker, task_id, params, cancel_ev)
        return self.store.get_task(task_id) or {"task_id": task_id, "status": "pending"}

    def resume_batch_review(self, task_id: str, selected_addresses: list[str]) -> dict[str, Any]:
        """接收前端人工复核勾选名单，从 Checkpoint 异步恢复执行组合对比节点。

        Args:
            task_id: 当前处于 `waiting_review` 的任务 ID。
            selected_addresses: 用户勾选的钱包地址列表。

        Returns:
            更新后的任务摘要字典。

        Raises:
            ValueError: 任务不存在或当前不在 `waiting_review` 状态时抛出。
        """
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在: {task_id}")
        if task["status"] != "waiting_review":
            raise ValueError(f"任务当前状态为 {task['status']}，仅 waiting_review 状态支持人工复核恢复。")

        cancel_ev = self._get_cancel_event(task_id)
        cancel_ev.clear()
        self.store.update_task(task_id, status="running", current_node="compare_portfolio")
        self._emit_event(
            task_id,
            "review_submitted",
            "human_review",
            f"已提交人工复核选择（共 {len(selected_addresses)} 位），正在恢复工作流...",
            {"selected_addresses": selected_addresses},
        )
        self._executor.submit(self._run_resume_worker, task_id, selected_addresses, cancel_ev)
        return self.store.get_task(task_id) or task

    def submit_single_inspect(self, params: dict[str, Any]) -> dict[str, Any]:
        """提交单个钱包地址的异步体检任务（支持真实 Polymarket 地址或内置 demo 样例）。

        Args:
            params: 请求参数（`address`、`sim_delay_seconds`、`capital_usd`、`use_deepseek`、`demo_key`）。

        Returns:
            新创建的任务元数据字典。
        """
        task_id = f"insp_{uuid.uuid4().hex[:12]}"
        address = str(params.get("address") or "").strip().lower()
        demo_key = str(params.get("demo_key") or "").strip()
        title = f"单地址体检: {demo_key or address[:12]}"

        self.store.create_task(
            task_id=task_id,
            task_type="single_inspect",
            title=title,
            params=params,
            status="pending",
            current_node="fetch_data",
        )
        self._emit_event(task_id, "created", "init", f"已提交单地址体检任务 {task_id}...")

        cancel_ev = self._get_cancel_event(task_id)
        self._executor.submit(self._run_single_worker, task_id, params, cancel_ev)
        return self.store.get_task(task_id) or {"task_id": task_id, "status": "pending"}

    def cancel_task(self, task_id: str) -> dict[str, Any]:
        """请求取消一个运行中或等待人工复核的异步任务。

        Args:
            task_id: 目标任务 ID。

        Returns:
            更新后的任务信息字典。

        Raises:
            ValueError: 任务不存在时抛出。
        """
        task = self.store.get_task(task_id)
        if not task:
            raise ValueError(f"任务不存在: {task_id}")
        if task["status"] in self.TERMINAL_STATUSES:
            return task

        cancel_ev = self._get_cancel_event(task_id)
        cancel_ev.set()
        if task["status"] in ("pending", "waiting_review"):
            self.store.update_task(task_id, status="cancelled", error="任务已被用户取消")
            self._emit_event(task_id, "cancelled", task["current_node"], "任务已取消。")
        else:
            self._emit_event(task_id, "cancel_requested", task["current_node"], "已发送取消信号，等待当前步骤结束...")
        return self.store.get_task(task_id) or task

    def _run_batch_worker(
        self, task_id: str, params: dict[str, Any], cancel_ev: threading.Event
    ) -> None:
        """后台线程入口：运行批量海选工作流并统一捕获取消和异常状态。"""
        wf = BatchScanWorkflow(
            config=self.config,
            store=self.store,
            emit_event=lambda et, nd, msg, pl: self._emit_event(task_id, et, nd, msg, pl),
            is_cancelled=cancel_ev.is_set,
        )
        try:
            wf.run_until_review_or_done(task_id, params)
        except TaskCancelledError as exc:
            self.store.update_task(task_id, status="cancelled", error=str(exc))
            self._emit_event(task_id, "cancelled", "cancelled", str(exc))
        except Exception as exc:
            self.store.update_task(task_id, status="failed", error=str(exc))
            self._emit_event(task_id, "failed", "failed", f"任务执行失败：{exc}")

    def _run_resume_worker(
        self, task_id: str, selected_addresses: list[str], cancel_ev: threading.Event
    ) -> None:
        """后台线程入口：人工复核后从 Checkpoint 恢复执行组合对比研报。"""
        wf = BatchScanWorkflow(
            config=self.config,
            store=self.store,
            emit_event=lambda et, nd, msg, pl: self._emit_event(task_id, et, nd, msg, pl),
            is_cancelled=cancel_ev.is_set,
        )
        try:
            wf.resume_after_review(task_id, selected_addresses)
        except TaskCancelledError as exc:
            self.store.update_task(task_id, status="cancelled", error=str(exc))
            self._emit_event(task_id, "cancelled", "cancelled", str(exc))
        except Exception as exc:
            self.store.update_task(task_id, status="failed", error=str(exc))
            self._emit_event(task_id, "failed", "failed", f"组合对比执行失败：{exc}")

    def _run_single_worker(
        self, task_id: str, params: dict[str, Any], cancel_ev: threading.Event
    ) -> None:
        """后台线程入口：执行单个地址的量化体检与可选 DeepSeek 画像。"""
        try:
            if cancel_ev.is_set():
                raise TaskCancelledError("任务已被用户取消")

            self.store.update_task(
                task_id,
                status="running",
                current_node="fetch_data",
                progress_current=1,
                progress_total=3,
            )
            constraints = CopyConstraints(
                capital_usd=float(params.get("capital_usd", 5000.0)),
                sim_delay_seconds=int(params.get("sim_delay_seconds", 60)),
            )
            use_deepseek = bool(params.get("use_deepseek", False)) and bool(
                self.config.deepseek_api_key and not self.config.deepseek_api_key.startswith("sk-your-")
            )
            demo_key = str(params.get("demo_key") or "").strip()

            if demo_key:
                cases = get_demo_cases()
                if demo_key not in cases:
                    raise ValueError(f"未知样例: {demo_key}")
                case = cases[demo_key]
                self._emit_event(task_id, "progress", "fetch_data", f"加载内置样例 {case.label}...")
                self.store.update_task(task_id, current_node="analyze", progress_current=2, progress_total=3)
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
                    use_mock_llm=not use_deepseek,
                    reference_now_ts=case.reference_now_ts,
                )
            else:
                address = str(params.get("address") or "").strip().lower()
                if not address.startswith("0x"):
                    raise ValueError("请输入合法的 0x 开头 Polymarket 钱包地址")
                self._emit_event(task_id, "progress", "fetch_data", f"正在从 Polymarket 拉取 {address} 数据...")
                self.store.update_task(task_id, current_node="analyze", progress_current=2, progress_total=3)
                report = run_live_trader_inspection(
                    address=address,
                    config=self.config,
                    constraints=constraints,
                    use_llm=use_deepseek,
                    fetch_price_history=bool(params.get("fetch_price_history", True)),
                )

            if cancel_ev.is_set():
                raise TaskCancelledError("任务已被用户取消")

            result_payload = {
                "report": report.to_dict(),
                "markdown": format_report_markdown(report),
            }
            self.store.update_task(
                task_id,
                status="completed",
                current_node="completed",
                progress_current=3,
                progress_total=3,
                result=result_payload,
            )
            self._emit_event(
                task_id,
                "completed",
                "completed",
                f"体检完成！可跟单分 {report.metrics.copyability_score:.1f}，标签 {report.metrics.filter_verdict.tag}。",
                {"tag": report.metrics.filter_verdict.tag, "score": report.metrics.copyability_score},
            )
        except TaskCancelledError as exc:
            self.store.update_task(task_id, status="cancelled", error=str(exc))
            self._emit_event(task_id, "cancelled", "cancelled", str(exc))
        except Exception as exc:
            self.store.update_task(task_id, status="failed", error=str(exc))
            self._emit_event(task_id, "failed", "failed", f"单地址体检失败：{exc}")

    def stream_task_events(
        self, task_id: str, after_id: int = 0, heartbeat_seconds: float = 15.0
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        """生成面向 SSE 接口的增量事件迭代器，任务到达终态或等待复核后自动收尾。

        Args:
            task_id: 订阅的任务 ID。
            after_id: 断线重连时的最后已收事件 ID。
            heartbeat_seconds: 无新事件时发送心跳保活的间隔秒数。

        Yields:
            `(sse_event_name, event_payload_dict)` 二元组。
        """
        last_id = after_id
        while True:
            with self._event_cond:
                seen_seq = self._event_seq

            events = self.store.list_task_events(task_id, after_id=last_id)
            for evt in events:
                last_id = int(evt["id"])
                yield evt["event_type"], evt

            task = self.store.get_task(task_id)
            if not task:
                yield "error", {"message": "Task not found"}
                return

            if task["status"] in self.TERMINAL_STATUSES or task["status"] == "waiting_review":
                # 终态/暂停态退出前补拉一次增量事件，确保尾部事件（如 waiting_review/completed）零丢失
                for tail_evt in self.store.list_task_events(task_id, after_id=last_id):
                    last_id = int(tail_evt["id"])
                    yield tail_evt["event_type"], tail_evt
                yield "task_snapshot", task
                return

            with self._event_cond:
                if self._event_seq != seen_seq:
                    continue
                notified = self._event_cond.wait(timeout=heartbeat_seconds)
            if not notified:
                yield "heartbeat", {"task_id": task_id, "status": task["status"]}

    def recover_interrupted_tasks(self) -> list[str]:
        """Durable Execution 启动自愈：扫描上次进程意外退出遗留的未完成任务并安全恢复或断点续跑。

        Returns:
            本次自愈恢复的任务 ID 列表。
        """
        recovered: list[str] = []
        for task in self.store.list_interrupted_tasks():
            tid = task["task_id"]
            if task["task_type"] == "batch_scan":
                cp = task.get("checkpoint") or {}
                if cp.get("candidate_cards") and task.get("current_node") == "analyze_batch":
                    # 已有部分扫描结果：直接转入 waiting_review 保护已花费的 API/Token 成果
                    self.store.update_task(tid, status="waiting_review", current_node="human_review")
                    self._emit_event(
                        tid,
                        "waiting_review",
                        "human_review",
                        f"服务重启自愈：已从 SQLite Checkpoint 恢复 {len(cp['candidate_cards'])} 位已体检候选人，请人工复核继续。",
                    )
                    recovered.append(tid)
                else:
                    cancel_ev = self._get_cancel_event(tid)
                    self._emit_event(tid, "recovered", "init", "服务重启自愈：正在重新调度上次中断的批量海选任务...")
                    self._executor.submit(self._run_batch_worker, tid, task.get("params") or {}, cancel_ev)
                    recovered.append(tid)
            else:
                self.store.update_task(tid, status="failed", error="服务重启导致单次任务中断，请重新发起")
                self._emit_event(tid, "failed", "failed", "服务重启导致任务中断。")
        return recovered

    def shutdown(self) -> None:
        """优雅关闭后台任务线程池。"""
        self._executor.shutdown(wait=False)
