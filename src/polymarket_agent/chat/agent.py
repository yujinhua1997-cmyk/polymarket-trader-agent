"""V3 前沿全栈多轮 ReAct Agent：KV-Cache 前缀优化、自适应模型路由、Skills、Hooks、Subagent 与 Generative UI SSE。"""

from __future__ import annotations

import json
import threading
import time
import uuid
from typing import Any, Iterator

from polymarket_agent.chat.hooks import HookManager
from polymarket_agent.chat.router import ModelRouter
from polymarket_agent.chat.skills import SkillRegistry
from polymarket_agent.chat.tools import (
    CHAT_TOOL_DEFINITIONS,
    ChatToolRegistry,
    serialize_tool_result,
)
from polymarket_agent.clients.deepseek import DeepSeekAPIError, DeepSeekClient
from polymarket_agent.config import AppConfig
from polymarket_agent.copy_trading.engine import CopyTradingEngine
from polymarket_agent.harness.budget import BudgetAndLoopGuard, HarnessBudgetConfig
from polymarket_agent.harness.permissions import PermissionGateway, ToolRiskTier
from polymarket_agent.harness.recorder import FlightRecorder
from polymarket_agent.harness.verifier import RuntimeVerifier
from polymarket_agent.prompts.loader import load_prompt_template
from polymarket_agent.storage.sqlite_store import SQLiteStore


