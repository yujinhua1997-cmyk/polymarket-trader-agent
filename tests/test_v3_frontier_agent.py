"""V3 前沿 Agent 技术综合测试：MCP、Skills、Hooks、模型路由、三层 FTS5 记忆、Subagent、GenUI、Trajectory Eval 与崩溃自愈。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from polymarket_agent.chat.router import ModelRouter
from polymarket_agent.config import AppConfig
from polymarket_agent.evals.trajectory_eval import run_trajectory_eval_suite
from polymarket_agent.storage.sqlite_store import SQLiteStore
from polymarket_agent.tasks.manager import TaskManager


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestV3FrontierAgent(unittest.TestCase):
    """覆盖 V3 全部 8 项前沿 Agent 工程技术的回归测试套件。"""

    def test_full_trajectory_eval_suite_passes(self) -> None:
        """验证 6 项 Trajectory Eval（工具路由/零幻觉/Hooks防泄密/Skills/Subagent隔离/确认门禁/MCP协议）全部通过。"""
        results = run_trajectory_eval_suite(PROJECT_ROOT)
        self.assertEqual(len(results), 6)
        for item in results:
            self.assertTrue(item.passed, msg=f"Failed check {item.name}: {item.detail}")

    def test_adaptive_model_router_selects_fast_vs_reasoner(self) -> None:
        """验证自适应模型路由器能区分简单查库与复杂归因对比，并支持手动覆盖模式。"""
        router = ModelRouter(fast_model="deepseek-chat", reasoning_model="deepseek-reasoner")
        r_fast = router.select("查一下 Hauchn 的净值", mode="auto")
        self.assertEqual(r_fast.model, "deepseek-chat")

        r_deep = router.select("深度分析并对比 Hauchn 和 DarthMaul 的组合配置与回撤原因", mode="auto")
        self.assertEqual(r_deep.model, "deepseek-reasoner")

        r_forced = router.select("你好", mode="reasoner")
        self.assertEqual(r_forced.model, "deepseek-reasoner")

    def test_three_layer_memory_hybrid_fts5_search(self) -> None:
        """验证语义、情景与程序三层记忆写入及 FTS5 + 中文二元组混合检索。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            store = SQLiteStore(Path(tmpdir) / "mem.db")
            store.upsert_user_memory(category="preference", mem_key="budget", mem_value="总跟单本金 10000 美元")
            store.add_episodic_memory(
                title="flimsydragon5514 扛单陷阱",
                address="0x4871",
                outcome_tag="AVOID",
                lesson="NBA 大小分出现巨额未实现浮亏，严禁跟单扛单选手",
            )
            store.upsert_procedural_rule(
                rule_key="max_unrealized_ratio",
                rule_text="未实现浮亏超过已实现利润 30% 时直接拒绝跟单",
                confidence=0.92,
            )

            hits = store.search_memories_hybrid("NBA 扛单 未实现浮亏", limit=5)
            layers = {h["layer"] for h in hits}
            self.assertIn("episodic", layers)
            self.assertIn("procedural", layers)

    def test_durable_execution_crash_recovery_resumes_to_review(self) -> None:
        """验证服务崩溃重启后，已存有部分扫描 Checkpoint 的中断任务能自动恢复至 `waiting_review`。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "recover.db"
            cfg = AppConfig(deepseek_api_key="", db_path=db_path, prompts_dir=PROJECT_ROOT / "prompts")
            store = SQLiteStore(db_path)
            store.create_task(
                task_id="scan_crashed_01",
                task_type="batch_scan",
                title="中断恢复测试",
                params={"source": "demo_pool"},
                status="running",
                current_node="analyze_batch",
            )
            store.update_task(
                "scan_crashed_01",
                checkpoint={"candidate_cards": [{"address": "0x1111", "display_name": "demo"}]},
            )

            mgr = TaskManager(config=cfg, store=store)
            try:
                recovered = mgr.recover_interrupted_tasks()
                self.assertIn("scan_crashed_01", recovered)
                task = store.get_task("scan_crashed_01")
                self.assertEqual(task["status"], "waiting_review")
                self.assertEqual(task["current_node"], "human_review")
            finally:
                mgr.shutdown()


if __name__ == "__main__":
    unittest.main()
