"""标准 MCP Server（JSON-RPC 2.0 over stdio），将本项目的量化查库、模拟跟单与 Skills 暴露给外部 Agent。"""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from polymarket_agent.chat.hooks import HookManager
from polymarket_agent.chat.skills import SkillRegistry
from polymarket_agent.chat.tools import CHAT_TOOL_DEFINITIONS, ChatToolRegistry
from polymarket_agent.config import AppConfig
from polymarket_agent.copy_trading.engine import CopyTradingEngine
from polymarket_agent.storage.sqlite_store import SQLiteStore


class PolymarketMCPServer:
    """零依赖 MCP (Model Context Protocol) 服务端实现，支持 tools / resources / prompts 三大原语。"""

    PROTOCOL_VERSION = "2024-11-05"
    SERVER_NAME = "polymarket-trader-agent-mcp"
    SERVER_VERSION = "0.3.0"

    def __init__(
        self,
        *,
        config: AppConfig,
        store: SQLiteStore | None = None,
    ) -> None:
        """初始化 MCP 服务端及其底层 SQLite 仓库、工具集、技能集与 Hooks 中间件。

        Args:
            config: 全局应用配置。
            store: 可选传入已初始化的 `SQLiteStore`（便于单元测试复用）。
        """
        self.config = config
        self.store = store or SQLiteStore(config.db_path)
        self.copy_engine = CopyTradingEngine(config=config, store=self.store)
        self.tools = ChatToolRegistry(store=self.store, copy_engine=self.copy_engine)
        self.skills = SkillRegistry(config.prompts_dir.parent / "skills")
        self.hooks = HookManager()

    def _mcp_tools_list(self) -> list[dict[str, Any]]:
        """将内部 OpenAI Function Schema 转换为标准 MCP `tools/list` 描述结构。"""
        mcp_tools: list[dict[str, Any]] = []
        for item in CHAT_TOOL_DEFINITIONS:
            fn = item["function"]
            mcp_tools.append(
                {
                    "name": fn["name"],
                    "description": fn["description"],
                    "inputSchema": fn.get("parameters") or {"type": "object", "properties": {}},
                }
            )
        mcp_tools.append(
            {
                "name": "load_skill",
                "description": "按需加载指定领域的 SKILL.md 专家操作指南（Progressive Disclosure）。",
                "inputSchema": {
                    "type": "object",
                    "properties": {"skill_name": {"type": "string", "description": "技能名称"}},
                    "required": ["skill_name"],
                },
            }
        )
        return mcp_tools

    def handle_request(self, request: dict[str, Any]) -> dict[str, Any] | None:
        """处理单条 MCP JSON-RPC 2.0 请求消息并返回响应对象（通知消息返回 `None`）。

        Args:
            request: 解析后的 JSON-RPC 请求字典（含 `method`、`params` 与可选 `id`）。

        Returns:
            标准 JSON-RPC 2.0 响应字典；若为无 `id` 的通知消息则返回 `None`。
        """
        req_id = request.get("id")
        method = str(request.get("method") or "")
        params = request.get("params") if isinstance(request.get("params"), dict) else {}

        # Notification（无 id）无需回包
        if req_id is None and method.startswith("notifications/"):
            return None

        try:
            if method == "initialize":
                result: Any = {
                    "protocolVersion": self.PROTOCOL_VERSION,
                    "serverInfo": {"name": self.SERVER_NAME, "version": self.SERVER_VERSION},
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self._mcp_tools_list()}
            elif method == "tools/call":
                name = str(params.get("name") or "")
                args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
                decision = self.hooks.run_pre_tool(name, args)
                if not decision.allowed:
                    result = {
                        "isError": True,
                        "content": [{"type": "text", "text": decision.reason}],
                    }
                else:
                    if name == "load_skill":
                        raw_out = self.skills.load_skill(str(decision.sanitized_args.get("skill_name") or ""))
                    else:
                        raw_out = self.tools.execute(name, decision.sanitized_args)
                    safe_text, _ = self.hooks.run_post_tool(name, raw_out)
                    result = {
                        "isError": "error" in raw_out,
                        "content": [{"type": "text", "text": safe_text}],
                    }
            elif method == "resources/list":
                result = {
                    "resources": [
                        {
                            "uri": "polymarket://copy/portfolio",
                            "name": "模拟跟单组合总览",
                            "mimeType": "application/json",
                            "description": "当前智能模拟跟单总净值、盈亏与全部账户状态快照",
                        },
                        {
                            "uri": "polymarket://memories/all",
                            "name": "三层认知记忆库",
                            "mimeType": "application/json",
                            "description": "包含语义偏好、情景教训与程序规则的完整记忆快照",
                        },
                    ]
                }
            elif method == "resources/read":
                uri = str(params.get("uri") or "")
                if uri == "polymarket://copy/portfolio":
                    text = json.dumps(self.copy_engine.get_portfolio_overview(), ensure_ascii=False)
                elif uri == "polymarket://memories/all":
                    text = json.dumps(
                        {
                            "semantic": self.store.list_user_memories(),
                            "episodic": self.store.list_episodic_memories(limit=30),
                            "procedural": self.store.list_procedural_rules(limit=30),
                        },
                        ensure_ascii=False,
                    )
                else:
                    return self._error_response(req_id, -32602, f"Unknown resource URI: {uri}")
                result = {"contents": [{"uri": uri, "mimeType": "application/json", "text": text}]}
            elif method == "prompts/list":
                result = {
                    "prompts": [
                        {"name": s["name"], "description": s["description"]}
                        for s in self.skills.list_index()
                    ]
                }
            elif method == "prompts/get":
                pname = str(params.get("name") or "")
                skill_data = self.skills.load_skill(pname)
                if "error" in skill_data:
                    return self._error_response(req_id, -32602, skill_data["error"])
                result = {
                    "description": skill_data["description"],
                    "messages": [
                        {
                            "role": "user",
                            "content": {"type": "text", "text": skill_data["instructions"]},
                        }
                    ],
                }
            else:
                return self._error_response(req_id, -32601, f"Method not found: {method}")

            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except Exception as exc:
            return self._error_response(req_id, -32603, f"Internal error: {exc}")

    @staticmethod
    def _error_response(req_id: Any, code: int, message: str) -> dict[str, Any]:
        """构造标准 JSON-RPC 2.0 错误响应对象。"""
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def serve_stdio(self, stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
        """在标准输入/输出流上运行按行分隔的 MCP JSON-RPC 2.0 监听循环。

        Args:
            stdin: 可选自定义输入流，默认使用 `sys.stdin`。
            stdout: 可选自定义输出流，默认使用 `sys.stdout`。
        """
        in_stream = stdin or sys.stdin
        out_stream = stdout or sys.stdout
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                resp = self._error_response(None, -32700, f"Parse error: {exc}")
            else:
                resp = self.handle_request(req)
            if resp is not None:
                out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
                out_stream.flush()
