"""智能模拟跟单、每 4 小时 AI 自动复盘调参与硬熔断护栏单元测试。"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from polymarket_agent.config import AppConfig
from polymarket_agent.copy_trading.engine import CopyTradingEngine
from polymarket_agent.copy_trading.scheduler import CopyReviewScheduler
from polymarket_agent.demo_data import get_demo_cases
from polymarket_agent.prompts.loader import load_prompt_template, parse_copy_review_json
from polymarket_agent.storage.sqlite_store import SQLiteStore


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestSmartCopyTrading(unittest.TestCase):
    """验证模拟跟单入池、滑点/板块风控、4 小时 AI 自动调参、硬熔断停止与手动采纳闭环。"""

    def setUp(self) -> None:
        """创建独立临时 SQLite 数据库与模拟跟单引擎实例。"""
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "copy_test.db"
        self.config = AppConfig(
            deepseek_api_key="",
            db_path=self.db_path,
            prompts_dir=PROJECT_ROOT / "prompts",
        )
        self.store = SQLiteStore(self.db_path)
        self.engine = CopyTradingEngine(config=self.config, store=self.store)
        self.cases = get_demo_cases()

    def tearDown(self) -> None:
        """清理测试临时目录。"""
        self._tmpdir.cleanup()

    def test_enroll_and_initial_sync_creates_paper_orders(self) -> None:
        """验证将分析好的交易员加入模拟跟单后会自动建账并同步初始模拟成交。"""
        case = self.cases["swing_alpha"]
        detail = self.engine.enroll_trader(
            {
                "address": case.address,
                "display_name": "swing_alpha",
                "allocation_usd": 1000.0,
                "max_position_pct": 5.0,
                "max_delay_seconds": 60,
                "review_interval_hours": 4.0,
                "auto_apply_ai": True,
            }
        )
        self.assertEqual(detail["status"], "active")
        self.assertEqual(detail["source"], "demo")
        self.assertGreaterEqual(len(detail["orders"]), 2)
        self.assertGreater(detail["equity_usd"], 1000.0)

    def test_drift_triggers_ai_adjust_params_and_auto_apply(self) -> None:
        """验证交易员策略漂移去买亏损 Crypto 板块时，AI 复盘自动触发 `ADJUST_PARAMS` 并更新黑名单。"""
        case = self.cases["swing_alpha"]
        detail = self.engine.enroll_trader(
            {
                "address": case.address,
                "display_name": "swing_alpha",
                "allocation_usd": 1000.0,
                "max_position_pct": 8.0,
                "max_slippage_cents": 0.03,
                "avoid_categories": [],
                "auto_apply_ai": True,
                "initial_sync": False,
            }
        )
        sub_id = detail["sub_id"]
        self.engine.sync_subscription(sub_id, scenario="drift_category")

        res = self.engine.run_ai_review(
            sub_id,
            trigger_type="manual",
            use_deepseek=False,
            sync_before_review=False,
        )
        self.assertEqual(res["review"]["action"], "ADJUST_PARAMS")
        self.assertTrue(res["review"]["applied"])
        self.assertIn("Crypto", res["subscription"]["avoid_categories"])

        # 再次出现 Crypto 成交时应被新参数直接黑名单拦截
        self.engine.sync_subscription(sub_id, scenario="drift_category")
        orders = self.store.list_copy_orders(sub_id)
        skipped_cats = [o for o in orders if o["status"] == "SKIPPED_AVOID_CATEGORY"]
        self.assertGreaterEqual(len(skipped_cats), 2)

    def test_severe_drawdown_triggers_circuit_breaker_stop(self) -> None:
        """验证大幅回撤触发最大回撤熔断线时，系统强制停止模拟跟单并置为 `stopped`。"""
        case = self.cases["swing_alpha"]
        detail = self.engine.enroll_trader(
            {
                "address": case.address,
                "display_name": "swing_alpha",
                "allocation_usd": 1000.0,
                "max_position_pct": 20.0,
                "stop_loss_pct": 0.50,
                "max_drawdown_stop_pct": 0.10,
                "auto_apply_ai": False,  # 即使关闭自动执行，硬熔断也必须强制 STOP
                "initial_sync": False,
            }
        )
        sub_id = detail["sub_id"]
        self.engine.sync_subscription(sub_id, scenario="severe_drawdown")

        res = self.engine.run_ai_review(
            sub_id,
            trigger_type="scheduled_4h",
            use_deepseek=False,
            sync_before_review=False,
        )
        self.assertEqual(res["review"]["action"], "STOP")
        self.assertTrue(res["review"]["applied"])
        self.assertEqual(res["subscription"]["status"], "stopped")
        self.assertGreaterEqual(res["subscription"]["max_drawdown_pct"], 0.10)

    def test_4h_scheduler_runs_due_subscriptions_and_advances_next_review(self) -> None:
        """验证每 4 小时后台调度器在到期时自动触发复盘，并向后推进下一个 4 小时窗口。"""
        case = self.cases["politics_specialist"]
        detail = self.engine.enroll_trader(
            {
                "address": case.address,
                "display_name": "politics_specialist",
                "allocation_usd": 1000.0,
                "review_interval_hours": 4.0,
                "initial_sync": True,
            }
        )
        sub_id = detail["sub_id"]
        scheduler = CopyReviewScheduler(self.engine, poll_interval_seconds=10.0, use_deepseek=False)

        # 未到 4 小时不应触发
        ran_early = scheduler.run_due_once(now_ts=int(time.time()) + 3600)
        self.assertEqual(len(ran_early), 0)

        # 模拟快进 4 小时 + 60 秒后自动触发一次复盘
        future_ts = int(detail["next_review_at"]) + 60
        ran_due = scheduler.run_due_once(now_ts=future_ts)
        self.assertEqual(len(ran_due), 1)
        self.assertEqual(ran_due[0]["review"]["trigger_type"], "scheduled_4h")
        self.assertEqual(scheduler.get_status()["total_auto_reviews"], 1)

        updated = self.store.get_copy_subscription(sub_id)
        self.assertGreater(updated["next_review_at"], int(time.time()) + 3 * 3600)

    def test_manual_approval_flow_and_prompt_guardrail(self) -> None:
        """验证关闭 `auto_apply_ai` 后的手动采纳流程，以及 `copy_review_v1` 模板加载与熔断护栏。"""
        tpl = load_prompt_template(PROJECT_ROOT / "prompts", "copy_review", "v1")
        self.assertEqual(tpl.version, "v1")

        # 校验硬熔断护栏：即便 LLM 返回 KEEP，触发熔断时必须强制改为 STOP
        fake_llm_keep = json.dumps(
            {
                "action": "KEEP",
                "summary": "Looks okay",
                "drift_signals": [],
                "recommended_params": {"max_position_pct": 99.0},
                "confidence": "HIGH",
            }
        )
        parsed = parse_copy_review_json(
            fake_llm_keep,
            {
                "max_position_pct": 5.0,
                "max_delay_seconds": 60,
                "max_slippage_cents": 0.025,
                "stop_loss_pct": 0.30,
                "max_drawdown_stop_pct": 0.15,
                "avoid_categories": [],
            },
            force_stop_reason="回撤超过 15% 硬熔断",
        )
        self.assertEqual(parsed["action"], "STOP")
        self.assertEqual(parsed["recommended_params"]["max_position_pct"], 25.0)

        # 关闭自动生效 -> 产生待采纳建议 -> 手动采纳生效
        case = self.cases["swing_alpha"]
        detail = self.engine.enroll_trader(
            {
                "address": case.address,
                "display_name": "swing_manual",
                "allocation_usd": 1000.0,
                "avoid_categories": [],
                "auto_apply_ai": False,
                "initial_sync": False,
            }
        )
        sub_id = detail["sub_id"]
        self.engine.sync_subscription(sub_id, scenario="drift_category")
        res = self.engine.run_ai_review(sub_id, trigger_type="manual", use_deepseek=False, sync_before_review=False)
        self.assertEqual(res["review"]["action"], "ADJUST_PARAMS")
        self.assertFalse(res["review"]["applied"])
        self.assertEqual(res["subscription"]["avoid_categories"], [])

        applied_detail = self.engine.apply_review_decision(sub_id, res["review"]["id"])
        self.assertIn("Crypto", applied_detail["avoid_categories"])
        self.assertTrue(applied_detail["reviews"][0]["applied"])


if __name__ == "__main__":
    unittest.main()
