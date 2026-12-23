"""供 V2 DeepSeek ReAct Agent 调用的 7 个安全本地查库与长期记忆工具集。"""

from __future__ import annotations

import json
from typing import Any

from polymarket_agent.chat.skills import SkillRegistry
from polymarket_agent.chat.subagent import IsolatedSubagentRunner
from polymarket_agent.config import AppConfig
from polymarket_agent.copy_trading.engine import CopyTradingEngine
from polymarket_agent.demo_data import get_demo_cases
from polymarket_agent.storage.sqlite_store import SQLiteStore

# OpenAI / DeepSeek Function Calling 标准工具声明
CHAT_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_traders",
            "description": "检索本地 SQLite 中已体检过的交易员列表，支持按名称/地址关键词、风控标签（如 COPYABLE/WATCH/HIGH_FREQ/MM_BOT）和最低可跟单分过滤。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "可选，交易员名称或钱包地址片段"},
                    "tag": {"type": "string", "description": "可选，风控标签过滤（如 COPYABLE、WATCH、HIGH_FREQ）"},
                    "min_score": {"type": "number", "description": "可选，最低可跟单评分（0~100）"},
                    "limit": {"type": "integer", "description": "返回条数上限，默认 10"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_trader_detail",
            "description": "获取单个已分析交易员的完整体检报告：全部量化指标、细分板块表现、Top 盈利/亏损市场及 DeepSeek 画像结论。",
            "parameters": {
                "type": "object",
                "properties": {
                    "address_or_name": {
                        "type": "string",
                        "description": "钱包地址（0x...）或交易员名称关键词（如 Hauchn、melonmanm、flimsydragon5514）",
                    }
                },
                "required": ["address_or_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_trader_trades",
            "description": "按需查询指定交易员缓存的历史成交流水（支持按板块和买卖方向筛选），用于核实具体交易细节。",
            "parameters": {
                "type": "object",
                "properties": {
                    "address_or_name": {"type": "string", "description": "钱包地址或交易员名称"},
                    "category": {"type": "string", "description": "可选，板块筛选（如 Macro、Politics、Esports、Crypto）"},
                    "side": {"type": "string", "description": "可选，BUY 或 SELL"},
                    "limit": {"type": "integer", "description": "返回笔数上限，默认 15（最多 30）"},
                },
                "required": ["address_or_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_copy_portfolio",
            "description": "获取当前智能模拟跟单总览：总分配资金、总净值、累计模拟盈亏与全部跟单账户现状。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_copy_subscription_detail",
            "description": "查询某个模拟跟单账户的镜像成交/拦截订单明细以及每 4 小时 AI 复盘调参历史记录。",
            "parameters": {
                "type": "object",
                "properties": {
                    "sub_id_or_name": {
                        "type": "string",
                        "description": "模拟跟单 ID（copy_...）、钱包地址或交易员名称关键词",
                    }
                },
                "required": ["sub_id_or_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_user_memories",
            "description": "列出当前保存的全部跨会话长期记忆（用户跟单本金、偏好赛道、风控红线与钱包笔记）。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_user_memory",
            "description": "将用户明确表达的长期跟单偏好、风控要求或交易员黑白名单标注持久化写入长期记忆库。",
            "parameters": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": ["preference", "risk_rule", "watchlist_note", "blacklist"],
                        "description": "记忆分类",
                    },
                    "key": {"type": "string", "description": "唯一简短键名（如 total_capital、avoid_sport_scalpers）"},
                    "value": {"type": "string", "description": "具体记忆内容"},
                },
                "required": ["category", "key", "value"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "load_skill",
            "description": "按需加载指定领域的 SKILL.md 专家流程指南（渐进式披露，仅在命中该领域时调用）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "skill_name": {
                        "type": "string",
                        "description": "技能名称（如 quant_audit、esports_bot_copy、risk_review_guard）",
                    }
                },
                "required": ["skill_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_memories",
            "description": "跨三层认知记忆（语义偏好 / 情景复盘教训 / 程序方法论规则）执行 FTS5 混合检索。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索问题或关键词"},
                    "limit": {"type": "integer", "description": "返回条数上限，默认 6"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_procedural_rule",
            "description": "将复盘反思提炼出的通用跟单方法论或风控规则沉淀为程序记忆（Procedural Memory）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "rule_key": {"type": "string", "description": "唯一规则标识"},
                    "rule_text": {"type": "string", "description": "可执行的风控或选人方法论"},
                    "confidence": {"type": "number", "description": "规则置信度 0~1，默认 0.85"},
                },
                "required": ["rule_key", "rule_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delegate_research_subagent",
            "description": "派发独立的上下文隔离研究子代理（Subagent）深挖多位交易员档案与历史教训，仅回传精炼简报防止污染主对话上下文。",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_brief": {"type": "string", "description": "交给子代理的明确调研问题"},
                    "focus_traders": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "重点深挖的交易员名称或钱包地址列表（最多 5 位）",
                    },
                },
                "required": ["task_brief"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_copy_action",
            "description": "生成一张待人工点击确认的模拟跟单操作卡片（Generative UI 确认卡），支持入池(enroll)、暂停(pause)、启动(start)、停止(stop)与调参(update_params)。不会静默修改数据库。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action_type": {
                        "type": "string",
                        "enum": ["enroll", "pause", "start", "stop", "update_params"],
                        "description": "建议执行的模拟盘操作类型",
                    },
                    "target_trader": {
                        "type": "string",
                        "description": "目标交易员名称、钱包地址或模拟账户 ID（copy_...）",
                    },
                    "params": {
                        "type": "object",
                        "description": "建议参数，如 allocation_usd、max_position_pct、max_delay_seconds、avoid_categories",
                    },
                    "reason": {"type": "string", "description": "面向用户的清晰变更理由"},
                },
                "required": ["action_type", "target_trader", "reason"],
            },
        },
    },
]


