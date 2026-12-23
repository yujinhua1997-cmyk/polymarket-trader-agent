"""上下文隔离研究子代理（Isolated Research Subagent）：在独立上下文中执行多交易员深挖，仅回传精炼结论。"""

from __future__ import annotations

import json
import time
from typing import Any

from polymarket_agent.clients.deepseek import DeepSeekAPIError, DeepSeekClient
from polymarket_agent.config import AppConfig
from polymarket_agent.copy_trading.engine import CopyTradingEngine
from polymarket_agent.storage.sqlite_store import SQLiteStore


class IsolatedSubagentRunner:
    """运行隔离上下文的专项研究子代理，避免大量原始查库细节污染主会话窗口。"""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: SQLiteStore,
        copy_engine: CopyTradingEngine,
        tool_executor: Any,
    ) -> None:
        """初始化隔离研究子代理执行器。

        Args:
            config: 全局应用配置。
            store: SQLite 持久化仓库。
            copy_engine: 模拟跟单引擎实例。
            tool_executor: 主工具注册表实例，用于复用只读查库能力。
        """
        self.config = config
        self.store = store
        self.copy_engine = copy_engine
        self.tool_executor = tool_executor

    def run(
        self,
        *,
        task_brief: str,
        focus_traders: list[str] | None = None,
        use_deepseek: bool = True,
    ) -> dict[str, Any]:
        """在独立隔离上下文中深挖多位交易员指标、模拟盘与历史教训，仅向主 Agent 返回 350 字精炼简报。

        Args:
            task_brief: 主 Agent 下发的专项调研任务说明。
            focus_traders: 需要重点深挖的交易员名称或地址列表（最多 5 位）。
            use_deepseek: 是否调用高速模型将原始证据压缩为结构化简报。

        Returns:
            含 `subagent_summary`、`traders_inspected`、`episodic_hits` 与 `elapsed_ms` 的精简字典。
        """
        t0 = time.monotonic()
        targets = [str(x).strip() for x in (focus_traders or []) if str(x).strip()][:5]

        # 若未指定具体名单，默认挑评分最高的前 4 名做横断研究
        if not targets:
            top = self.tool_executor.execute("search_traders", {"min_score": 50, "limit": 4})
            targets = [t["display_name"] for t in (top.get("traders") or [])]

        isolated_dossier: list[dict[str, Any]] = []
        for name in targets:
            detail = self.tool_executor.execute("get_trader_detail", {"address_or_name": name})
            if "error" in detail:
                continue
            m = detail.get("metrics") or {}
            p = detail.get("llm_profile") or {}
            isolated_dossier.append(
                {
                    "display_name": detail.get("display_name"),
                    "address": detail.get("address"),
                    "score": m.get("copyability_score"),
                    "tag": (m.get("filter_verdict") or {}).get("tag"),
                    "pnl_usd": m.get("total_pnl_usd"),
                    "delayed_pnl_usd": m.get("delayed_total_pnl_usd"),
                    "delay_retention_ratio": m.get("delay_retention_ratio"),
                    "win_rate": m.get("win_rate"),
                    "max_drawdown_usd": m.get("max_drawdown_usd"),
                    "unrealized_pnl_usd": m.get("total_unrealized_pnl_usd"),
                    "llm_verdict": p.get("verdict"),
                    "red_flags": (p.get("red_flags") or [])[:2],
                }
            )

        # 同步检索相关历史情景教训（Episodic Memory）
        episodic_hits = self.store.search_memories_hybrid(task_brief, limit=4)

        summary_text = ""
        can_ds = use_deepseek and bool(
            self.config.deepseek_api_key and not self.config.deepseek_api_key.startswith("sk-your-")
        )
        if can_ds and isolated_dossier:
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
                            "content": (
                                "你是一个上下文隔离的专项研究子代理（Research Subagent）。"
                                "请基于给定的多交易员原始档案与历史教训，输出 300 字以内的中文高密度结论简报（必须引用真实数字，严禁编造），"
                                "直接给主对话 Agent 复用。"
                            ),
                        },
                        {
                            "role": "user",
                            "content": json.dumps(
                                {
                                    "task_brief": task_brief,
                                    "traders_dossier": isolated_dossier,
                                    "related_memories": episodic_hits,
                                },
                                ensure_ascii=False,
                            ),
                        },
                    ],
                    tools=None,
                    trace_type="subagent_research",
                    prompt_version="v1",
                    temperature=0.15,
                )
                summary_text = str(msg.get("content") or "").strip()
            except DeepSeekAPIError:
                summary_text = ""

        if not summary_text:
            lines = [f"子代理隔离调研完成（共深挖 {len(isolated_dossier)} 位交易员）："]
            for d in isolated_dossier:
                lines.append(
                    f"- {d['display_name']}：评分 {d['score']} | 标签 {d['tag']} | "
                    f"延迟收益 ${float(d['delayed_pnl_usd'] or 0):,.2f}（留存 {float(d['delay_retention_ratio'] or 0):.0%}）| "
                    f"未实现浮亏 ${float(d['unrealized_pnl_usd'] or 0):,.0f} | 评级 {d['llm_verdict']}"
                )
            summary_text = "\n".join(lines)

        return {
            "isolated_context": True,
            "traders_inspected": [d["display_name"] for d in isolated_dossier],
            "dossier_compact": isolated_dossier,
            "related_memories_count": len(episodic_hits),
            "subagent_summary": summary_text,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }
