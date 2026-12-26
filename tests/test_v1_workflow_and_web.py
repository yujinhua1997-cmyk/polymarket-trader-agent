"""V1 批量海选工作流、Checkpoint 人工复核、取消控制及 Web HTTP/SSE 集成测试。"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from typing import Any

from polymarket_agent.config import AppConfig
from polymarket_agent.storage.sqlite_store import SQLiteStore
from polymarket_agent.web.server import create_web_server


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestV1WorkflowAndWeb(unittest.TestCase):
    """验证 V1 异步任务调度、HITL Checkpoint 恢复、任务取消及 Web REST/SSE 接口。"""

    def setUp(self) -> None:
        """启动绑定随机空闲端口的临时 V1 Web 服务器与独立 SQLite 数据库。"""
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "v1_test.db"
        self.config = AppConfig(
            deepseek_api_key="",
            db_path=self.db_path,
            prompts_dir=PROJECT_ROOT / "prompts",
        )
        self.store = SQLiteStore(self.db_path)
        self.server = create_web_server(
            config=self.config,
            host="127.0.0.1",
            port=0,
            store=self.store,
            start_scheduler=False,
        )
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        """关闭测试服务器、线程池、复盘调度器并清理临时目录。"""
        self.server.copy_scheduler.stop()
        self.server.shutdown()
        self.server.task_manager.shutdown()
        self.server.server_close()
        self._tmpdir.cleanup()

    def _http_json(
        self, path: str, method: str = "GET", body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]:
        """向临时测试服务器发送 HTTP JSON 请求并返回状态码与解析结果。"""
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _wait_for_status(self, task_id: str, targets: set[str], timeout: float = 10.0) -> dict[str, Any]:
        """轮询任务详情直至进入指定目标状态集合之一或超时失败。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            _, task = self._http_json(f"/api/tasks/{task_id}")
            if task["status"] in targets:
                return task
            time.sleep(0.05)
        self.fail(f"Task {task_id} did not reach {targets} within {timeout}s")

    def test_static_dashboard_and_health_endpoint(self) -> None:
        """验证首页 HTML、静态资源和 `/api/health` 接口均可正常返回。"""
        with urllib.request.urlopen(f"{self.base_url}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("Polymarket 跟单交易员调研助手", html)

        status, health = self._http_json("/api/health")
        self.assertEqual(status, 200)
        self.assertIn(health["version"], ("v1", "v2-copy", "v2", "v3"))
        self.assertEqual(len(health["workflow_nodes"]), 5)
        self.assertEqual(len(health["demo_cases"]), 6)

    def test_batch_scan_hitl_checkpoint_sse_and_resume(self) -> None:
        """验证批量海选完整闭环：异步提交 -> SSE 流 -> HITL 暂停 -> 勾选恢复 -> 输出组合对比研报。"""
        status, created = self._http_json(
            "/api/tasks/batch-scan",
            method="POST",
            body={
                "user_goal": "帮我找适合 5000 美元、手动 60 秒延迟跟单的宏观与政治交易员",
                "source": "demo_pool",
                "candidate_limit": 6,
                "sim_delay_seconds": 60,
                "capital_usd": 5000,
                "use_deepseek": False,
                "require_human_review": True,
                "simulate_pacing": False,
            },
        )
        self.assertEqual(status, 202)
        task_id = created["task_id"]

        # 消费 SSE 流直至进入 waiting_review 并收到 task_snapshot
        sse_events: list[str] = []
        with urllib.request.urlopen(f"{self.base_url}/api/tasks/{task_id}/stream", timeout=10) as resp:
            self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
            raw_sse = resp.read().decode("utf-8")
            for line in raw_sse.splitlines():
                if line.startswith("event: "):
                    sse_events.append(line.removeprefix("event: ").strip())

        self.assertIn("waiting_review", sse_events)
        self.assertIn("task_snapshot", sse_events)

        _, paused_task = self._http_json(f"/api/tasks/{task_id}")
        self.assertEqual(paused_task["status"], "waiting_review")
        self.assertEqual(paused_task["current_node"], "human_review")
        rec_addrs = paused_task["checkpoint"]["recommended_addresses"]
        self.assertEqual(len(rec_addrs), 2)

        # 人工复核提交勾选地址，从 Checkpoint 恢复至节点 5
        r_status, _ = self._http_json(
            f"/api/tasks/{task_id}/review",
            method="POST",
            body={"selected_addresses": rec_addrs},
        )
        self.assertEqual(r_status, 202)

        completed_task = self._wait_for_status(task_id, {"completed", "failed"})
        self.assertEqual(completed_task["status"], "completed")
        comp = completed_task["result"]["comparison"]
        self.assertEqual(len(comp["recommended_allocation"]), 2)
        self.assertTrue(comp["executive_summary"])

    def test_cancel_waiting_review_task(self) -> None:
        """验证处于 `waiting_review` 暂停状态的任务可以被用户正常取消。"""
        _, created = self._http_json(
            "/api/tasks/batch-scan",
            method="POST",
            body={
                "source": "demo_pool",
                "candidate_limit": 2,
                "use_deepseek": False,
                "require_human_review": True,
                "simulate_pacing": False,
            },
        )
        task_id = created["task_id"]
        self._wait_for_status(task_id, {"waiting_review"})

        status, cancelled = self._http_json(f"/api/tasks/{task_id}/cancel", method="POST")
        self.assertEqual(status, 200)
        self.assertEqual(cancelled["status"], "cancelled")

    def test_single_inspect_async_endpoint_and_traces(self) -> None:
        """验证单地址异步体检接口以及历史报告、LLM Trace 观测查询接口。"""
        status, created = self._http_json(
            "/api/tasks/single-inspect",
            method="POST",
            body={"demo_key": "swing_alpha", "sim_delay_seconds": 60, "use_deepseek": False},
        )
        self.assertEqual(status, 202)
        done = self._wait_for_status(created["task_id"], {"completed", "failed"})
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["result"]["report"]["metrics"]["filter_verdict"]["tag"], "COPYABLE")

        _, traces = self._http_json("/api/traces")
        self.assertGreaterEqual(len(traces["traces"]), 1)
        _, reports = self._http_json("/api/reports")
        self.assertGreaterEqual(len(reports["reports"]), 1)

    def test_natural_language_intent_drives_source_limit_delay_and_multiboards(self) -> None:
        """验证自然语言海选目标可真正覆盖数据源、人数、资金、延迟与多板块排行榜，而不再锁死样例池。"""
        from polymarket_agent.workflows.batch_workflow import _deterministic_intent_parse

        defaults = {
            "inferred_source": "leaderboard",
            "candidate_limit": 6,
            "capital_usd": 5000.0,
            "sim_delay_seconds": 60,
            "min_median_holding_hours": 2.0,
            "min_market_liquidity_usd": 20000.0,
            "preferred_categories": [],
            "leaderboard_category": "OVERALL",
        }

        # 场景 1：用户真实输入的电竞+体育+2000美元+5秒+20名
        parsed = _deterministic_intent_parse(
            "帮我找适合 2000 美元、手动 5秒延迟跟单、专注电竞和体育板块的顶级交易员20名",
            defaults,
        )
        self.assertEqual(parsed["source"], "leaderboard")
        self.assertEqual(parsed["candidate_limit"], 20)
        self.assertEqual(parsed["capital_usd"], 2000.0)
        self.assertEqual(parsed["sim_delay_seconds"], 5)
        self.assertLessEqual(parsed["min_median_holding_hours"], 1.0)
        self.assertEqual(parsed["preferred_categories"], ["Esports", "Sports"])
        self.assertEqual(parsed["leaderboard_categories"], ["ESPORTS", "SPORTS"])

        # 场景 2：自然语言里直接粘贴 0x 地址 -> 自动切 custom_addresses
        parsed_addr = _deterministic_intent_parse(
            "帮我分析 0x92839e2d4f467ae41dc141913585afad1d474277 这个钱包，15秒自动跟单",
            defaults,
        )
        self.assertEqual(parsed_addr["source"], "custom_addresses")
        self.assertEqual(parsed_addr["sim_delay_seconds"], 15)

        # 场景 3：source=auto 且自然语言明确说“样例池” -> 自动走 demo_pool 并覆盖人数为 4
        status, created = self._http_json(
            "/api/tasks/batch-scan",
            method="POST",
            body={
                "user_goal": "在内置样例池里找前4名、3000美元资金、30秒延迟的交易员",
                "source": "auto",
                "candidate_limit": 10,
                "sim_delay_seconds": 60,
                "capital_usd": 5000,
                "use_deepseek": False,
                "require_human_review": True,
                "simulate_pacing": False,
            },
        )
        self.assertEqual(status, 202)
        paused = self._wait_for_status(created["task_id"], {"waiting_review", "failed"})
        self.assertEqual(paused["status"], "waiting_review")
        pc = paused["checkpoint"]["parsed_constraints"]
        self.assertEqual(pc["effective_source"], "demo_pool")
        self.assertEqual(pc["effective_limit"], 4)
        self.assertEqual(pc["capital_usd"], 3000.0)
        self.assertEqual(pc["sim_delay_seconds"], 30)
        self.assertEqual(len(paused["checkpoint"]["candidate_cards"]), 4)

    def test_recent_activity_and_recent_pnl_constraints_parse_and_filter(self) -> None:
        """验证“近7天必须有交易量、近一个月收益为正”能被意图解析并落入量化硬过滤引擎拦截。"""
        from polymarket_agent.analytics.quant_engine import analyze_trader
        from polymarket_agent.config import CopyConstraints
        from polymarket_agent.demo_data import get_demo_cases
        from polymarket_agent.workflows.batch_workflow import _deterministic_intent_parse

        parsed = _deterministic_intent_parse(
            "帮我找适合 5000 美元、手动 5秒延迟跟单、的任意板块的顶级交易员 40名，高分交易员给我多一点，并且近7天必须有交易量的、近一个月收益为正的。",
            {"candidate_limit": 10, "capital_usd": 5000.0, "sim_delay_seconds": 60},
        )
        self.assertEqual(parsed["candidate_limit"], 40)
        self.assertEqual(parsed["sim_delay_seconds"], 5)
        self.assertEqual(parsed["recent_active_days"], 7)
        self.assertGreaterEqual(parsed["min_recent_volume_usd"], 1.0)
        self.assertEqual(parsed["recent_pnl_days"], 30)
        self.assertTrue(parsed["require_positive_recent_pnl"])
        self.assertTrue(parsed["prefer_high_score"])
        self.assertEqual(parsed["leaderboard_time_period"], "MONTH")

        # 构造量化验证：最近成交后 2 天应通过；最近成交后 10 天（近 7 天无成交）必须触发 INACTIVE_RECENT
        case = get_demo_cases()["swing_alpha"]
        last_trade_ts = max(t.timestamp for t in case.trades)
        strict_cfg = CopyConstraints(
            recent_active_days=7,
            min_recent_volume_usd=1.0,
            recent_pnl_days=30,
            require_positive_recent_pnl=True,
        )
        # 活跃时间基准下应通过
        m_ok, _ = analyze_trader(
            address=case.address,
            trades=case.trades,
            open_positions=case.open_positions,
            closed_positions=case.closed_positions,
            price_histories=case.price_histories,
            constraints=strict_cfg,
            reference_now_ts=last_trade_ts + 2 * 86400,
        )
        self.assertTrue(m_ok.filter_verdict.passed)
        self.assertGreater(m_ok.recent_volume_usd, 0.0)
        self.assertGreater(m_ok.recent_pnl_usd, 0.0)

        # 距离最后成交 10 天后，近 7 天交易量为 0 -> 必须被 INACTIVE_RECENT 拦截
        m_stale, _ = analyze_trader(
            address=case.address,
            trades=case.trades,
            open_positions=case.open_positions,
            closed_positions=case.closed_positions,
            price_histories=case.price_histories,
            constraints=strict_cfg,
            reference_now_ts=last_trade_ts + 10 * 86400,
        )
        self.assertFalse(m_stale.filter_verdict.passed)
        self.assertEqual(m_stale.filter_verdict.tag, "INACTIVE_RECENT")
        self.assertEqual(m_stale.recent_trades_count, 0)

    def test_similar_trader_profile_search_workflow_and_seeds_api(self) -> None:
        """验证批量海选支持通过交易员画像搜索类似交易员：意图解析、排除种子自身、6维打分排序与种子列表接口。"""
        from polymarket_agent.workflows.batch_workflow import _deterministic_intent_parse

        # 1. 自然语言带 0x 地址要求找“类似交易员”时，应设为 similar_to_trader 且 source=leaderboard
        parsed = _deterministic_intent_parse(
            "帮我找和 0x92839e2d4f467ae41dc141913585afad1d474277 画像类似的高分交易员 15 名",
            {"candidate_limit": 10, "capital_usd": 5000.0, "sim_delay_seconds": 60},
        )
        self.assertEqual(parsed["similar_to_trader"], "0x92839e2d4f467ae41dc141913585afad1d474277")
        self.assertEqual(parsed["source"], "leaderboard")
        self.assertEqual(parsed["candidate_limit"], 15)

        # 2. 种子列表接口可用
        st, seeds_res = self._http_json("/api/traders/seeds")
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(seeds_res["seeds"]), 6)

        # 3. 端到端批量相似画像海选：以 swing_alpha 为种子，在样例池中搜最像它的交易员
        status, created = self._http_json(
            "/api/tasks/batch-scan",
            method="POST",
            body={
                "user_goal": "找和 swing_alpha 风格类似的稳健波段交易员",
                "source": "demo_pool",
                "similar_to_address": "swing_alpha",
                "candidate_limit": 6,
                "use_deepseek": False,
                "require_human_review": True,
                "simulate_pacing": False,
            },
        )
        self.assertEqual(status, 202)
        paused = self._wait_for_status(created["task_id"], {"waiting_review", "failed"})
        self.assertEqual(paused["status"], "waiting_review")
        cp = paused["checkpoint"]
        seed_prof = cp.get("seed_trader_profile")
        self.assertIsNotNone(seed_prof)
        self.assertIn("swing_alpha", seed_prof["display_name"])

        cards = cp["candidate_cards"]
        # 6 个样例排除种子自身后应剩 5 位候选人
        self.assertEqual(len(cards), 5)
        self.assertNotIn(seed_prof["address"], [c["address"] for c in cards])

        # 每位候选人都应带有 6 维画像相似度，且同为稳健波段风格的 politics_specialist 排名第 1
        for c in cards:
            sim = c.get("similarity")
            self.assertIsNotNone(sim)
            self.assertGreaterEqual(sim["similarity_score"], 0.0)
            self.assertLessEqual(sim["similarity_score"], 100.0)
            self.assertEqual(len(sim["dimension_scores"]), 6)
            self.assertTrue(len(sim["match_reasons"]) >= 1)

        self.assertIn("politics_specialist", cards[0]["display_name"])
        mm_card = next(c for c in cards if "mm_bot" in c["display_name"])
        self.assertGreater(cards[0]["similarity"]["similarity_score"], mm_card["similarity"]["similarity_score"])


if __name__ == "__main__":
    unittest.main()
