"""Agent Harness 专项单元测试：预算/死循环熔断、声明式权限分级、零幻觉自检与黑匣子回放压测。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from polymarket_agent.chat.agent import ResearchChatAgent
from polymarket_agent.config import AppConfig
from polymarket_agent.copy_trading.engine import CopyTradingEngine
from polymarket_agent.demo_data import get_demo_cases
from polymarket_agent.harness.budget import (
    BudgetAndLoopGuard,
    HarnessBudgetConfig,
    estimate_deepseek_cost_usd,
)
from polymarket_agent.harness.permissions import PermissionGateway, ToolRiskTier
from polymarket_agent.harness.verifier import RuntimeVerifier
from polymarket_agent.storage.sqlite_store import SQLiteStore


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestAgentHarness(unittest.TestCase):
    """验证 Harness 控制底座四大核心机制：Budget/DoomLoop、Permissions、RuntimeVerifier 与 FlightRecorder。"""

    def test_budget_guard_cost_and_doom_loop_detection(self) -> None:
        """验证 KV-Cache 费率计算、费用/Token 预算熔断，以及重复调用与连续报错死循环检测。"""
        cost_miss = estimate_deepseek_cost_usd(
            model="deepseek-chat", prompt_tokens=100_000, completion_tokens=1_000, cache_hit_tokens=0
        )
        cost_hit = estimate_deepseek_cost_usd(
            model="deepseek-chat", prompt_tokens=100_000, completion_tokens=1_000, cache_hit_tokens=90_000
        )
        self.assertLess(cost_hit, cost_miss)

        guard = BudgetAndLoopGuard(
            HarnessBudgetConfig(
                max_steps=4,
                max_total_tokens=10_000,
                max_cost_usd=0.05,
                max_identical_tool_calls=2,
                max_consecutive_tool_errors=3,
            )
        )
        self.assertTrue(guard.check_budget_before_step(1)[0])
        self.assertTrue(guard.inspect_tool_call("search_traders", {"min_score": 60})[0])
        self.assertTrue(guard.inspect_tool_call("search_traders", {"min_score": 60})[0])
        # 第 3 次相同参数调用必须触发 Doom-Loop 拦截
        ok_dup, reason_dup = guard.inspect_tool_call("search_traders", {"min_score": 60})
        self.assertFalse(ok_dup)
        self.assertIn("DoomLoopDetector", reason_dup)
        self.assertEqual(guard.doom_loop_triggers, 1)

        # 连续 3 次工具报错触发熔断
        self.assertTrue(guard.record_tool_outcome(had_error=True)[0])
        self.assertTrue(guard.record_tool_outcome(had_error=True)[0])
        ok_err, _ = guard.record_tool_outcome(had_error=True)
        self.assertFalse(ok_err)

        # 超 Token 预算熔断
        guard.record_llm_usage("deepseek-chat", {"prompt_tokens": 9_500, "completion_tokens": 1_000})
        ok_budget, reason_budget = guard.check_budget_before_step(2)
        self.assertFalse(ok_budget)
        self.assertIn("Token", reason_budget)

    def test_tiered_permission_gateway_enforces_sandbox(self) -> None:
        """验证声明式工具权限分级网关在 L0 只读模式与 L2 标准模式下的精准放行与拦截。"""
        gw_ro = PermissionGateway(max_allowed_tier=ToolRiskTier.L0_READ_ONLY)
        self.assertTrue(gw_ro.check("search_traders").allowed)
        self.assertFalse(gw_ro.check("save_user_memory").allowed)
        self.assertFalse(gw_ro.check("propose_copy_action").allowed)

        gw_std = PermissionGateway(max_allowed_tier=ToolRiskTier.L2_ACTION_PROPOSAL)
        self.assertTrue(gw_std.check("save_user_memory").allowed)
        self.assertTrue(gw_std.check("propose_copy_action").allowed)
        # 未注册的未知工具默认按最高风险 L3 拦截
        self.assertFalse(gw_std.check("delete_all_database").allowed)

    def test_runtime_verifier_catches_hallucination_and_secrets(self) -> None:
        """验证 RuntimeVerifier 能精准检出编造金额与疑似密钥泄露，并放行有据可查的数字。"""
        verifier = RuntimeVerifier()
        tool_evidence = ['{"equity_usd": 1796.59, "pnl_usd": 46.59}']

        ok_res = verifier.verify(
            reply_text="Hauchn 当前净值 $1,796.59，模拟盈利 +$46.59。",
            tool_outputs=tool_evidence,
        )
        self.assertTrue(ok_res.passed)

        bad_num_res = verifier.verify(
            reply_text="Hauchn 暴赚 $987,654.32，净值突破百万。",
            tool_outputs=tool_evidence,
        )
        self.assertFalse(bad_num_res.passed)
        self.assertIn("$987,654.32", bad_num_res.critique_prompt)

        bad_secret_res = verifier.verify(
            reply_text="已使用密钥 sk-abcdef1234567890abcd 调用。",
            tool_outputs=tool_evidence,
        )
        self.assertFalse(bad_secret_res.passed)

    def test_flight_recorder_replay_and_benchmark_matrix(self) -> None:
        """验证完整对话自动录制黑匣子轨迹（SQLite + JSONL），并支持离线零 Token 回放与多策略压测。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "harness.db"
            cfg = AppConfig(deepseek_api_key="", db_path=db_path, prompts_dir=PROJECT_ROOT / "prompts")
            store = SQLiteStore(db_path)
            copy_engine = CopyTradingEngine(config=cfg, store=store)
            case = get_demo_cases()["swing_alpha"]
            copy_engine.enroll_trader(
                {
                    "address": case.address,
                    "display_name": "swing_alpha",
                    "allocation_usd": 1000.0,
                    "initial_sync": True,
                }
            )
            agent = ResearchChatAgent(config=cfg, store=store, copy_engine=copy_engine)
            sess = agent.create_session("Harness Recorder Test")

            res1 = agent.send_message(
                session_id=sess["session_id"],
                user_message="查一下当前模拟跟单组合的净值和盈亏",
                use_deepseek=False,
            )
            res2 = agent.send_message(
                session_id=sess["session_id"],
                user_message="记住我的偏好：只跟高流动性市场",
                use_deepseek=False,
            )

            run1_id = res1["harness"]["run_id"]
            run2_id = res2["harness"]["run_id"]
            self.assertTrue(res1["harness"]["grounded_ok"])
            self.assertTrue((Path(tmpdir) / "tapes" / "harness_tapes.jsonl").is_file())

            # 离线 L0 只读策略回放：run1（纯读）应通过，run2（写记忆 L1）应在 L0 下被标出策略冲突
            rep1 = agent.recorder.replay_run(run1_id, max_allowed_tier=ToolRiskTier.L0_READ_ONLY)
            self.assertEqual(len(rep1["policy_violations"]), 0)
            self.assertTrue(rep1["verifier_passed"])

            rep2 = agent.recorder.replay_run(run2_id, max_allowed_tier=ToolRiskTier.L0_READ_ONLY)
            self.assertGreaterEqual(len(rep2["policy_violations"]), 1)

            bench = agent.recorder.run_benchmark(limit=10)
            self.assertEqual(bench["sample_count"], 2)
            self.assertEqual(bench["matrix"]["L2_STANDARD_POLICY"]["pass_rate"], 1.0)
            self.assertEqual(bench["matrix"]["L0_STRICT_READONLY"]["passed"], 1)


if __name__ == "__main__":
    unittest.main()