class ResearchChatAgent:
    """整合 V2/V3 全部前沿 Agent 技术的 Polymarket 多轮调研与受控操盘对话引擎。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: SQLiteStore,
        copy_engine: CopyTradingEngine,
        max_steps: int = 6,
        compact_msg_threshold: int = 14,
        compact_char_threshold: int = 12000,
        keep_recent_messages: int = 6,
        budget_config: HarnessBudgetConfig | None = None,
        max_allowed_tier: ToolRiskTier = ToolRiskTier.L2_ACTION_PROPOSAL,
    ) -> None:
        """初始化 V3 多轮对话 Agent，装配 Skills、Hooks、ModelRouter、Subagent 与完整 Harness 控制底座。

        Args:
            config: 全局应用配置。
            store: SQLite 持久化仓库。
            copy_engine: 智能模拟跟单引擎实例。
            max_steps: 单轮 ReAct 循环最大工具调用步数安全阀。
            compact_msg_threshold: 触发上下文滚动摘要的消息条数阈值。
            compact_char_threshold: 触发上下文滚动摘要的总字符数阈值。
            keep_recent_messages: 压缩后保留在滑动窗口内的最近消息条数。
            budget_config: 可选 Harness 预算与死循环熔断配置。
            max_allowed_tier: 可选声明式工具权限上限，默认 `L2_ACTION_PROPOSAL`。
        """
        self.config = config
        self.store = store
        self.copy_engine = copy_engine
        self.skills = SkillRegistry(config.prompts_dir.parent / "skills")
        self.hooks = HookManager()
        self.router = ModelRouter(fast_model=config.deepseek_model, reasoning_model="deepseek-reasoner")
        self.budget_config = budget_config or HarnessBudgetConfig(max_steps=max(1, max_steps))
        self.permissions = PermissionGateway(max_allowed_tier=max_allowed_tier)
        self.verifier = RuntimeVerifier()
        self.recorder = FlightRecorder(store=store)
        self.tools = ChatToolRegistry(
            store=store,
            copy_engine=copy_engine,
            config=config,
            skills=self.skills,
        )
        self.max_steps = self.budget_config.max_steps
        self.compact_msg_threshold = compact_msg_threshold
        self.compact_char_threshold = compact_char_threshold
        self.keep_recent_messages = keep_recent_messages
        self._locks_guard = threading.Lock()
        self._session_locks: dict[str, threading.Lock] = {}

    def _get_session_lock(self, session_id: str) -> threading.Lock:
        """获取或创建指定 `session_id` 专属互斥锁，保证同会话消息与 tool_call 严格有序。"""
        with self._locks_guard:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = threading.Lock()
                self._session_locks[session_id] = lock
            return lock

    def create_session(self, title: str = "新调研对话") -> dict[str, Any]:
        """创建并返回一个新的持久化对话会话。"""
        session_id = f"sess_{uuid.uuid4().hex[:10]}"
        return self.store.create_chat_session(session_id=session_id, title=title.strip() or "新调研对话")

    def _build_static_system_prompt(self) -> str:
        """构造严格静态的 System Prompt（仅含核心规范 + 一句话 Skills 索引），最大化 KV-Cache 前缀命中。"""
        tpl = load_prompt_template(self.config.prompts_dir, "chat_analyst", "v1")
        skills_idx = self.skills.format_compact_index()
        return tpl.system_prompt.replace("{{skills_index_text}}", skills_idx)

    def _format_dynamic_memory_context(self, session: dict[str, Any], user_query: str) -> tuple[str, list[dict[str, Any]]]:
        """通过 FTS5 + 中文混合检索召回与当前问题最相关的三层记忆，并与会话滚动摘要拼装为动态上下文块。

        Args:
            session: 当前会话字典。
            user_query: 用户最新一条提问。

        Returns:
            `(context_block_text, recalled_hits)` 二元组。
        """
        recalled = self.store.search_memories_hybrid(user_query, limit=6)
        parts: list[str] = []
        if recalled:
            lines = [f"- ({h['layer']}) {h['body']}" for h in recalled]
            parts.append("【按相关性召回的三层长期记忆（Semantic / Episodic / Procedural）】\n" + "\n".join(lines))
        summary = (session.get("summary") or "").strip()
        if summary:
            parts.append(f"【本会话早期对话滚动摘要】\n{summary}")
        return "\n\n".join(parts), recalled

    def _compact_context_if_needed(self, session: dict[str, Any], *, use_deepseek: bool) -> tuple[dict[str, Any], bool]:
        """检查未压缩窗口是否超过预算，超限时将早期对话滚动压缩至 `session.summary`。"""
        session_id = session["session_id"]
        compacted_before = int(session.get("compacted_before_id") or 0)
        window_msgs = self.store.list_chat_messages(session_id, after_id=compacted_before, limit=200)
        total_chars = sum(len(m.get("content") or "") for m in window_msgs)

        if len(window_msgs) <= self.compact_msg_threshold and total_chars <= self.compact_char_threshold:
            return session, False

        split_idx = max(1, len(window_msgs) - self.keep_recent_messages)
        while split_idx < len(window_msgs) - 1 and window_msgs[split_idx]["role"] != "user":
            split_idx += 1
        if split_idx <= 0 or split_idx >= len(window_msgs):
            return session, False

        to_compact = window_msgs[:split_idx]
        new_watermark = int(to_compact[-1]["id"])
        transcript_lines = [
            f"{m['role']}: {m['content'][:400]}"
            for m in to_compact
            if m["role"] in ("user", "assistant") and (m.get("content") or "").strip()
        ]
        transcript = "\n".join(transcript_lines)
        prev_summary = (session.get("summary") or "").strip()

        new_summary = ""
        can_ds = use_deepseek and bool(
            self.config.deepseek_api_key and not self.config.deepseek_api_key.startswith("sk-your-")
        )
        if can_ds and transcript:
            try:
                client = DeepSeekClient(
                    api_key=self.config.deepseek_api_key,
                    base_url=self.config.deepseek_base_url,
                    model=self.config.deepseek_model,
                    store=self.store,
                )
                msg, _ = client.chat_with_tools(
                    messages=[
                        {
                            "role": "system",
                            "content": "你是对话上下文压缩助手。请将已有摘要与新增早期对话合并为 180 字以内的中文要点摘要，保留交易员名称、核心数字结论与用户决策。",
                        },
                        {
                            "role": "user",
                            "content": f"【已有摘要】\n{prev_summary or '无'}\n\n【待压缩早期对话】\n{transcript}",
                        },
                    ],
                    tools=None,
                    trace_type="context_compaction",
                    prompt_version="v1",
                    temperature=0.1,
                )
                new_summary = str(msg.get("content") or "").strip()
            except DeepSeekAPIError:
                new_summary = ""

        if not new_summary:
            snippet = " | ".join(transcript_lines[-6:])[:500]
            new_summary = f"{prev_summary}\n{snippet}".strip()[-700:]

        updated = (
            self.store.update_chat_session(
                session_id,
                summary=new_summary,
                compacted_before_id=new_watermark,
            )
            or session
        )
        return updated, True

    def _build_api_messages(
        self, session: dict[str, Any], *, dynamic_context: str = ""
    ) -> list[dict[str, Any]]:
        """采用 KV-Cache 友好布局组装 API 消息：静态 System 锁定首位，动态记忆附在最新一轮附近。"""
        api_msgs: list[dict[str, Any]] = [
            {"role": "system", "content": self._build_static_system_prompt()}
        ]
        window_msgs = self.store.list_chat_messages(
            session["session_id"],
            after_id=int(session.get("compacted_before_id") or 0),
            limit=120,
        )
        # 找到最后一条 user 消息的位置，把动态召回的记忆/摘要插在它正上方以保持历史前缀稳定
        last_user_idx = -1
        for idx, m in enumerate(window_msgs):
            if m["role"] == "user":
                last_user_idx = idx

        for idx, m in enumerate(window_msgs):
            if idx == last_user_idx and dynamic_context:
                api_msgs.append({"role": "system", "content": dynamic_context})
            role = m["role"]
            if role == "user":
                api_msgs.append({"role": "user", "content": m["content"]})
            elif role == "assistant":
                entry: dict[str, Any] = {"role": "assistant", "content": m["content"] or ""}
                if m.get("tool_calls"):
                    entry["tool_calls"] = m["tool_calls"]
                api_msgs.append(entry)
            elif role == "tool":
                api_msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": m["tool_call_id"],
                        "name": m["tool_name"],
                        "content": m["content"],
                    }
                )
        return api_msgs

    @staticmethod
    def _extract_ui_widget(tool_name: str, tool_result: dict[str, Any]) -> dict[str, Any] | None:
        """根据工具返回值自动生成 Generative UI 结构化卡片/图表组件（AG-UI 思路）。

        Args:
            tool_name: 刚执行完的工具名称。
            tool_result: 工具返回的原始字典。

        Returns:
            前端可直接渲染的组件描述字典，不需要组件时返回 `None`。
        """
        if tool_name == "propose_copy_action" and tool_result.get("requires_human_confirmation"):
            return {
                "widget_type": "action_confirm_card",
                "title": "受控模拟盘操盘确认（Hooks 门禁保护）",
                "proposal": tool_result["proposal"],
            }
        if tool_name == "search_traders" and len(tool_result.get("traders") or []) >= 2:
            items = [
                {
                    "label": t["display_name"],
                    "score": float(t.get("copyability_score") or 0),
                    "tag": t.get("tag", ""),
                    "delayed_pnl": float(t.get("delayed_total_pnl_usd") or 0),
                    "retention": float(t.get("delay_retention_ratio") or 0),
                }
                for t in (tool_result.get("traders") or [])[:6]
            ]
            return {
                "widget_type": "trader_score_chart",
                "title": "候选交易员可跟单评分对比图",
                "items": items,
            }
        if tool_name == "get_copy_portfolio" and (tool_result.get("subscriptions") or []):
            return {
                "widget_type": "copy_portfolio_chart",
                "title": "当前智能模拟跟单组合净值与盈亏分布",
                "summary": tool_result.get("summary") or {},
                "items": (tool_result.get("subscriptions") or [])[:8],
            }
        return None

    def execute_confirmed_action(self, proposal: dict[str, Any]) -> dict[str, Any]:
        """在用户于前端 Generative UI 确认卡点击「确认执行」后，安全落地对应的模拟跟单动作。

        Args:
            proposal: 经 `propose_copy_action` 生成并由用户确认的提案字典。

        Returns:
            执行结果字典（含动作类型、生效后的订阅对象与提示信息）。
        """
        action_type = str(proposal.get("action_type") or "").lower().strip()
        sub_id = str(proposal.get("sub_id") or "").strip()
        address = str(proposal.get("address") or "").strip()
        display_name = str(proposal.get("display_name") or proposal.get("target_trader") or "").strip()
        params = proposal.get("params") if isinstance(proposal.get("params"), dict) else {}
        reason = str(proposal.get("reason") or "用户在对话确认卡中手动确认执行")

        if action_type == "enroll":
            if not address:
                resolved, name = self.tools._resolve_address(display_name)
                if not resolved:
                    raise ValueError(f"无法解析目标钱包地址：{display_name}")
                address = resolved
                display_name = name or display_name
            enroll_payload = {
                "address": address,
                "display_name": display_name,
                "allocation_usd": float(params.get("allocation_usd", 500.0)),
                "max_position_pct": float(params.get("max_position_pct", 5.0)),
                "max_delay_seconds": int(params.get("max_delay_seconds", 60)),
                "max_slippage_cents": float(params.get("max_slippage_cents", 0.025)),
                "stop_loss_pct": float(params.get("stop_loss_pct", 0.30)),
                "max_drawdown_stop_pct": float(params.get("max_drawdown_stop_pct", 0.15)),
                "avoid_categories": params.get("avoid_categories") or [],
                "review_interval_hours": float(params.get("review_interval_hours", 4.0)),
                "auto_apply_ai": bool(params.get("auto_apply_ai", True)),
                "initial_sync": True,
            }
            created = self.copy_engine.enroll_trader(enroll_payload)
            return {"ok": True, "action_type": action_type, "message": f"已将 {display_name} 加入智能模拟跟单池！", "subscription": created}

        if not sub_id:
            for s in self.store.list_copy_subscriptions():
                if display_name.lower() in s["display_name"].lower() or (address and address.lower() == s["address"].lower()):
                    sub_id = s["sub_id"]
                    break
        if not sub_id:
            raise ValueError(f"未找到目标模拟跟单账户：{display_name}")

        if action_type == "pause":
            updated = self.copy_engine.update_params(sub_id, {"status": "paused", "stop_reason": reason})
            return {"ok": True, "action_type": action_type, "message": f"已暂停 {updated['display_name']} 的模拟跟单。", "subscription": updated}
        if action_type == "start":
            updated = self.copy_engine.update_params(sub_id, {"status": "active", "stop_reason": ""})
            return {"ok": True, "action_type": action_type, "message": f"已启动 {updated['display_name']} 的模拟跟单。", "subscription": updated}
        if action_type == "stop":
            updated = self.copy_engine.update_params(sub_id, {"status": "stopped", "stop_reason": reason})
            return {"ok": True, "action_type": action_type, "message": f"已停止 {updated['display_name']} 的模拟跟单。", "subscription": updated}
        if action_type == "update_params":
            updated = self.copy_engine.update_params(sub_id, params)
            return {"ok": True, "action_type": action_type, "message": f"已更新 {updated['display_name']} 的模拟跟单参数。", "subscription": updated}

        raise ValueError(f"不支持的操作类型: {action_type}")

    def _run_tool_with_hooks(self, tool_name: str, parsed_args: dict[str, Any], step: int) -> tuple[dict[str, Any], str, dict[str, Any]]:
        """在 Pre-tool 与 Post-tool Hooks 保护下执行单个工具，返回原始结果、安全字符串与审计轨迹。"""
        t0 = time.monotonic()
        decision = self.hooks.run_pre_tool(tool_name, parsed_args)
        if not decision.allowed:
            blocked_res = {"error": decision.reason, "blocked_by_hook": True}
            safe_text = json.dumps(blocked_res, ensure_ascii=False)
            trace = {
                "step": step,
                "tool": tool_name,
                "arguments": parsed_args,
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "hook_tags": decision.audit_tags,
                "blocked": True,
                "result_preview": safe_text[:320],
            }
            return blocked_res, safe_text, trace

        raw_res = self.tools.execute(tool_name, decision.sanitized_args)
        safe_text, post_tags = self.hooks.run_post_tool(tool_name, raw_res)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        trace = {
            "step": step,
            "tool": tool_name,
            "arguments": decision.sanitized_args,
            "latency_ms": elapsed_ms,
            "hook_tags": decision.audit_tags + post_tags,
            "blocked": False,
            "result_preview": safe_text[:320],
        }
        return raw_res, safe_text, trace

    def _offline_fallback_reply(self, user_message: str) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
        """无 DeepSeek Key 或离线测试时的轻量规则路由，完整走通 Hooks、记忆、Skills 与 Generative UI。"""
        text = user_message.strip()
        traces: list[dict[str, Any]] = []
        widgets: list[dict[str, Any]] = []

        if "记住" in text or "偏好" in text or "拉黑" in text:
            args = {"category": "preference", "key": f"note_{int(time.time())}", "value": text}
            raw_res, _, tr = self._run_tool_with_hooks("save_user_memory", args, step=1)
            traces.append(tr)
            if raw_res.get("blocked_by_hook"):
                return raw_res["error"], traces, widgets
            return f"已为你写入长期记忆：`{text}`（后续新会话会通过 FTS5 按相关性自动召回）。", traces, widgets

        if "模拟" in text or "跟单" in text or "净值" in text or "复盘" in text:
            raw_res, _, tr = self._run_tool_with_hooks("get_copy_portfolio", {}, step=1)
            traces.append(tr)
            w = self._extract_ui_widget("get_copy_portfolio", raw_res)
            if w:
                widgets.append(w)
            s = raw_res.get("summary") or {}
            lines = [
                f"当前智能模拟跟单共有 **{s.get('total_subscriptions', 0)}** 个账户（活跃 {s.get('active_count', 0)} 个），总分配 `${s.get('total_allocation_usd', 0):,.2f}`，当前总净值 `${s.get('total_equity_usd', 0):,.2f}`，累计盈亏 `${s.get('total_pnl_usd', 0):,.2f}`。",
            ]
            for sub in (raw_res.get("subscriptions") or [])[:5]:
                lines.append(
                    f"- **{sub['display_name']}** (`{sub['status']}`)：净值 `${sub['equity_usd']:,.2f}`，盈亏 `${sub['pnl_usd']:,.2f}`，订单 {sub['orders_count']} 笔"
                )
            return "\n".join(lines), traces, widgets

        raw_res, _, tr = self._run_tool_with_hooks("search_traders", {"min_score": 60, "limit": 6}, step=1)
        traces.append(tr)
        w = self._extract_ui_widget("search_traders", raw_res)
        if w:
            widgets.append(w)
        traders = raw_res.get("traders") or []
        if not traders:
            return "本地尚未查到已分析的高分交易员，请先运行「批量海选」或「单地址体检」。", traces, widgets
        lines = [f"从本地档案中检索到 **{len(traders)}** 位评分 >= 60 的交易员："]
        for t in traders:
            lines.append(
                f"- **{t['display_name']}**：可跟单分 `{t['copyability_score']}` | 标签 `{t['tag']}` | 胜率 `{float(t['win_rate'] or 0):.0%}` | 延迟收益 `${float(t['delayed_total_pnl_usd'] or 0):,.2f}`"
            )
        return "\n".join(lines), traces, widgets

    def stream_send_message(
        self,
        *,
        session_id: str,
        user_message: str,
        use_deepseek: bool = True,
        route_mode: str = "auto",
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        """流式执行 V3 对话主循环，按 SSE 细粒度实时推送路由、记忆召回、工具、思考链、文本与 GenUI 卡片。

        Args:
            session_id: 目标会话 ID。
            user_message: 用户提问文本。
            use_deepseek: 是否调用真实 DeepSeek 流式接口。
            route_mode: 模型路由策略（`auto` / `chat` / `reasoner`）。

        Yields:
            `(event_name, payload_dict)` 二元组，供 HTTP SSE 端点直接推送给浏览器。
        """
        clean_msg = (user_message or "").strip()
        if not clean_msg:
            raise ValueError("消息内容不能为空")

        session = self.store.get_chat_session(session_id)
        if not session:
            raise ValueError(f"会话不存在: {session_id}")

        lock = self._get_session_lock(session_id)
        with lock:
            existing = self.store.list_chat_messages(session_id, limit=2)
            if not existing and session["title"] in ("新调研对话", ""):
                session = self.store.update_chat_session(session_id, title=clean_msg[:26]) or session

            self.store.append_chat_message(session_id=session_id, role="user", content=clean_msg)
            session, did_compact = self._compact_context_if_needed(session, use_deepseek=use_deepseek)

            route = self.router.select(clean_msg, mode=route_mode)
            yield "route_selected", {"model": route.model, "mode": route.mode, "reason": route.reason}

            dynamic_ctx, recalled_hits = self._format_dynamic_memory_context(session, clean_msg)
            if recalled_hits:
                yield "memory_recalled", {"count": len(recalled_hits), "hits": recalled_hits}

            can_ds = use_deepseek and bool(
                self.config.deepseek_api_key and not self.config.deepseek_api_key.startswith("sk-your-")
            )
            tool_traces: list[dict[str, Any]] = []
            raw_tool_outputs: list[str] = []
            ui_widgets: list[dict[str, Any]] = []
            reasoning_chunks: list[str] = []
            guard = BudgetAndLoopGuard(self.budget_config)
            run_id = self.recorder.new_run_id()
            harness_status = "ok"
            permission_blocks = 0
            verifier_retries = 0
            grounded_ok = True
            verifier_issues: list[str] = []

            total_usage = {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "cache_hit_tokens": 0,
                "cache_miss_tokens": 0,
            }
            model_used = "offline-rule-agent"
            final_text = ""

            if can_ds:
                client = DeepSeekClient(
                    api_key=self.config.deepseek_api_key,
                    base_url=self.config.deepseek_base_url,
                    model=self.config.deepseek_model,
                    store=self.store,
                )
                model_used = route.model
                try:
                    for step in range(self.max_steps + 1):
                        budget_ok, halt_reason = guard.check_budget_before_step(step + 1)
                        if not budget_ok:
                            harness_status = "budget_halted"
                            yield "harness_guard", {"type": "budget_halted", "reason": halt_reason}
                            final_text = f"【Harness 预算保护熔断】{halt_reason}"
                            yield "token_delta", {"delta": final_text}
                            break

                        api_messages = self._build_api_messages(session, dynamic_context=dynamic_ctx)
                        step_model = route.model
                        step_msg: dict[str, Any] = {}
                        step_usage: dict[str, int] = {}

                        try:
                            for ev_name, ev_data in client.stream_chat_with_tools(
                                messages=api_messages,
                                tools=CHAT_TOOL_DEFINITIONS,
                                trace_type="chat_react_stream",
                                prompt_version="v2-cache-friendly",
                                temperature=0.2,
                                model_override=step_model,
                            ):
                                if ev_name == "reasoning_delta":
                                    reasoning_chunks.append(ev_data)
                                    yield "reasoning_delta", {"delta": ev_data}
                                elif ev_name == "token_delta":
                                    yield "token_delta", {"delta": ev_data}
                                elif ev_name == "message_done":
                                    step_msg = ev_data["message"]
                                    step_usage = ev_data["usage"]
                        except DeepSeekAPIError:
                            if step_model != self.config.deepseek_model:
                                model_used = self.config.deepseek_model
                                yield "route_selected", {
                                    "model": model_used,
                                    "mode": "fast",
                                    "reason": "推理模型工具调用回退至 deepseek-chat",
                                }
                                for ev_name, ev_data in client.stream_chat_with_tools(
                                    messages=api_messages,
                                    tools=CHAT_TOOL_DEFINITIONS,
                                    trace_type="chat_react_stream",
                                    prompt_version="v2-cache-friendly",
                                    temperature=0.2,
                                    model_override=model_used,
                                ):
                                    if ev_name == "token_delta":
                                        yield "token_delta", {"delta": ev_data}
                                    elif ev_name == "message_done":
                                        step_msg = ev_data["message"]
                                        step_usage = ev_data["usage"]
                            else:
                                raise

                        for k in total_usage:
                            total_usage[k] += int(step_usage.get(k, 0))
                        guard.record_llm_usage(model_used, step_usage)

                        raw_tool_calls = step_msg.get("tool_calls") or []
                        content = str(step_msg.get("content") or "").strip()

                        if raw_tool_calls:
                            self.store.append_chat_message(
                                session_id=session_id,
                                role="assistant",
                                content=content,
                                tool_calls=raw_tool_calls,
                            )
                            halted_by_loop = False
                            for tc in raw_tool_calls:
                                tc_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}")
                                fn = tc.get("function") or {}
                                fn_name = str(fn.get("name") or "")
                                raw_args = fn.get("arguments") or "{}"
                                try:
                                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                                except json.JSONDecodeError:
                                    parsed_args = {}

                                yield "tool_start", {"step": step + 1, "tool": fn_name, "arguments": parsed_args}

                                # 1) Harness 声明式权限分级校验
                                perm_res = self.permissions.check(fn_name)
                                if not perm_res.allowed:
                                    permission_blocks += 1
                                    blocked_obj = {"error": perm_res.reason, "blocked_by_permission": True}
                                    safe_text = json.dumps(blocked_obj, ensure_ascii=False)
                                    tr = {
                                        "step": step + 1,
                                        "tool": fn_name,
                                        "arguments": parsed_args,
                                        "latency_ms": 0,
                                        "hook_tags": [f"perm_blocked:{perm_res.tier.name}"],
                                        "blocked": True,
                                        "result_preview": safe_text[:320],
                                    }
                                    raw_res = blocked_obj
                                    yield "harness_guard", {"type": "permission_blocked", "reason": perm_res.reason}
                                else:
                                    # 2) Harness Doom-Loop 重复调用检测
                                    loop_ok, loop_reason = guard.inspect_tool_call(fn_name, parsed_args)
                                    if not loop_ok:
                                        blocked_obj = {"error": loop_reason, "blocked_by_doom_loop": True}
                                        safe_text = json.dumps(blocked_obj, ensure_ascii=False)
                                        tr = {
                                            "step": step + 1,
                                            "tool": fn_name,
                                            "arguments": parsed_args,
                                            "latency_ms": 0,
                                            "hook_tags": ["doom_loop_blocked"],
                                            "blocked": True,
                                            "result_preview": safe_text[:320],
                                        }
                                        raw_res = blocked_obj
                                        yield "harness_guard", {"type": "doom_loop_nudge", "reason": loop_reason}
                                    else:
                                        raw_res, safe_text, tr = self._run_tool_with_hooks(fn_name, parsed_args, step=step + 1)

                                tool_traces.append(tr)
                                raw_tool_outputs.append(safe_text)

                                self.store.append_chat_message(
                                    session_id=session_id,
                                    role="tool",
                                    content=safe_text,
                                    tool_call_id=tc_id,
                                    tool_name=fn_name,
                                )
                                yield "tool_end", tr

                                had_err = bool(tr.get("blocked") or (isinstance(raw_res, dict) and raw_res.get("error")))
                                cont_ok, err_halt = guard.record_tool_outcome(had_error=had_err)
                                if not cont_ok:
                                    harness_status = "doom_loop_halted"
                                    halted_by_loop = True
                                    yield "harness_guard", {"type": "doom_loop_halted", "reason": err_halt}
                                    final_text = f"【Harness 死循环熔断】{err_halt}"
                                    yield "token_delta", {"delta": final_text}
                                    break

                                widget = self._extract_ui_widget(fn_name, raw_res)
                                if widget:
                                    ui_widgets.append(widget)
                                    yield "ui_widget", widget

                            if halted_by_loop:
                                break
                            continue

                        final_text = content or "已完成查询。"

                        # 3) Harness RuntimeVerifier 零幻觉自检与自动重写闭环
                        ver = self.verifier.verify(reply_text=final_text, tool_outputs=raw_tool_outputs)
                        grounded_ok = ver.passed
                        verifier_issues = list(ver.issues)
                        yield "verifier_check", {
                            "passed": ver.passed,
                            "issues": ver.issues,
                            "retry": verifier_retries,
                        }
                        if not ver.passed and verifier_retries < self.budget_config.max_verifier_retries:
                            verifier_retries += 1
                            harness_status = "verifier_corrected"
                            yield "harness_guard", {
                                "type": "verifier_retry",
                                "reason": f"RuntimeVerifier 检出问题（{'；'.join(ver.issues)}），触发自动纠偏重写...",
                            }
                            retry_msgs = api_messages + [
                                {"role": "assistant", "content": final_text},
                                {"role": "user", "content": ver.critique_prompt},
                            ]
                            retry_msg, retry_usage = client.chat_with_tools(
                                messages=retry_msgs,
                                tools=None,
                                trace_type="harness_verifier_retry",
                                prompt_version="v2-cache-friendly",
                                temperature=0.1,
                                model_override=self.config.deepseek_model,
                            )
                            for k in total_usage:
                                total_usage[k] += int(retry_usage.get(k, 0))
                            guard.record_llm_usage(self.config.deepseek_model, retry_usage)
                            corrected_text = str(retry_msg.get("content") or "").strip()
                            if corrected_text:
                                final_text = corrected_text
                                ver2 = self.verifier.verify(reply_text=final_text, tool_outputs=raw_tool_outputs)
                                grounded_ok = ver2.passed
                                verifier_issues = list(ver2.issues)
                                yield "verifier_check", {
                                    "passed": ver2.passed,
                                    "issues": ver2.issues,
                                    "retry": verifier_retries,
                                }
                                yield "token_delta", {"delta": f"\n\n---\n【Harness 自动纠偏后结论】\n{final_text}"}
                        break
                except DeepSeekAPIError as exc:
                    harness_status = "error_fallback"
                    final_text, tool_traces, ui_widgets = self._offline_fallback_reply(clean_msg)
                    raw_tool_outputs = [t.get("result_preview", "") for t in tool_traces]
                    final_text = f"（DeepSeek 暂不可用，已降级为本地查库模式：{exc}）\n\n{final_text}"
                    model_used = "offline-fallback"
                    for w in ui_widgets:
                        yield "ui_widget", w
                    yield "token_delta", {"delta": final_text}
            else:
                guard.steps_used = 1
                final_text, tool_traces, ui_widgets = self._offline_fallback_reply(clean_msg)
                raw_tool_outputs = [t.get("result_preview", "") for t in tool_traces]
                ver = self.verifier.verify(reply_text=final_text, tool_outputs=raw_tool_outputs)
                grounded_ok = ver.passed
                verifier_issues = list(ver.issues)
                for tr in tool_traces:
                    yield "tool_end", tr
                for w in ui_widgets:
                    yield "ui_widget", w
                yield "verifier_check", {"passed": ver.passed, "issues": ver.issues, "retry": 0}
                yield "token_delta", {"delta": final_text}

            prompt_tok = max(1, total_usage["prompt_tokens"])
            cache_hit_rate = round(total_usage["cache_hit_tokens"] / prompt_tok, 4) if total_usage["prompt_tokens"] > 0 else 0.0
            reasoning_text = "".join(reasoning_chunks)
            elapsed_ms = guard.elapsed_ms()

            # 4) Harness FlightRecorder 黑匣子录屏落库（SQLite + JSONL）
            harness_meta = {
                "run_id": run_id,
                "status": harness_status,
                "steps_used": guard.steps_used,
                "doom_loop_triggers": guard.doom_loop_triggers,
                "permission_blocks": permission_blocks,
                "verifier_retries": verifier_retries,
                "grounded_ok": grounded_ok,
                "verifier_issues": verifier_issues,
                "estimated_cost_usd": guard.estimated_cost_usd,
                "elapsed_ms": elapsed_ms,
            }
            self.recorder.save_run(
                {
                    "run_id": run_id,
                    "session_id": session_id,
                    "user_message": clean_msg,
                    "model": model_used,
                    "status": harness_status,
                    "steps_used": guard.steps_used,
                    "tool_calls_count": len(tool_traces),
                    "doom_loop_triggers": guard.doom_loop_triggers,
                    "permission_blocks": permission_blocks,
                    "verifier_retries": verifier_retries,
                    "grounded_ok": grounded_ok,
                    "prompt_tokens": total_usage["prompt_tokens"],
                    "completion_tokens": total_usage["completion_tokens"],
                    "cache_hit_tokens": total_usage["cache_hit_tokens"],
                    "estimated_cost_usd": guard.estimated_cost_usd,
                    "elapsed_ms": elapsed_ms,
                    "tape": {
                        "route": {"model": route.model, "mode": route.mode, "reason": route.reason},
                        "recalled_memories": recalled_hits,
                        "tool_traces": tool_traces,
                        "tool_outputs": raw_tool_outputs,
                        "ui_widgets": ui_widgets,
                        "verifier_issues": verifier_issues,
                        "final_reply": final_text,
                    },
                    "created_at": int(time.time()),
                }
            )
            yield "harness_summary", harness_meta

            assistant_msg = self.store.append_chat_message(
                session_id=session_id,
                role="assistant",
                content=final_text,
                meta={
                    "model": model_used,
                    "route_reason": route.reason,
                    "tool_traces": tool_traces,
                    "ui_widgets": ui_widgets,
                    "reasoning_content": reasoning_text[:4000],
                    "recalled_memories": recalled_hits,
                    "token_usage": total_usage,
                    "cache_hit_rate": cache_hit_rate,
                    "compacted": did_compact,
                    "harness": harness_meta,
                },
            )
            latest_session = self.store.get_chat_session(session_id) or session
            yield "done", {
                "session": latest_session,
                "assistant_message": assistant_msg,
                "tool_traces": tool_traces,
                "ui_widgets": ui_widgets,
                "reasoning_content": reasoning_text,
                "recalled_memories": recalled_hits,
                "token_usage": total_usage,
                "cache_hit_rate": cache_hit_rate,
                "compacted": did_compact,
                "harness": harness_meta,
            }

    def send_message(
        self,
        *,
        session_id: str,
        user_message: str,
        use_deepseek: bool = True,
        route_mode: str = "auto",
    ) -> dict[str, Any]:
        """同步包装 `stream_send_message`，消费全部流事件并返回最终完整响应字典（兼容 REST 与测试）。"""
        final_payload: dict[str, Any] = {}
        for ev_name, payload in self.stream_send_message(
            session_id=session_id,
            user_message=user_message,
            use_deepseek=use_deepseek,
            route_mode=route_mode,
        ):
            if ev_name == "done":
                final_payload = payload
        return final_payload
