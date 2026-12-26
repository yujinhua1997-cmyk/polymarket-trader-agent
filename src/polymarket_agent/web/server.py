"""基于 Python 标准库 `ThreadingHTTPServer` 的 V1 REST + SSE 本地研究台服务。"""

from __future__ import annotations

import json
import mimetypes
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from polymarket_agent.chat.agent import ResearchChatAgent
from polymarket_agent.config import AppConfig
from polymarket_agent.copy_trading.engine import CopyTradingEngine
from polymarket_agent.copy_trading.scheduler import CopyReviewScheduler
from polymarket_agent.demo_data import get_demo_cases
from polymarket_agent.harness.permissions import ToolRiskTier
from polymarket_agent.live_trading.engine import LiveCopyTradingEngine
from polymarket_agent.storage.sqlite_store import SQLiteStore
from polymarket_agent.tasks.manager import TaskManager
from polymarket_agent.workflows.batch_workflow import BATCH_WORKFLOW_NODES

STATIC_DIR = Path(__file__).resolve().parent / "static"


class AgentHTTPServer(ThreadingHTTPServer):
    """持有应用配置、SQLite 仓库与异步任务管理器的多线程 HTTP 服务实例。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        config: AppConfig,
        store: SQLiteStore,
        task_manager: TaskManager,
        copy_engine: CopyTradingEngine,
        live_engine: LiveCopyTradingEngine,
        copy_scheduler: CopyReviewScheduler,
        chat_agent: ResearchChatAgent,
    ) -> None:
        """初始化多线程 HTTP 服务并绑定全部 V3/实盘核心引擎与后台调度器。

        Args:
            server_address: `(host, port)` 监听地址二元组。
            config: 全局应用配置。
            store: SQLite 持久化仓库。
            task_manager: 异步长任务管理器。
            copy_engine: 智能模拟跟单引擎。
            live_engine: 真实跟单引擎（含同比例同步与额度硬熔断）。
            copy_scheduler: 每 4 小时自动复盘后台调度器（覆盖模拟与实盘）。
            chat_agent: V3 多轮 ReAct 查库问答与长期记忆 Agent。
        """
        self.config = config
        self.store = store
        self.task_manager = task_manager
        self.copy_engine = copy_engine
        self.live_engine = live_engine
        self.copy_scheduler = copy_scheduler
        self.chat_agent = chat_agent
        super().__init__(server_address, AgentRequestHandler)


class AgentRequestHandler(BaseHTTPRequestHandler):
    """处理前端静态页面、REST API 以及 SSE 实时事件流的 HTTP 请求处理器。"""

    server: AgentHTTPServer

    def log_message(self, format: str, *args: Any) -> None:
        """覆写默认访问日志格式，保持终端输出简洁可读。"""
        return

    def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        """发送 UTF-8 编码的 JSON 响应并附带标准头部。

        Args:
            data: 可序列化为 JSON 的响应体对象。
            status: HTTP 状态码，默认 `200`。
        """
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, file_path: Path) -> None:
        """读取并发送 `static/` 目录下的前端静态资源文件。

        Args:
            file_path: 目标静态文件的绝对路径。
        """
        if not file_path.is_file():
            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
            return
        content = file_path.read_bytes()
        mime, _ = mimetypes.guess_type(str(file_path))
        content_type = mime or "application/octet-stream"
        if content_type.startswith("text/") or content_type in ("application/javascript", "application/json"):
            content_type += "; charset=utf-8"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(content)

    def _read_json_body(self) -> dict[str, Any]:
        """解析 POST 请求体中的 JSON 字典；空请求体返回空字典。

        Returns:
            解析后的请求参数字典。

        Raises:
            ValueError: 请求体不是合法 JSON 对象时抛出。
        """
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _stream_sse(self, task_id: str, after_id: int = 0) -> None:
        """建立 `text/event-stream` 长连接，将指定任务的后台进度事件实时推给浏览器。

        Args:
            task_id: 订阅的异步任务 ID。
            after_id: 断线重连起始事件 ID。
        """
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        try:
            for event_name, payload in self.server.task_manager.stream_task_events(
                task_id, after_id=after_id
            ):
                data_str = json.dumps(payload, ensure_ascii=False)
                chunk = f"event: {event_name}\ndata: {data_str}\n\n".encode("utf-8")
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return

    def _stream_chat_sse(
        self, session_id: str, *, message: str, use_deepseek: bool = True, route_mode: str = "auto"
    ) -> None:
        """建立 `text/event-stream` 响应流，实时推送路由决策、工具审计、思考链、回答文本与 GenUI 卡片。

        Args:
            session_id: 目标会话 ID。
            message: 用户提问内容。
            use_deepseek: 是否调用真实 DeepSeek。
            route_mode: 模型路由策略（`auto` / `chat` / `reasoner`）。
        """
        self.close_connection = True
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        try:
            for event_name, payload in self.server.chat_agent.stream_send_message(
                session_id=session_id,
                user_message=message,
                use_deepseek=use_deepseek,
                route_mode=route_mode,
            ):
                chunk = f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:
            err_chunk = f"event: error\ndata: {json.dumps({'error': str(exc)}, ensure_ascii=False)}\n\n".encode("utf-8")
            try:
                self.wfile.write(err_chunk)
                self.wfile.flush()
            except Exception:
                pass

    def do_GET(self) -> None:
        """路由分发所有 GET 请求：静态页面、健康检查、任务/报告/日志查询与 SSE 流。"""
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            self._send_file(STATIC_DIR / "index.html")
            return

        if path.startswith("/static/"):
            rel = path.removeprefix("/static/")
            target = (STATIC_DIR / rel).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())):
                self._send_json({"error": "Forbidden"}, status=HTTPStatus.FORBIDDEN)
                return
            self._send_file(target)
            return

        if path == "/api/health":
            cfg = self.server.config
            deepseek_ok = bool(cfg.deepseek_api_key and not cfg.deepseek_api_key.startswith("sk-your-"))
            cases = get_demo_cases()
            self._send_json(
                {
                    "status": "ok",
                    "version": "v3",
                    "deepseek_configured": deepseek_ok,
                    "deepseek_model": cfg.deepseek_model,
                    "workflow_nodes": BATCH_WORKFLOW_NODES,
                    "skills": self.server.chat_agent.skills.list_index(),
                    "demo_cases": [
                        {"key": c.key, "label": c.label, "address": c.address} for c in cases.values()
                    ],
                    "copy_scheduler": self.server.copy_scheduler.get_status(),
                    "harness_stats": self.server.store.get_harness_stats(),
                    "stats": {
                        "tasks_count": len(self.server.store.list_tasks(limit=200)),
                        "reports_count": len(self.server.store.list_recent_reports(limit=200)),
                        "llm_traces_count": self.server.store.count_llm_traces(),
                        "copy_active_count": len(self.server.store.list_copy_subscriptions(status="active")),
                        "live_active_count": len(self.server.store.list_live_subscriptions(status="active")),
                        "live_executor_ready": bool(self.server.live_engine.get_executor_status()["ready_for_live_clob"]),
                        "sessions_count": len(self.server.store.list_chat_sessions(limit=200)),
                        "memories_count": len(self.server.store.list_user_memories()),
                        "episodic_count": len(self.server.store.list_episodic_memories(limit=100)),
                        "procedural_count": len(self.server.store.list_procedural_rules(limit=100)),
                    },
                }
            )
            return

        if path == "/api/tasks":
            limit = int((qs.get("limit") or ["30"])[0])
            self._send_json({"tasks": self.server.store.list_tasks(limit=limit)})
            return

        if path.startswith("/api/tasks/"):
            rest = path.removeprefix("/api/tasks/").strip("/")
            parts = rest.split("/")
            task_id = parts[0]
            if len(parts) == 2 and parts[1] == "stream":
                after_id = int((qs.get("after_id") or ["0"])[0])
                self._stream_sse(task_id, after_id=after_id)
                return
            if len(parts) == 1:
                task = self.server.store.get_task(task_id)
                if not task:
                    self._send_json({"error": "Task not found"}, status=HTTPStatus.NOT_FOUND)
                    return
                task["events"] = self.server.store.list_task_events(task_id)
                self._send_json(task)
                return

        if path == "/api/traders/seeds":
            # 汇总可选种子交易员（实盘 > 模拟盘 > 已分析报告 > 内置样例），供前端「按画像搜相似交易员」一键选择
            seeds: list[dict[str, Any]] = []
            seen_addrs: set[str] = set()
            name_map: dict[str, str] = {}
            for s in self.server.store.list_live_subscriptions():
                name_map[s["address"].lower()] = s["display_name"]
            for s in self.server.store.list_copy_subscriptions():
                name_map.setdefault(s["address"].lower(), s["display_name"])

            for rep in self.server.store.list_latest_reports_per_trader(limit=80):
                addr = str(rep["address"]).lower()
                if addr in seen_addrs:
                    continue
                seen_addrs.add(addr)
                rdict = rep.get("report") or {}
                m = rdict.get("metrics") or {}
                cats = list((m.get("category_breakdown") or {}).keys())[:3]
                seeds.append(
                    {
                        "address": addr,
                        "display_name": name_map.get(addr) or f"{addr[:10]}...{addr[-4:]}",
                        "copyability_score": float(rep.get("copyability_score") or 0.0),
                        "tag": str(rep.get("tag") or ""),
                        "categories": cats,
                        "source_type": "analyzed",
                    }
                )

            # 仅在数据库尚无任何真实分析记录时才回退内置样例，避免污染真实种子池
            if not seeds:
                for key, case in get_demo_cases().items():
                    addr = case.address.lower()
                    if addr in seen_addrs:
                        continue
                    seen_addrs.add(addr)
                    seeds.append(
                        {
                            "address": addr,
                            "display_name": f"{key} ({case.label.split('（')[0]})",
                            "copyability_score": 0.0,
                            "tag": "DEMO",
                            "categories": [],
                            "source_type": "demo",
                            "demo_key": key,
                        }
                    )
            self._send_json({"seeds": seeds})
            return

        if path == "/api/reports":
            limit = int((qs.get("limit") or ["30"])[0])
            self._send_json({"reports": self.server.store.list_recent_reports(limit=limit)})
            return

        if path.startswith("/api/reports/"):
            raw_id = path.removeprefix("/api/reports/").strip("/")
            try:
                rep_id = int(raw_id)
            except ValueError:
                self._send_json({"error": "Invalid report id"}, status=HTTPStatus.BAD_REQUEST)
                return
            rec = self.server.store.get_report_by_id(rep_id)
            if not rec:
                self._send_json({"error": "Report not found"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_json(rec)
            return

        if path == "/api/traces":
            limit = int((qs.get("limit") or ["30"])[0])
            self._send_json({"traces": self.server.store.list_llm_traces(limit=limit)})
            return

        if path == "/api/copy/overview":
            overview = self.server.copy_engine.get_portfolio_overview()
            overview["scheduler"] = self.server.copy_scheduler.get_status()
            self._send_json(overview)
            return

        if path.startswith("/api/copy/subscriptions/"):
            sub_id = path.removeprefix("/api/copy/subscriptions/").strip("/")
            detail = self.server.copy_engine.get_subscription_detail(sub_id)
            if not detail:
                self._send_json({"error": "Copy subscription not found"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_json(detail)
            return

        if path == "/api/live/overview":
            overview = self.server.live_engine.get_portfolio_overview()
            overview["scheduler"] = self.server.copy_scheduler.get_status()
            self._send_json(overview)
            return

        if path == "/api/live/executor-status":
            self._send_json(self.server.live_engine.get_executor_status())
            return

        if path == "/api/live/account":
            self._send_json(self.server.live_engine.get_cached_account_snapshot())
            return

        if path.startswith("/api/live/subscriptions/"):
            live_sub_id = path.removeprefix("/api/live/subscriptions/").strip("/")
            detail = self.server.live_engine.get_subscription_detail(live_sub_id)
            if not detail:
                self._send_json({"error": "Live copy subscription not found"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_json(detail)
            return

        if path == "/api/live/promote/preview":
            try:
                paper_sub_id = str(body.get("paper_sub_id") or "").strip()
                if not paper_sub_id:
                    raise ValueError("缺少源模拟跟单 ID (paper_sub_id)")
                if body.get("max_usage_budget_usd") is None:
                    raise ValueError("请填写最大使用金额额度 (max_usage_budget_usd)")
                plan = self.server.live_engine.preview_promote_from_paper(
                    paper_sub_id,
                    float(body["max_usage_budget_usd"]),
                    daily_cap_ratio=float(body.get("daily_cap_ratio", 0.5)),
                )
                self._send_json(plan, status=HTTPStatus.OK)
            except (ValueError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/live/promote":
            try:
                paper_sub_id = str(body.get("paper_sub_id") or "").strip()
                if not paper_sub_id:
                    raise ValueError("缺少源模拟跟单 ID (paper_sub_id)")
                created = self.server.live_engine.promote_from_paper(paper_sub_id, body)
                self._send_json(created, status=HTTPStatus.CREATED)
            except (ValueError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/live/emergency-stop":
            reason = str(body.get("reason") or "用户触发全局一键紧急止停（Kill Switch）").strip()
            res = self.server.live_engine.emergency_stop_all(reason=reason)
            self._send_json(res, status=HTTPStatus.OK)
            return

        if path == "/api/live/account/refresh":
            snap = self.server.live_engine.refresh_account_snapshot_now()
            self._send_json(snap, status=HTTPStatus.OK)
            return

        if path == "/api/live/subscriptions":
            try:
                created = self.server.live_engine.enroll_live_trader(body)
                self._send_json(created, status=HTTPStatus.CREATED)
            except (ValueError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path.startswith("/api/live/subscriptions/"):
            rest = path.removeprefix("/api/live/subscriptions/").strip("/")
            parts = rest.split("/")
            try:
                if len(parts) == 2:
                    live_sub_id, action = parts[0], parts[1]
                    if action == "sync":
                        res = self.server.live_engine.sync_subscription(live_sub_id)
                        self._send_json(res, status=HTTPStatus.OK)
                        return
                    if action == "review":
                        res = self.server.live_engine.run_ai_review(
                            live_sub_id,
                            trigger_type="manual",
                            use_deepseek=bool(body.get("use_deepseek", True)),
                            sync_before_review=bool(body.get("sync_before_review", False)),
                        )
                        self._send_json(res, status=HTTPStatus.OK)
                        return
                    if action == "params":
                        updated = self.server.live_engine.update_params(live_sub_id, body)
                        self._send_json(updated, status=HTTPStatus.OK)
                        return
                if len(parts) == 4 and parts[1] == "reviews" and parts[3] == "apply":
                    live_sub_id = parts[0]
                    review_id = int(parts[2])
                    updated = self.server.live_engine.apply_review_decision(live_sub_id, review_id)
                    self._send_json(updated, status=HTTPStatus.OK)
                    return
            except (ValueError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/chat/sessions":
            self._send_json({"sessions": self.server.store.list_chat_sessions(limit=50)})
            return

        if path.startswith("/api/chat/sessions/"):
            session_id = path.removeprefix("/api/chat/sessions/").strip("/")
            session = self.server.store.get_chat_session(session_id)
            if not session:
                self._send_json({"error": "Session not found"}, status=HTTPStatus.NOT_FOUND)
                return
            all_msgs = self.server.store.list_chat_messages(session_id, limit=300)
            # 面向前端只展示 user 消息以及最终 assistant 回复（过滤中间 tool 原始帧）
            visible_msgs = [
                m
                for m in all_msgs
                if m["role"] == "user" or (m["role"] == "assistant" and not m.get("tool_calls"))
            ]
            self._send_json({"session": session, "messages": visible_msgs})
            return

        if path == "/api/memories":
            self._send_json(
                {
                    "memories": self.server.store.list_user_memories(),
                    "episodic": self.server.store.list_episodic_memories(limit=25),
                    "procedural": self.server.store.list_procedural_rules(limit=25),
                    "skills": self.server.chat_agent.skills.list_index(),
                }
            )
            return

        if path == "/api/harness/runs":
            limit = int((qs.get("limit") or ["30"])[0])
            self._send_json(
                {
                    "stats": self.server.store.get_harness_stats(),
                    "runs": self.server.store.list_harness_runs(limit=limit),
                }
            )
            return

        if path.startswith("/api/harness/runs/"):
            run_id = path.removeprefix("/api/harness/runs/").strip("/")
            rec = self.server.store.get_harness_run(run_id)
            if not rec:
                self._send_json({"error": "Harness run not found"}, status=HTTPStatus.NOT_FOUND)
                return
            self._send_json(rec)
            return

        self._send_json({"error": f"Unknown endpoint: {path}"}, status=HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        """路由分发所有 POST 请求：提交批量海选、单地址体检、人工复核恢复与任务取消。"""
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json({"error": f"Invalid JSON body: {exc}"}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/tasks/batch-scan":
            task = self.server.task_manager.submit_batch_scan(body)
            self._send_json(task, status=HTTPStatus.ACCEPTED)
            return

        if path == "/api/tasks/single-inspect":
            task = self.server.task_manager.submit_single_inspect(body)
            self._send_json(task, status=HTTPStatus.ACCEPTED)
            return

        if path.startswith("/api/tasks/"):
            rest = path.removeprefix("/api/tasks/").strip("/")
            parts = rest.split("/")
            if len(parts) == 2:
                task_id, action = parts[0], parts[1]
                try:
                    if action == "review":
                        selected = body.get("selected_addresses")
                        if not isinstance(selected, list) or not selected:
                            self._send_json(
                                {"error": "selected_addresses 必须为非空钱包地址数组"},
                                status=HTTPStatus.BAD_REQUEST,
                            )
                            return
                        task = self.server.task_manager.resume_batch_review(task_id, selected)
                        self._send_json(task, status=HTTPStatus.ACCEPTED)
                        return
                    if action == "cancel":
                        task = self.server.task_manager.cancel_task(task_id)
                        self._send_json(task, status=HTTPStatus.OK)
                        return
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return

        if path == "/api/copy/subscriptions":
            try:
                addr_chk = str(body.get("address") or "").strip().lower()
                demo_addrs = {c.address.lower() for c in get_demo_cases().values()}
                is_demo_req = bool(str(body.get("demo_key") or "").strip()) or addr_chk in demo_addrs
                if is_demo_req and not bool(body.get("allow_demo", False)):
                    raise ValueError("模拟跟单已关闭虚拟样例入池，仅支持添加真实的 Polymarket 交易员钱包地址。")
                created = self.server.copy_engine.enroll_trader(body)
                self._send_json(created, status=HTTPStatus.CREATED)
            except (ValueError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path.startswith("/api/copy/subscriptions/"):
            rest = path.removeprefix("/api/copy/subscriptions/").strip("/")
            parts = rest.split("/")
            try:
                if len(parts) == 2:
                    sub_id, action = parts[0], parts[1]
                    if action == "sync":
                        res = self.server.copy_engine.sync_subscription(
                            sub_id, scenario=str(body.get("scenario") or "normal")
                        )
                        self._send_json(res, status=HTTPStatus.OK)
                        return
                    if action == "review":
                        res = self.server.copy_engine.run_ai_review(
                            sub_id,
                            trigger_type="manual",
                            use_deepseek=bool(body.get("use_deepseek", True)),
                            sync_before_review=bool(body.get("sync_before_review", False)),
                            demo_scenario=str(body.get("demo_scenario") or "normal"),
                        )
                        self._send_json(res, status=HTTPStatus.OK)
                        return
                    if action == "params":
                        updated = self.server.copy_engine.update_params(sub_id, body)
                        self._send_json(updated, status=HTTPStatus.OK)
                        return
                if len(parts) == 4 and parts[1] == "reviews" and parts[3] == "apply":
                    sub_id = parts[0]
                    review_id = int(parts[2])
                    updated = self.server.copy_engine.apply_review_decision(sub_id, review_id)
                    self._send_json(updated, status=HTTPStatus.OK)
                    return
            except (ValueError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return

        if path == "/api/live/promote/preview":
            try:
                paper_sub_id = str(body.get("paper_sub_id") or "").strip()
                if not paper_sub_id:
                    raise ValueError("缺少源模拟跟单 ID (paper_sub_id)")
                if body.get("max_usage_budget_usd") is None:
                    raise ValueError("请填写最大使用金额额度 (max_usage_budget_usd)")
                plan = self.server.live_engine.preview_promote_from_paper(
                    paper_sub_id,
                    float(body["max_usage_budget_usd"]),
                    daily_cap_ratio=float(body.get("daily_cap_ratio", 0.5)),
                )
                self._send_json(plan, status=HTTPStatus.OK)
            except (ValueError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/live/promote":
            try:
                paper_sub_id = str(body.get("paper_sub_id") or "").strip()
                if not paper_sub_id:
                    raise ValueError("缺少源模拟跟单 ID (paper_sub_id)")
                created = self.server.live_engine.promote_from_paper(paper_sub_id, body)
                self._send_json(created, status=HTTPStatus.CREATED)
            except (ValueError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/live/emergency-stop":
            reason = str(body.get("reason") or "用户触发全局一键紧急止停（Kill Switch）").strip()
            res = self.server.live_engine.emergency_stop_all(reason=reason)
            self._send_json(res, status=HTTPStatus.OK)
            return

        if path == "/api/live/account/refresh":
            snap = self.server.live_engine.refresh_account_snapshot_now()
            self._send_json(snap, status=HTTPStatus.OK)
            return

        if path == "/api/live/subscriptions":
            try:
                created = self.server.live_engine.enroll_live_trader(body)
                self._send_json(created, status=HTTPStatus.CREATED)
            except (ValueError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path.startswith("/api/live/subscriptions/"):
            rest = path.removeprefix("/api/live/subscriptions/").strip("/")
            parts = rest.split("/")
            try:
                if len(parts) == 2:
                    live_sub_id, action = parts[0], parts[1]
                    if action == "sync":
                        res = self.server.live_engine.sync_subscription(live_sub_id)
                        self._send_json(res, status=HTTPStatus.OK)
                        return
                    if action == "review":
                        res = self.server.live_engine.run_ai_review(
                            live_sub_id,
                            trigger_type="manual",
                            use_deepseek=bool(body.get("use_deepseek", True)),
                            sync_before_review=bool(body.get("sync_before_review", False)),
                        )
                        self._send_json(res, status=HTTPStatus.OK)
                        return
                    if action == "params":
                        updated = self.server.live_engine.update_params(live_sub_id, body)
                        self._send_json(updated, status=HTTPStatus.OK)
                        return
                if len(parts) == 4 and parts[1] == "reviews" and parts[3] == "apply":
                    live_sub_id = parts[0]
                    review_id = int(parts[2])
                    updated = self.server.live_engine.apply_review_decision(live_sub_id, review_id)
                    self._send_json(updated, status=HTTPStatus.OK)
                    return
            except (ValueError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path == "/api/chat/sessions":
            session = self.server.chat_agent.create_session(title=str(body.get("title") or "新调研对话"))
            self._send_json(session, status=HTTPStatus.CREATED)
            return

        if path == "/api/chat/actions/execute":
            try:
                proposal = body.get("proposal") if isinstance(body.get("proposal"), dict) else body
                res = self.server.chat_agent.execute_confirmed_action(proposal)
                self._send_json(res, status=HTTPStatus.OK)
            except (ValueError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
            return

        if path.startswith("/api/chat/sessions/"):
            rest = path.removeprefix("/api/chat/sessions/").strip("/")
            parts = rest.split("/")
            try:
                if len(parts) == 2:
                    session_id, action = parts[0], parts[1]
                    if action == "stream":
                        self._stream_chat_sse(
                            session_id,
                            message=str(body.get("message") or ""),
                            use_deepseek=bool(body.get("use_deepseek", True)),
                            route_mode=str(body.get("route_mode") or "auto"),
                        )
                        return
                    if action == "messages":
                        res = self.server.chat_agent.send_message(
                            session_id=session_id,
                            user_message=str(body.get("message") or ""),
                            use_deepseek=bool(body.get("use_deepseek", True)),
                            route_mode=str(body.get("route_mode") or "auto"),
                        )
                        self._send_json(res, status=HTTPStatus.OK)
                        return
                    if action == "delete":
                        self.server.store.delete_chat_session(session_id)
                        self._send_json({"deleted": True, "session_id": session_id}, status=HTTPStatus.OK)
                        return
            except (ValueError, RuntimeError) as exc:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return

        if path == "/api/memories":
            key = str(body.get("key") or "").strip()
            value = str(body.get("value") or "").strip()
            category = str(body.get("category") or "preference").strip()
            if not key or not value:
                self._send_json({"error": "key 和 value 不能为空"}, status=HTTPStatus.BAD_REQUEST)
                return
            saved = self.server.store.upsert_user_memory(
                category=category, mem_key=key, mem_value=value, source="user"
            )
            self._send_json(saved, status=HTTPStatus.CREATED)
            return

        if path.startswith("/api/memories/"):
            rest = path.removeprefix("/api/memories/").strip("/")
            parts = rest.split("/")
            if len(parts) == 2 and parts[1] == "delete":
                try:
                    mem_id = int(parts[0])
                except ValueError:
                    self._send_json({"error": "Invalid memory id"}, status=HTTPStatus.BAD_REQUEST)
                    return
                self.server.store.delete_user_memory(mem_id)
                self._send_json({"deleted": True, "id": mem_id}, status=HTTPStatus.OK)
                return

        if path == "/api/harness/benchmark":
            limit = int(body.get("limit") or 20)
            bench = self.server.chat_agent.recorder.run_benchmark(limit=limit)
            self._send_json(bench, status=HTTPStatus.OK)
            return

        if path.startswith("/api/harness/runs/"):
            rest = path.removeprefix("/api/harness/runs/").strip("/")
            parts = rest.split("/")
            if len(parts) == 2 and parts[1] == "replay":
                run_id = parts[0]
                tier_raw = str(body.get("tier") or "L0_READ_ONLY").upper()
                tier_map = {
                    "L0_READ_ONLY": ToolRiskTier.L0_READ_ONLY,
                    "L1_MEMORY_WRITE": ToolRiskTier.L1_MEMORY_WRITE,
                    "L2_ACTION_PROPOSAL": ToolRiskTier.L2_ACTION_PROPOSAL,
                }
                tier = tier_map.get(tier_raw, ToolRiskTier.L0_READ_ONLY)
                try:
                    rep = self.server.chat_agent.recorder.replay_run(run_id, max_allowed_tier=tier)
                    self._send_json(rep, status=HTTPStatus.OK)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
                return

        self._send_json({"error": f"Unknown endpoint: {path}"}, status=HTTPStatus.NOT_FOUND)


def create_web_server(
    *,
    config: AppConfig,
    host: str = "127.0.0.1",
    port: int = 8765,
    store: SQLiteStore | None = None,
    start_scheduler: bool = True,
) -> AgentHTTPServer:
    """创建并装配完整的 Web 研究台服务器（含 SQLite、后台 TaskManager 与 4h 模拟跟单复盘调度器）。

    Args:
        config: 全局应用配置。
        host: 绑定主机地址，默认 `127.0.0.1`。
        port: 监听端口，默认 `8765`。
        store: 可选传入已初始化的 `SQLiteStore`（便于测试复用）。
        start_scheduler: 是否在创建服务器时自动启动每 4 小时 AI 复盘守护线程。

    Returns:
        就绪状态的 `AgentHTTPServer` 实例。
    """
    db = store or SQLiteStore(config.db_path)
    manager = TaskManager(config=config, store=db)
    copy_engine = CopyTradingEngine(config=config, store=db)
    live_engine = LiveCopyTradingEngine(config=config, store=db)
    copy_scheduler = CopyReviewScheduler(
        engine=copy_engine,
        live_engine=live_engine,
        poll_interval_seconds=30.0,
        use_deepseek=True,
    )
    chat_agent = ResearchChatAgent(config=config, store=db, copy_engine=copy_engine)
    if start_scheduler:
        copy_scheduler.start()
        live_engine.start_account_cache_refresher()
        manager.recover_interrupted_tasks()
    return AgentHTTPServer(
        (host, port),
        config=config,
        store=db,
        task_manager=manager,
        copy_engine=copy_engine,
        live_engine=live_engine,
        copy_scheduler=copy_scheduler,
        chat_agent=chat_agent,
    )
