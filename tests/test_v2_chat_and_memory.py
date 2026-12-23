"""V2 多轮会话管理、7 个本地查库工具、长期记忆注入与上下文滚动压缩单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from polymarket_agent.chat.agent import ResearchChatAgent
from polymarket_agent.config import AppConfig
from polymarket_agent.copy_trading.engine import CopyTradingEngine
from polymarket_agent.demo_data import get_demo_cases
from polymarket_agent.storage.sqlite_store import SQLiteStore
from polymarket_agent.workflows.inspect_trader import run_trader_inspection_from_data


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestV2ChatAndMemory(unittest.TestCase):
    """验证 V2 会话持久化、7 个查库工具、长期记忆注入和上下文滚动压缩。"""

    def setUp(self) -> None:
        """初始化独立临时 SQLite，并预置一份已分析交易员报告与模拟跟单账户。"""
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "v2_test.db"
        self.config = AppConfig(
            deepseek_api_key="",
            db_path=self.db_path,
            prompts_dir=PROJECT_ROOT / "prompts",
        )
        self.store = SQLiteStore(self.db_path)
        self.copy_engine = CopyTradingEngine(config=self.config, store=self.store)
        self.agent = ResearchChatAgent(
            config=self.config,
            store=self.store,
            copy_engine=self.copy_engine,
            compact_msg_threshold=6,
            keep_recent_messages=2,
        )

        # 写入一个已完成体检的交易员和模拟跟单账户供查库工具检索
        case = get_demo_cases()["swing_alpha"]
        run_trader_inspection_from_data(
            address=case.address,
            trades=case.trades,
            open_positions=case.open_positions,
            closed_positions=case.closed_positions,
            price_histories=case.price_histories,
            config=self.config,
            store=self.store,
            use_llm=True,
            use_mock_llm=True,
            reference_now_ts=case.reference_now_ts,
        )
        self.sub = self.copy_engine.enroll_trader(
            {
                "address": case.address,
                "display_name": "swing_alpha",
                "allocation_usd": 1000.0,
                "initial_sync": True,
            }
        )

    def tearDown(self) -> None:
        """清理测试临时目录。"""
        self._tmpdir.cleanup()

    def test_all_seven_chat_tools_return_accurate_db_data(self) -> None:
        """验证 7 个本地查库与长期记忆工具均能正确读写 SQLite 数据。"""
        r1 = self.agent.tools.execute("search_traders", {"min_score": 60})
        self.assertEqual(r1["count"], 1)

        r2 = self.agent.tools.execute("get_trader_detail", {"address_or_name": "swing_alpha"})
        self.assertEqual(r2["metrics"]["filter_verdict"]["tag"], "COPYABLE")

        r3 = self.agent.tools.execute("query_trader_trades", {"address_or_name": "swing_alpha", "category": "Macro", "limit": 5})
        self.assertGreaterEqual(r3["returned"], 1)

        r4 = self.agent.tools.execute("get_copy_portfolio", {})
        self.assertEqual(r4["summary"]["total_subscriptions"], 1)

        r5 = self.agent.tools.execute("get_copy_subscription_detail", {"sub_id_or_name": "swing_alpha"})
        self.assertEqual(r5["sub_id"], self.sub["sub_id"])
        self.assertGreaterEqual(len(r5["recent_orders"]), 2)

        r6 = self.agent.tools.execute(
            "save_user_memory",
            {"category": "preference", "key": "capital", "value": "总跟单预算 8000 美元"},
        )
        self.assertTrue(r6["saved"])

        r7 = self.agent.tools.execute("list_user_memories", {})
        self.assertEqual(len(r7["memories"]), 1)

    def test_long_term_memory_is_injected_into_system_prompt(self) -> None:
        """验证跨会话长期记忆会通过 FTS5 召回并以 KV-Cache 友好方式注入对话上下文。"""
        self.store.upsert_user_memory(
            category="risk_rule",
            mem_key="no_sports_scalp",
            mem_value="绝不跟单高频体育滚球账号",
            source="user",
        )
        sess = self.agent.create_session("记忆注入测试")
        self.store.append_chat_message(session_id=sess["session_id"], role="user", content="体育滚球能不能跟？")
        dyn_ctx, hits = self.agent._format_dynamic_memory_context(sess, "体育滚球能不能跟？")
        api_msgs = self.agent._build_api_messages(sess, dynamic_context=dyn_ctx)
        self.assertEqual(api_msgs[0]["role"], "system")
        self.assertGreaterEqual(len(hits), 1)
        self.assertTrue(any("绝不跟单高频体育滚球账号" in m["content"] for m in api_msgs))

    def test_context_compaction_triggers_when_window_exceeds_threshold(self) -> None:
        """验证多轮长聊超过阈值时自动触发滚动摘要压缩，更新 `summary` 与水位线。"""
        sess = self.agent.create_session("上下文压缩测试")
        sid = sess["session_id"]

        for i in range(4):
            res = self.agent.send_message(
                session_id=sid,
                user_message=f"第 {i+1} 轮追问：查一下目前模拟跟单净值和收益情况",
                use_deepseek=False,
            )
            self.assertTrue(res["assistant_message"]["content"])

        updated_sess = self.store.get_chat_session(sid)
        self.assertGreater(updated_sess["compacted_before_id"], 0)
        self.assertTrue(updated_sess["summary"])

    def test_agent_saves_memory_from_conversation(self) -> None:
        """验证在对话中发出偏好指令时，Agent 会自动持久化长期记忆并返回工具调用轨迹。"""
        sess = self.agent.create_session()
        res = self.agent.send_message(
            session_id=sess["session_id"],
            user_message="记住我的偏好：只跟单延迟留存率高于 85% 的波段选手",
            use_deepseek=False,
        )
        self.assertEqual(res["tool_traces"][0]["tool"], "save_user_memory")
        mems = self.store.list_user_memories()
        self.assertTrue(any("85%" in m["mem_value"] for m in mems))


if __name__ == "__main__":
    unittest.main()
