"""Automated unit and eval tests for V0 Polymarket trader research agent."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from polymarket_agent.config import AppConfig, CopyConstraints
from polymarket_agent.demo_data import get_demo_cases
from polymarket_agent.prompts.loader import load_prompt_template, parse_llm_profile
from polymarket_agent.storage.sqlite_store import SQLiteStore
from polymarket_agent.workflows.inspect_trader import (
    format_report_markdown,
    run_trader_inspection_from_data,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestV0Pipeline(unittest.TestCase):
    """V0 交易员调研助手核心链路单元测试与风控回归测试套件。"""

    def setUp(self) -> None:
        """为每条测试用例准备独立的临时 SQLite 数据库与离线样例数据。"""
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test.db"
        self.config = AppConfig(
            deepseek_api_key="",
            db_path=self.db_path,
            prompts_dir=PROJECT_ROOT / "prompts",
        )
        self.cases = get_demo_cases()

    def tearDown(self) -> None:
        """清理当前测试创建的临时目录与 SQLite 文件。"""
        self._tmpdir.cleanup()

    def test_swing_alpha_passes_and_scores_high(self) -> None:
        """验证优质波段交易员通过全部硬风控、获得高分并正确渲染 Markdown 报告。"""
        case = self.cases["swing_alpha"]
        report = run_trader_inspection_from_data(
            address=case.address,
            trades=case.trades,
            open_positions=case.open_positions,
            closed_positions=case.closed_positions,
            price_histories=case.price_histories,
            config=self.config,
            constraints=CopyConstraints(sim_delay_seconds=60),
            use_llm=True,
            use_mock_llm=True,
            reference_now_ts=case.reference_now_ts,
        )
        self.assertTrue(report.metrics.filter_verdict.passed)
        self.assertEqual(report.metrics.filter_verdict.tag, "COPYABLE")
        self.assertGreaterEqual(report.metrics.copyability_score, 70.0)
        self.assertGreater(report.metrics.delay_retention_ratio, 0.80)
        self.assertIsNotNone(report.llm_profile)
        self.assertEqual(report.llm_profile.verdict, "RECOMMEND")

        md = format_report_markdown(report)
        self.assertIn("Polymarket 交易员跟单体检报告", md)
        self.assertIn("COPYABLE", md)

    def test_mm_bot_is_hard_rejected(self) -> None:
        """验证双边挂单做市机器人会被硬拦截为 `MM_BOT` 且无法获得推荐。"""
        case = self.cases["mm_bot"]
        report = run_trader_inspection_from_data(
            address=case.address,
            trades=case.trades,
            open_positions=case.open_positions,
            closed_positions=case.closed_positions,
            price_histories=case.price_histories,
            config=self.config,
            use_llm=True,
            use_mock_llm=True,
            reference_now_ts=case.reference_now_ts,
        )
        self.assertFalse(report.metrics.filter_verdict.passed)
        self.assertEqual(report.metrics.filter_verdict.tag, "MM_BOT")
        self.assertLessEqual(report.metrics.copyability_score, 45.0)
        self.assertEqual(report.llm_profile.verdict, "AVOID")

    def test_lottery_whale_is_hard_rejected(self) -> None:
        """验证低样本、高利润集中度的一次性彩票大户会被拦截为 `ONE_HIT_LOTTERY`。"""
        case = self.cases["lottery_whale"]
        report = run_trader_inspection_from_data(
            address=case.address,
            trades=case.trades,
            open_positions=case.open_positions,
            closed_positions=case.closed_positions,
            price_histories=case.price_histories,
            config=self.config,
            use_llm=True,
            use_mock_llm=True,
            reference_now_ts=case.reference_now_ts,
        )
        self.assertFalse(report.metrics.filter_verdict.passed)
        self.assertEqual(report.metrics.filter_verdict.tag, "ONE_HIT_LOTTERY")
        self.assertGreater(report.metrics.top_market_profit_share, 0.90)
        self.assertEqual(report.llm_profile.verdict, "AVOID")

    def test_news_sniper_fails_latency_decay_filter(self) -> None:
        """验证原收益为正但 60s 延迟后转亏的抢新闻账号会被拦截为 `HIGH_SLIPPAGE`。"""
        case = self.cases["news_sniper"]
        report = run_trader_inspection_from_data(
            address=case.address,
            trades=case.trades,
            open_positions=case.open_positions,
            closed_positions=case.closed_positions,
            price_histories=case.price_histories,
            config=self.config,
            constraints=CopyConstraints(sim_delay_seconds=60),
            use_llm=True,
            use_mock_llm=True,
            reference_now_ts=case.reference_now_ts,
        )
        self.assertFalse(report.metrics.filter_verdict.passed)
        self.assertEqual(report.metrics.filter_verdict.tag, "HIGH_SLIPPAGE")
        self.assertGreater(report.metrics.total_pnl_usd, 0)
        self.assertLessEqual(report.metrics.delayed_total_pnl_usd, 0)

    def test_prompt_guardrail_overrides_bad_llm_recommendation(self) -> None:
        """验证即使模型违规输出 `RECOMMEND`，硬风控护栏也会强制改写为 `AVOID`。"""
        bad_llm_json = json.dumps(
            {
                "verdict": "RECOMMEND",
                "style_summary": "High PnL bot",
                "edge_hypothesis": "Makes money fast",
                "strengths": ["Big PnL"],
                "red_flags": [],
                "copy_advice": {"suitable_for_manual_copy": True},
                "confidence": "HIGH",
            }
        )
        profile = parse_llm_profile(
            bad_llm_json,
            prompt_version="v1",
            model="deepseek-chat",
            enforce_filter_rejection=True,
        )
        # Hard guardrail forces AVOID when quant filter rejected the wallet
        self.assertEqual(profile.verdict, "AVOID")

    def test_prompt_template_loads_and_renders(self) -> None:
        """验证版本化 Prompt 模板能正常加载并正确替换变量占位符。"""
        tpl = load_prompt_template(PROJECT_ROOT / "prompts", "trader_profiler", "v1")
        self.assertEqual(tpl.version, "v1")
        msgs = tpl.render_messages({"constraints_json": {"capital_usd": 5000}})
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["role"], "system")
        self.assertIn("5000", msgs[1]["content"])

    def test_sqlite_persists_trades_reports_and_traces(self) -> None:
        """验证成交流水、调研报告与 LLM Trace 日志均能正确持久化到 SQLite。"""
        case = self.cases["swing_alpha"]
        store = SQLiteStore(self.db_path)
        run_trader_inspection_from_data(
            address=case.address,
            trades=case.trades,
            open_positions=case.open_positions,
            closed_positions=case.closed_positions,
            price_histories=case.price_histories,
            config=self.config,
            store=store,
            use_llm=True,
            use_mock_llm=True,
            reference_now_ts=case.reference_now_ts,
        )
        cached_trades = store.get_trades(case.address)
        self.assertEqual(len(cached_trades), len(case.trades))
        reports = store.list_recent_reports(limit=5)
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["tag"], "COPYABLE")
        self.assertEqual(store.count_llm_traces(), 1)


if __name__ == "__main__":
    unittest.main()