class ChatToolRegistry:
    """封装并安全执行 V2 对话 Agent 的全部本地查库与记忆写入工具。"""

    def __init__(
        self,
        store: SQLiteStore,
        copy_engine: CopyTradingEngine,
        *,
        config: AppConfig | None = None,
        skills: SkillRegistry | None = None,
    ) -> None:
        """初始化工具注册表，并可选装配 Skills 加载器与隔离研究子代理。

        Args:
            store: SQLite 持久化仓库。
            copy_engine: 智能模拟跟单引擎实例。
            config: 可选全局应用配置（用于子代理调用 DeepSeek）。
            skills: 可选 `SkillRegistry` 实例（用于 `load_skill` 按需披露）。
        """
        self.store = store
        self.copy_engine = copy_engine
        self.config = config
        self.skills = skills
        self.subagent = (
            IsolatedSubagentRunner(
                config=config,
                store=store,
                copy_engine=copy_engine,
                tool_executor=self,
            )
            if config is not None
            else None
        )

    def _build_address_name_map(self) -> dict[str, str]:
        """从历史批量任务 Checkpoint 与模拟跟单订阅中构建 `address -> display_name` 映射表。"""
        mapping: dict[str, str] = {}
        for sub in self.store.list_copy_subscriptions():
            mapping[sub["address"].lower()] = sub["display_name"]
        for t in self.store.list_tasks(limit=20):
            if t["task_type"] != "batch_scan":
                continue
            full = self.store.get_task(t["task_id"])
            if not full:
                continue
            cp = full.get("checkpoint") or {}
            for card in cp.get("candidate_cards") or []:
                addr = str(card.get("address") or "").lower()
                name = str(card.get("display_name") or "")
                if addr and name and addr not in mapping:
                    mapping[addr] = name
        for addr, name in ((c.address.lower(), c.key) for c in get_demo_cases().values()):
            if addr not in mapping:
                mapping[addr] = name
        return mapping

    def _resolve_address(self, address_or_name: str) -> tuple[str | None, str]:
        """将用户提到的钱包地址或交易员名称模糊解析为标准小写 `0x` 地址与展示名。

        Args:
            address_or_name: 完整/前缀钱包地址，或交易员昵称关键词。

        Returns:
            `(resolved_address, display_name)` 二元组；未匹配时地址为 `None`。
        """
        q = (address_or_name or "").strip().lower()
        if not q:
            return None, ""
        name_map = self._build_address_name_map()
        if q.startswith("0x") and len(q) >= 40:
            return q, name_map.get(q, q[:12])

        # 先匹配名称或地址片段
        for addr, name in name_map.items():
            if q in name.lower() or q in addr:
                return addr, name

        for rec in self.store.list_latest_reports_per_trader(limit=120):
            addr = rec["address"].lower()
            if q in addr:
                return addr, name_map.get(addr, addr[:12])
        return None, ""

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """按工具名路由执行对应只读查库或记忆保存逻辑，并兜底捕获参数异常。

        Args:
            tool_name: DeepSeek 请求的工具名称。
            arguments: 解析后的工具参数字典。

        Returns:
            结构化 JSON 兼容结果字典，直接序列化回传给模型。
        """
        try:
            if tool_name == "search_traders":
                return self._tool_search_traders(arguments)
            if tool_name == "get_trader_detail":
                return self._tool_get_trader_detail(arguments)
            if tool_name == "query_trader_trades":
                return self._tool_query_trader_trades(arguments)
            if tool_name == "get_copy_portfolio":
                return self._tool_get_copy_portfolio()
            if tool_name == "get_copy_subscription_detail":
                return self._tool_get_copy_subscription_detail(arguments)
            if tool_name == "list_user_memories":
                return {"memories": self.store.list_user_memories()}
            if tool_name == "save_user_memory":
                return self._tool_save_user_memory(arguments)
            if tool_name == "load_skill":
                if not self.skills:
                    return {"error": "SkillRegistry 未启用"}
                return self.skills.load_skill(str(arguments.get("skill_name") or ""))
            if tool_name == "search_memories":
                q = str(arguments.get("query") or "")
                lim = max(1, min(15, int(arguments.get("limit") or 6)))
                return {"hits": self.store.search_memories_hybrid(q, limit=lim)}
            if tool_name == "save_procedural_rule":
                rk = str(arguments.get("rule_key") or "").strip()
                rt = str(arguments.get("rule_text") or "").strip()
                if not rk or not rt:
                    return {"error": "rule_key 和 rule_text 不能为空"}
                saved = self.store.upsert_procedural_rule(
                    rule_key=rk,
                    rule_text=rt,
                    confidence=float(arguments.get("confidence") or 0.85),
                    source="agent_reflection",
                )
                return {"saved": True, "rule": saved}
            if tool_name == "delegate_research_subagent":
                if not self.subagent:
                    return {"error": "Subagent 执行器未配置"}
                return self.subagent.run(
                    task_brief=str(arguments.get("task_brief") or "对比核心候选人风险"),
                    focus_traders=arguments.get("focus_traders") or [],
                    use_deepseek=bool(self.config and self.config.deepseek_api_key),
                )
            if tool_name == "propose_copy_action":
                return self._tool_propose_copy_action(arguments)
            return {"error": f"未知工具: {tool_name}"}
        except Exception as exc:
            return {"error": f"工具 {tool_name} 执行异常: {exc}"}

    def _tool_search_traders(self, args: dict[str, Any]) -> dict[str, Any]:
        """执行 `search_traders`：按关键词、风控标签与分数阈值检索已分析交易员摘要。"""
        query = str(args.get("query") or "").strip().lower()
        tag_filter = str(args.get("tag") or "").strip().upper()
        min_score = float(args.get("min_score") or 0.0)
        limit = max(1, min(25, int(args.get("limit") or 10)))

        name_map = self._build_address_name_map()
        records = self.store.list_latest_reports_per_trader(limit=150)
        matched: list[dict[str, Any]] = []
        for rec in records:
            addr = rec["address"].lower()
            display_name = name_map.get(addr, f"{addr[:10]}...{addr[-4:]}")
            m = rec["report"]["metrics"]
            if query and (query not in addr and query not in display_name.lower()):
                continue
            if tag_filter and rec["tag"].upper() != tag_filter:
                continue
            if float(rec["copyability_score"]) < min_score:
                continue
            matched.append(
                {
                    "display_name": display_name,
                    "address": addr,
                    "copyability_score": rec["copyability_score"],
                    "tag": rec["tag"],
                    "llm_verdict": rec["llm_verdict"],
                    "total_pnl_usd": m.get("total_pnl_usd"),
                    "delayed_total_pnl_usd": m.get("delayed_total_pnl_usd"),
                    "delay_retention_ratio": m.get("delay_retention_ratio"),
                    "win_rate": m.get("win_rate"),
                    "profit_factor": m.get("profit_factor"),
                    "max_drawdown_usd": m.get("max_drawdown_usd"),
                    "median_holding_hours": m.get("median_holding_hours"),
                }
            )
            if len(matched) >= limit:
                break
        return {"count": len(matched), "traders": matched}

    def _tool_get_trader_detail(self, args: dict[str, Any]) -> dict[str, Any]:
        """执行 `get_trader_detail`：获取单个交易员的权威指标、板块统计与 DeepSeek 画像。"""
        raw = str(args.get("address_or_name") or "").strip()
        addr, display_name = self._resolve_address(raw)
        if not addr:
            return {"error": f"未在本地分析档案中找到交易员：{raw}"}

        records = self.store.list_latest_reports_per_trader(limit=150)
        rec = next((r for r in records if r["address"].lower() == addr), None)
        if not rec:
            return {"error": f"地址 {addr} 暂无已保存的体检报告"}

        rep = rec["report"]
        return {
            "display_name": display_name,
            "address": addr,
            "metrics": rep["metrics"],
            "top_winning_markets": rep.get("top_winning_markets", [])[:5],
            "top_losing_markets": rep.get("top_losing_markets", [])[:5],
            "llm_profile": rep.get("llm_profile"),
        }

    def _tool_query_trader_trades(self, args: dict[str, Any]) -> dict[str, Any]:
        """执行 `query_trader_trades`：按板块和方向按需查询缓存成交流水，控制上下文长度。"""
        raw = str(args.get("address_or_name") or "").strip()
        addr, display_name = self._resolve_address(raw)
        if not addr:
            return {"error": f"未找到交易员：{raw}"}

        category = str(args.get("category") or "").strip().lower()
        side = str(args.get("side") or "").strip().upper()
        limit = max(1, min(30, int(args.get("limit") or 15)))

        trades = self.store.get_trades(addr)
        filtered = []
        for t in reversed(trades):  # 最新优先
            if category and category not in (t.category or "").lower():
                continue
            if side and t.side.upper() != side:
                continue
            filtered.append(
                {
                    "timestamp": t.timestamp,
                    "market_title": t.market_title,
                    "category": t.category,
                    "side": t.side,
                    "outcome": t.outcome,
                    "price": round(t.price, 4),
                    "usdc_value": round(t.usdc_value, 2),
                    "liquidity_usd": round(t.market_liquidity_usd, 0),
                }
            )
            if len(filtered) >= limit:
                break
        return {
            "display_name": display_name,
            "address": addr,
            "total_cached_trades": len(trades),
            "returned": len(filtered),
            "trades": filtered,
        }

    def _tool_get_copy_portfolio(self) -> dict[str, Any]:
        """执行 `get_copy_portfolio`：返回智能模拟跟单总览与所有订阅账户摘要。"""
        ov = self.copy_engine.get_portfolio_overview()
        subs_brief = [
            {
                "sub_id": s["sub_id"],
                "display_name": s["display_name"],
                "status": s["status"],
                "allocation_usd": s["allocation_usd"],
                "equity_usd": s["equity_usd"],
                "pnl_usd": round(float(s["equity_usd"]) - float(s["allocation_usd"]), 2),
                "max_drawdown_pct": s["max_drawdown_pct"],
                "orders_count": s.get("orders_count", 0),
                "avoid_categories": s.get("avoid_categories", []),
            }
            for s in ov["subscriptions"]
        ]
        return {"summary": ov["summary"], "subscriptions": subs_brief}

    def _tool_get_copy_subscription_detail(self, args: dict[str, Any]) -> dict[str, Any]:
        """执行 `get_copy_subscription_detail`：返回单个模拟跟单账户的订单与 4h AI 复盘记录。"""
        q = str(args.get("sub_id_or_name") or "").strip().lower()
        subs = self.store.list_copy_subscriptions()
        target = next(
            (
                s
                for s in subs
                if q == s["sub_id"].lower()
                or q in s["display_name"].lower()
                or q in s["address"].lower()
            ),
            None,
        )
        if not target:
            return {"error": f"未找到匹配的模拟跟单账户：{q}"}
        detail = self.copy_engine.get_subscription_detail(target["sub_id"])
        if not detail:
            return {"error": "账户详情读取失败"}
        return {
            "sub_id": detail["sub_id"],
            "display_name": detail["display_name"],
            "status": detail["status"],
            "stop_reason": detail["stop_reason"],
            "params": {
                "allocation_usd": detail["allocation_usd"],
                "max_position_pct": detail["max_position_pct"],
                "max_delay_seconds": detail["max_delay_seconds"],
                "max_slippage_cents": detail["max_slippage_cents"],
                "stop_loss_pct": detail["stop_loss_pct"],
                "max_drawdown_stop_pct": detail["max_drawdown_stop_pct"],
                "avoid_categories": detail["avoid_categories"],
                "review_interval_hours": detail["review_interval_hours"],
                "auto_apply_ai": detail["auto_apply_ai"],
            },
            "post_copy_metrics": detail["post_copy_metrics"],
            "recent_orders": detail["orders"][:12],
            "recent_reviews": detail["reviews"][:5],
        }

    def _tool_save_user_memory(self, args: dict[str, Any]) -> dict[str, Any]:
        """执行 `save_user_memory`：将用户长期偏好或钱包备注写入 `user_memories` 表。"""
        category = str(args.get("category") or "preference").strip()
        key = str(args.get("key") or "").strip()
        value = str(args.get("value") or "").strip()
        if not key or not value:
            return {"error": "key 和 value 不能为空"}
        saved = self.store.upsert_user_memory(
            category=category,
            mem_key=key,
            mem_value=value,
            source="agent",
        )
        return {"saved": True, "memory": saved}

    def _tool_propose_copy_action(self, args: dict[str, Any]) -> dict[str, Any]:
        """执行 `propose_copy_action`：构造带人工二次确认门禁的模拟盘操作提案（绝不静默落库）。"""
        action_type = str(args.get("action_type") or "").lower().strip()
        target = str(args.get("target_trader") or "").strip()
        params = args.get("params") if isinstance(args.get("params"), dict) else {}
        reason = str(args.get("reason") or "基于当前量化与复盘数据提出的风控操作建议").strip()

        sub_match = None
        for s in self.store.list_copy_subscriptions():
            tl = target.lower()
            if tl == s["sub_id"].lower() or tl in s["display_name"].lower() or tl in s["address"].lower():
                sub_match = s
                break

        resolved_addr, display_name = self._resolve_address(target)
        return {
            "requires_human_confirmation": True,
            "proposal": {
                "action_type": action_type,
                "target_trader": target,
                "sub_id": sub_match["sub_id"] if sub_match else "",
                "address": (sub_match["address"] if sub_match else resolved_addr) or "",
                "display_name": (sub_match["display_name"] if sub_match else display_name) or target,
                "params": params,
                "reason": reason,
            },
        }


def serialize_tool_result(result: dict[str, Any], max_chars: int = 6000) -> str:
    """将工具返回字典序列化为 JSON 并按上限安全截断，防止单次工具返回撑爆上下文窗口。"""
    text = json.dumps(result, ensure_ascii=False)
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 40] + "... [truncated for context budget]"
