"""V2 多轮会话 ReAct 问答 Agent（会话并发锁 + 长期记忆注入 + 上下文滚动压缩 + 原生 Tool Calling）。"""

from __future__ import annotations

import json
import threading
import time
import uuid
from typing import Any

from polymarket_agent.chat.tools import (
    CHAT_TOOL_DEFINITIONS,
    ChatToolRegistry,
    serialize_tool_result,
)
from polymarket_agent.clients.deepseek import DeepSeekAPIError, DeepSeekClient
from polymarket_agent.config import AppConfig
from polymarket_agent.copy_trading.engine import CopyTradingEngine
from polymarket_agent.prompts.loader import load_prompt_template
from polymarket_agent.storage.sqlite_store import SQLiteStore


class ResearchChatAgent:
    """面向 Polymarket 调研数据库与模拟盘的多轮 ReAct 问答与长期记忆管理 Agent。"""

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
    ) -> None:
        """初始化多轮对话 Agent，配置会话并发锁与上下文滚动压缩阈值。

        Args:
            config: 全局应用配置。
            store: SQLite 持久化仓库。
            copy_engine: 智能模拟跟单引擎实例。
            max_steps: 单轮 ReAct 工具调用循环最大步数（防死循环安全阀）。
            compact_msg_threshold: 未压缩消息条数超过此值时触发滚动摘要压缩。
            compact_char_threshold: 未压缩消息总字符数超过此值时触发滚动摘要压缩。
            keep_recent_messages: 触发压缩后保留在滑动窗口内的最近消息条数。
        """
        self.config = config
        self.store = store
        self.tools = ChatToolRegistry(store=store, copy_engine=copy_engine)
        self.max_steps = max(1, max_steps)
        self.compact_msg_threshold = compact_msg_threshold
        self.compact_char_threshold = compact_char_threshold
        self.keep_recent_messages = keep_recent_messages
        self._locks_guard = threading.Lock()
        self._session_locks: dict[str, threading.Lock] = {}

    def _get_session_lock(self, session_id: str) -> threading.Lock:
        """获取或创建指定 `session_id` 专属互斥锁，保证同一会话内消息与 tool_call 严格顺序执行。"""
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

    def _format_long_term_memories(self) -> str:
        """读取 `user_memories` 并格式化为适合注入 System Prompt 的精炼清单。"""
        memories = self.store.list_user_memories()
        if not memories:
            return "（暂无已保存的用户长期偏好或标注）"
        lines = [f"- [{m['category']}] {m['mem_key']}: {m['mem_value']}" for m in memories[:30]]
        return "\n".join(lines)

    def _compact_context_if_needed(self, session: dict[str, Any], *, use_deepseek: bool) -> tuple[dict[str, Any], bool]:
        """检查当前会话上下文窗口是否超预算，超限时将早期对话滚动压缩进 `session.summary`。

        Args:
            session: 当前会话字典。
            use_deepseek: 是否优先使用 DeepSeek 提炼语义摘要。

        Returns:
            `(updated_session, did_compact)` 二元组。
        """
        session_id = session["session_id"]
        compacted_before = int(session.get("compacted_before_id") or 0)
        window_msgs = self.store.list_chat_messages(session_id, after_id=compacted_before, limit=200)
        total_chars = sum(len(m.get("content") or "") for m in window_msgs)

        if len(window_msgs) <= self.compact_msg_threshold and total_chars <= self.compact_char_threshold:
            return session, False

        # 选择安全切分点：优先停在保留窗口内最早的 user 消息边界，避免截断 tool_call 配对
        split_idx = max(1, len(window_msgs) - self.keep_recent_messages)
        while split_idx < len(window_msgs) - 1 and window_msgs[split_idx]["role"] != "user":
            split_idx += 1
        if split_idx <= 0 or split_idx >= len(window_msgs):
            return session, False

        to_compact = window_msgs[:split_idx]
        new_watermark = int(to_compact[-1]["id"])
        transcript_lines = []
        for m in to_compact:
            if m["role"] in ("user", "assistant") and (m.get("content") or "").strip():
                transcript_lines.append(f"{m['role']}: {m['content'][:400]}")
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
                            "content": "你是对话上下文压缩助手。请将已有摘要与新增早期对话合并为 180 字以内的中文要点摘要，保留提到的交易员名称、核心数字结论与用户决策。",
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
            # 规则兜底摘要：保留关键问答片段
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

    def _build_api_messages(self, session: dict[str, Any]) -> list[dict[str, Any]]:
        """将 System Prompt（注入长期记忆 + 滚动摘要）与未压缩窗口消息组装为 DeepSeek API 消息数组。"""
        tpl = load_prompt_template(self.config.prompts_dir, "chat_analyst", "v1")
        memories_text = self._format_long_term_memories()
        summary_text = (session.get("summary") or "").strip() or "（本会话尚无压缩摘要）"

        system_content = (
            tpl.system_prompt.replace("{{user_memories_text}}", memories_text)
            .replace("{{session_summary_text}}", summary_text)
        )

        api_msgs: list[dict[str, Any]] = [{"role": "system", "content": system_content}]
        window_msgs = self.store.list_chat_messages(
            session["session_id"],
            after_id=int(session.get("compacted_before_id") or 0),
            limit=120,
        )
        for m in window_msgs:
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

    def _offline_fallback_reply(self, user_message: str) -> tuple[str, list[dict[str, Any]]]:
        """无 DeepSeek Key 或离线测试时的轻量规则路由，演示查库与记忆写入工具闭环。"""
        text = user_message.strip()
        lower = text.lower()
        traces: list[dict[str, Any]] = []

        if "记住" in text or "偏好" in text or "拉黑" in text:
            args = {"category": "preference", "key": f"note_{int(time.time())}", "value": text}
            res = self.tools.execute("save_user_memory", args)
            traces.append({"tool": "save_user_memory", "arguments": args, "result_preview": serialize_tool_result(res, 300)})
            return f"已为你写入长期记忆：`{text}`（后续新会话都会自动带入该偏好）。", traces

        if "模拟" in text or "跟单" in text or "净值" in text or "复盘" in text:
            res = self.tools.execute("get_copy_portfolio", {})
            traces.append({"tool": "get_copy_portfolio", "arguments": {}, "result_preview": serialize_tool_result(res, 300)})
            s = res.get("summary") or {}
            lines = [
                f"当前智能模拟跟单共有 **{s.get('total_subscriptions', 0)}** 个账户（活跃 {s.get('active_count', 0)} 个），总分配 `${s.get('total_allocation_usd', 0):,.2f}`，当前总净值 `${s.get('total_equity_usd', 0):,.2f}`，累计盈亏 `${s.get('total_pnl_usd', 0):,.2f}`。",
            ]
            for sub in (res.get("subscriptions") or [])[:5]:
                lines.append(
                    f"- **{sub['display_name']}** (`{sub['status']}`)：净值 `${sub['equity_usd']:,.2f}`，盈亏 `${sub['pnl_usd']:,.2f}`，订单 {sub['orders_count']} 笔"
                )
            return "\n".join(lines), traces

        res = self.tools.execute("search_traders", {"min_score": 60, "limit": 6})
        traces.append({"tool": "search_traders", "arguments": {"min_score": 60, "limit": 6}, "result_preview": serialize_tool_result(res, 300)})
        traders = res.get("traders") or []
        if not traders:
            return "本地尚未查到已分析的高分交易员，请先运行「批量海选」或「单地址体检」。", traces
        lines = [f"从本地档案中检索到 **{len(traders)}** 位评分 >= 60 的交易员："]
        for t in traders:
            lines.append(
                f"- **{t['display_name']}**：可跟单分 `{t['copyability_score']}` | 标签 `{t['tag']}` | 胜率 `{float(t['win_rate'] or 0):.0%}` | 延迟收益 `${float(t['delayed_total_pnl_usd'] or 0):,.2f}`"
            )
        return "\n".join(lines), traces

    def send_message(
        self,
        *,
        session_id: str,
        user_message: str,
        use_deepseek: bool = True,
    ) -> dict[str, Any]:
        """在指定会话内处理用户提问，运行 ReAct 多轮 Tool Calling 循环并持久化完整轨迹。

        Args:
            session_id: 目标会话 ID（若不存在则自动报错）。
            user_message: 用户输入的自然语言问题或偏好指令。
            use_deepseek: 是否优先调用真实 DeepSeek 原生 Tool Calling 接口。

        Returns:
            包含 `session`、`assistant_message`、`tool_traces`、`token_usage`、`compacted` 的字典。

        Raises:
            ValueError: 会话不存在或输入为空时抛出。
        """
        clean_msg = (user_message or "").strip()
        if not clean_msg:
            raise ValueError("消息内容不能为空")

        session = self.store.get_chat_session(session_id)
        if not session:
            raise ValueError(f"会话不存在: {session_id}")

        lock = self._get_session_lock(session_id)
        with lock:
            # 首次发问时自动将问题前 24 字设为会话标题
            existing = self.store.list_chat_messages(session_id, limit=2)
            if not existing and session["title"] in ("新调研对话", ""):
                session = self.store.update_chat_session(session_id, title=clean_msg[:26]) or session

            self.store.append_chat_message(session_id=session_id, role="user", content=clean_msg)
            session, did_compact = self._compact_context_if_needed(session, use_deepseek=use_deepseek)

            can_ds = use_deepseek and bool(
                self.config.deepseek_api_key and not self.config.deepseek_api_key.startswith("sk-your-")
            )
            tool_traces: list[dict[str, Any]] = []
            total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            model_used = "offline-rule-agent"
            final_text = ""

            if can_ds:
                client = DeepSeekClient(
                    api_key=self.config.deepseek_api_key,
                    base_url=self.config.deepseek_base_url,
                    model=self.config.deepseek_model,
                    store=self.store,
                )
                model_used = self.config.deepseek_model
                try:
                    for step in range(self.max_steps):
                        api_messages = self._build_api_messages(session)
                        msg, usage = client.chat_with_tools(
                            messages=api_messages,
                            tools=CHAT_TOOL_DEFINITIONS,
                            trace_type="chat_react",
                            prompt_version="v1",
                            temperature=0.2,
                        )
                        for k in total_usage:
                            total_usage[k] += int(usage.get(k, 0))

                        raw_tool_calls = msg.get("tool_calls") or []
                        content = str(msg.get("content") or "").strip()

                        if raw_tool_calls:
                            # 持久化 assistant 发起的 tool_calls，确保下次加载配对完整
                            self.store.append_chat_message(
                                session_id=session_id,
                                role="assistant",
                                content=content,
                                tool_calls=raw_tool_calls,
                            )
                            for tc in raw_tool_calls:
                                tc_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}")
                                fn = tc.get("function") or {}
                                fn_name = str(fn.get("name") or "")
                                raw_args = fn.get("arguments") or "{}"
                                try:
                                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                                except json.JSONDecodeError:
                                    parsed_args = {}

                                t0 = time.monotonic()
                                tool_res = self.tools.execute(fn_name, parsed_args)
                                elapsed_ms = int((time.monotonic() - t0) * 1000)
                                serialized = serialize_tool_result(tool_res)

                                self.store.append_chat_message(
                                    session_id=session_id,
                                    role="tool",
                                    content=serialized,
                                    tool_call_id=tc_id,
                                    tool_name=fn_name,
                                )
                                tool_traces.append(
                                    {
                                        "step": step + 1,
                                        "tool": fn_name,
                                        "arguments": parsed_args,
                                        "latency_ms": elapsed_ms,
                                        "result_preview": serialized[:320],
                                    }
                                )
                            continue

                        final_text = content or "已完成查询。"
                        break
                    else:
                        final_text = "已达到单轮最大工具调用步数上限，请将问题拆细后继续追问。"
                except DeepSeekAPIError as exc:
                    final_text, tool_traces = self._offline_fallback_reply(clean_msg)
                    final_text = f"（DeepSeek 暂不可用，已降级为本地查库模式：{exc}）\n\n{final_text}"
                    model_used = "offline-fallback"
            else:
                final_text, tool_traces = self._offline_fallback_reply(clean_msg)

            assistant_msg = self.store.append_chat_message(
                session_id=session_id,
                role="assistant",
                content=final_text,
                meta={
                    "model": model_used,
                    "tool_traces": tool_traces,
                    "token_usage": total_usage,
                    "compacted": did_compact,
                },
            )
            latest_session = self.store.get_chat_session(session_id) or session
            return {
                "session": latest_session,
                "assistant_message": assistant_msg,
                "tool_traces": tool_traces,
                "token_usage": total_usage,
                "compacted": did_compact,
            }
