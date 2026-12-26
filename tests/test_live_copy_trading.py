"""真实跟单模块（Live Copy-Trading）单元测试：一键同比例同步、额度硬熔断、4h 复盘与 Kill Switch。"""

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
from polymarket_agent.copy_trading.engine import CopyTradingEngine
from polymarket_agent.copy_trading.scheduler import CopyReviewScheduler
from polymarket_agent.live_trading.engine import LiveCopyTradingEngine
from polymarket_agent.storage.sqlite_store import SQLiteStore
from polymarket_agent.web.server import create_web_server


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestLiveCopyTrading(unittest.TestCase):
    """验证真实跟单全链路：模拟盘一键同比例同步、最大额度/日额度硬熔断、4h 复盘与 Web 接口。"""

    def setUp(self) -> None:
        """为每条测试初始化独立 SQLite 与模拟/真实双引擎。"""
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "live_test.db"
        self.config = AppConfig(
            deepseek_api_key="",
            db_path=self.db_path,
            prompts_dir=PROJECT_ROOT / "prompts",
        )
        self.store = SQLiteStore(self.db_path)
        self.paper_engine = CopyTradingEngine(config=self.config, store=self.store)
        self.live_engine = LiveCopyTradingEngine(config=self.config, store=self.store)

    def tearDown(self) -> None:
        """清理临时目录。"""
        self._tmpdir.cleanup()

    def _create_paper_sub(self) -> dict[str, Any]:
        """创建一条基准模拟跟单（1000 USD、仓位上限 10%、回撤熔断 15%、避开 Crypto）。"""
        return self.paper_engine.enroll_trader(
            {
                "demo_key": "swing_alpha",
                "address": "0x1111111111111111111111111111111111111111",
                "display_name": "swing_alpha",
                "allocation_usd": 1000.0,
                "max_position_pct": 10.0,
                "max_delay_seconds": 45,
                "max_slippage_cents": 0.02,
                "stop_loss_pct": 0.25,
                "max_drawdown_stop_pct": 0.15,
                "avoid_categories": ["Crypto"],
                "review_interval_hours": 4.0,
                "initial_sync": False,
            }
        )

    def test_promote_from_paper_requires_budget_and_scales_proportionally(self) -> None:
        """验证从模拟跟单一键同步到真实跟单时，强制要求最大额度且严格按比例缩放策略参数。"""
        paper = self._create_paper_sub()

        # 未提供最大使用金额额度必须报错
        with self.assertRaises(ValueError):
            self.live_engine.promote_from_paper(paper["sub_id"], {"execution_mode": "dry_run"})

        # 额度低于 10 USD 必须报错
        with self.assertRaises(ValueError):
            self.live_engine.promote_from_paper(
                paper["sub_id"], {"max_usage_budget_usd": 5.0, "execution_mode": "dry_run"}
            )

        # 从模拟 $1000 同步到真实最大额度 $200 -> 缩放比例 20%，单笔从 $100 同比例缩为 $20
        live = self.live_engine.promote_from_paper(
            paper["sub_id"],
            {
                "max_usage_budget_usd": 200.0,
                "daily_cap_ratio": 0.5,
                "execution_mode": "dry_run",
                "initial_sync": False,
            },
        )
        self.assertEqual(live["source_paper_sub_id"], paper["sub_id"])
        self.assertAlmostEqual(live["scale_ratio"], 0.2, places=4)
        self.assertEqual(live["max_usage_budget_usd"], 200.0)
        self.assertEqual(live["max_order_usd"], 20.0)
        self.assertEqual(live["daily_spend_cap_usd"], 100.0)
        self.assertEqual(live["max_position_pct"], 10.0)
        self.assertEqual(live["max_delay_seconds"], 45)
        self.assertEqual(live["max_slippage_cents"], 0.02)
        self.assertEqual(live["stop_loss_pct"], 0.25)
        self.assertEqual(live["max_drawdown_stop_pct"], 0.15)
        self.assertEqual(live["avoid_categories"], ["Crypto"])

        # 未配置私钥/SDK 时不允许直接强开 live_clob
        with self.assertRaises(ValueError):
            self.live_engine.promote_from_paper(
                paper["sub_id"],
                {"max_usage_budget_usd": 200.0, "execution_mode": "live_clob", "initial_sync": False},
            )

    def test_hard_budget_cap_and_daily_cap_block_overspending(self) -> None:
        """验证最大使用金额额度与单日限额硬拦截：绝不超花，超额单记为 BLOCKED_DAILY_CAP/BLOCKED_BUDGET_CAP。"""
        paper = self._create_paper_sub()
        # 总额度 $50，单笔 $20（按 40% 设不支持，仓位 10% -> 但先改为 25% 让单笔 = $12.50，日限额 = $25）
        live = self.live_engine.promote_from_paper(
            paper["sub_id"],
            {
                "max_usage_budget_usd": 50.0,
                "daily_cap_ratio": 0.5,  # 日上限 $25
                "execution_mode": "dry_run",
                "initial_sync": False,
            },
        )
        # 调高仓位比例至 25% -> 单笔自动同比例重算为 $12.50
        self.live_engine.update_params(live["live_sub_id"], {"max_position_pct": 25.0})
        updated = self.store.get_live_subscription(live["live_sub_id"])
        assert updated is not None
        self.assertEqual(updated["max_order_usd"], 12.5)
        self.assertEqual(updated["daily_spend_cap_usd"], 25.0)

        now = int(time.time())
        signals = [
            {
                "source_trade_id": f"sig_{i}",
                "condition_id": f"cond_{i}",
                "asset_id": f"asset_{i}",
                "market_title": f"Macro Market #{i}",
                "category": "Macro",
                "outcome": "Yes",
                "side": "BUY",
                "trader_price": 0.50,
                "limit_price": 0.51,
                "pnl_ratio": 0.05,
                "trade_ts": now + i,
            }
            for i in range(4)
        ]
        res = self.live_engine.sync_subscription(live["live_sub_id"], injected_signals=signals)
        # 前 2 笔用满日上限 $25（$12.50 * 2），第 3、4 笔必须被 BLOCKED_DAILY_CAP 拦截
        self.assertEqual(res["spent_delta_usd"], 25.0)
        orders = self.store.list_live_orders(live["live_sub_id"])
        statuses = [o["status"] for o in orders]
        self.assertEqual(statuses.count("DRY_RUN_FILLED"), 2)
        self.assertEqual(statuses.count("BLOCKED_DAILY_CAP"), 2)

        # 放宽日限额到 $50 后再发 4 笔，最多再花 $25（累计正好 $50），后续必须触发 BLOCKED_BUDGET_CAP
        self.live_engine.update_params(live["live_sub_id"], {"daily_spend_cap_usd": 50.0})
        more_signals = [
            {
                "source_trade_id": f"sig_more_{i}",
                "condition_id": f"cond_m_{i}",
                "asset_id": f"asset_m_{i}",
                "market_title": f"Politics Market #{i}",
                "category": "Politics",
                "outcome": "Yes",
                "side": "BUY",
                "trader_price": 0.50,
                "limit_price": 0.51,
                "pnl_ratio": 0.02,
                "trade_ts": now + 100 + i,
            }
            for i in range(4)
        ]
        res2 = self.live_engine.sync_subscription(live["live_sub_id"], injected_signals=more_signals)
        self.assertEqual(res2["spent_delta_usd"], 25.0)
        sub_after = self.store.get_live_subscription(live["live_sub_id"])
        assert sub_after is not None
        self.assertEqual(sub_after["spent_usd"], 50.0)
        self.assertEqual(sub_after["remaining_budget_usd"], 0.0)
        all_orders = self.store.list_live_orders(live["live_sub_id"])
        self.assertEqual([o["status"] for o in all_orders].count("BLOCKED_BUDGET_CAP"), 2)

        # 额度耗尽时触发 4h AI 复盘 -> 必须强制 PAUSE 且不得调高最大额度
        rev = self.live_engine.run_ai_review(live["live_sub_id"], use_deepseek=False)
        self.assertEqual(rev["action"], "PAUSE")
        self.assertEqual(rev["subscription"]["status"], "paused")
        self.assertEqual(rev["subscription"]["max_usage_budget_usd"], 50.0)

    def test_4h_scheduler_reviews_live_subscriptions_and_kill_switch(self) -> None:
        """验证 4 小时后台调度器同样巡检真实跟单、推进下一次复盘时间，并支持全局一键紧急止停。"""
        paper = self._create_paper_sub()
        live = self.live_engine.promote_from_paper(
            paper["sub_id"],
            {"max_usage_budget_usd": 300.0, "execution_mode": "dry_run", "initial_sync": False},
        )
        live_id = live["live_sub_id"]
        past = int(time.time()) - 120
        self.store.update_live_subscription(live_id, {"next_review_at": past})

        scheduler = CopyReviewScheduler(
            engine=self.paper_engine,
            live_engine=self.live_engine,
            poll_interval_seconds=5.0,
            use_deepseek=False,
        )
        # 避免模拟盘也到期干扰断言，只让真实盘到期
        self.store.update_copy_subscription(paper["sub_id"], {"next_review_at": int(time.time()) + 14400})

        executed = scheduler.run_due_once()
        self.assertEqual(len(executed), 1)
        self.assertEqual(executed[0]["live_sub_id"], live_id)
        self.assertEqual(executed[0]["trigger_type"], "scheduled_4h")
        self.assertEqual(scheduler.get_status()["total_live_auto_reviews"], 1)

        refreshed = self.store.get_live_subscription(live_id)
        assert refreshed is not None
        self.assertGreater(refreshed["next_review_at"], int(time.time()) + 10000)

        # 测试全局一键紧急止停（Kill Switch）
        ks = self.live_engine.emergency_stop_all(reason="极端行情紧急止停")
        self.assertEqual(ks["paused_count"], 1)
        after_ks = self.store.get_live_subscription(live_id)
        assert after_ks is not None
        self.assertEqual(after_ks["status"], "paused")
        self.assertIn("紧急止停", after_ks["stop_reason"])

    def test_live_web_api_promote_preview_review_and_kill_switch(self) -> None:
        """验证真实跟单全部 Web REST API（预览/一键同步/总览/修改额度/AI 复盘/紧急止停）。"""
        server = create_web_server(
            config=self.config,
            host="127.0.0.1",
            port=0,
            store=self.store,
            start_scheduler=False,
        )
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def http_json(path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
                """发送本地测试 HTTP JSON 请求。"""
                data = json.dumps(body).encode("utf-8") if body is not None else None
                req = urllib.request.Request(
                    f"{base}{path}",
                    data=data,
                    headers={"Content-Type": "application/json"} if data is not None else {},
                    method="POST" if data is not None else "GET",
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            paper = self._create_paper_sub()

            # 1. 同比例预览
            st, prev = http_json(
                "/api/live/promote/preview",
                {"paper_sub_id": paper["sub_id"], "max_usage_budget_usd": 250.0, "daily_cap_ratio": 0.4},
            )
            self.assertEqual(st, 200)
            self.assertAlmostEqual(prev["scale_ratio"], 0.25, places=4)
            self.assertEqual(prev["max_order_usd"], 25.0)
            self.assertEqual(prev["daily_spend_cap_usd"], 100.0)

            # 2. 一键同步
            st, created = http_json(
                "/api/live/promote",
                {
                    "paper_sub_id": paper["sub_id"],
                    "max_usage_budget_usd": 250.0,
                    "daily_cap_ratio": 0.4,
                    "execution_mode": "dry_run",
                    "initial_sync": False,
                },
            )
            self.assertEqual(st, 201)
            live_id = created["live_sub_id"]

            # 3. 概览与手动调整额度（自动同比例重算单笔上限）
            st, ov = http_json("/api/live/overview")
            self.assertEqual(st, 200)
            self.assertEqual(ov["summary"]["total_budget_usd"], 250.0)

            st, upd = http_json(f"/api/live/subscriptions/{live_id}/params", {"max_usage_budget_usd": 500.0})
            self.assertEqual(st, 200)
            self.assertEqual(upd["max_order_usd"], 50.0)
            self.assertEqual(upd["daily_spend_cap_usd"], 200.0)

            # 4. 手动 AI 复盘 & 全局止停
            st, rev = http_json(f"/api/live/subscriptions/{live_id}/review", {"use_deepseek": False})
            self.assertEqual(st, 200)
            self.assertEqual(rev["action"], "KEEP")

            st, ks = http_json("/api/live/emergency-stop", {"reason": "test stop"})
            self.assertEqual(st, 200)
            self.assertEqual(ks["paused_count"], 1)
        finally:
            server.copy_scheduler.stop()
            server.live_engine.stop_account_cache_refresher()
            server.shutdown()
            server.task_manager.shutdown()
            server.server_close()

    def test_account_balance_5m_cache_and_fault_retention(self) -> None:
        """验证当前真实账号余额与持仓价值的 5 分钟缓存机制及异常保留上次有效值能力。"""

        class _FakeExecutor:
            """用于测试缓存行为的伪执行器。"""

            def __init__(self) -> None:
                """初始化调用计数与故障开关。"""
                self.calls = 0
                self.fail_next = False

            def get_status(self) -> dict[str, Any]:
                """返回伪就绪状态。"""
                return {
                    "sdk_backend": "polymarket-client",
                    "sdk_installed": True,
                    "private_key_configured": True,
                    "signature_type": "poly1271",
                    "funder_address_masked": "0x5a1e64...704E",
                    "clob_host": "https://clob.polymarket.com",
                    "chain_id": 137,
                    "ready_for_live_clob": True,
                    "missing_requirements": [],
                }

            def fetch_account_snapshot(self) -> dict[str, Any]:
                """按开关返回模拟余额快照或模拟临时网络异常。"""
                self.calls += 1
                if self.fail_next:
                    return {
                        "available": False,
                        "wallet_address_masked": "0x5a1e64...704E",
                        "signature_type": "poly1271",
                        "cash_usd": None,
                        "position_value_usd": None,
                        "total_equity_usd": None,
                        "updated_at": int(time.time()),
                        "error": "transient timeout",
                    }
                return {
                    "available": True,
                    "wallet_address_masked": "0x5a1e64...704E",
                    "signature_type": "poly1271",
                    "cash_usd": 312.5,
                    "position_value_usd": 487.5,
                    "total_equity_usd": 800.0,
                    "updated_at": int(time.time()),
                    "error": "",
                }

        fake_ex = _FakeExecutor()
        eng = LiveCopyTradingEngine(
            config=self.config,
            store=self.store,
            executor=fake_ex,  # type: ignore[arg-type]
            account_cache_ttl_seconds=300.0,
        )
        # 读取缓存不触发实时网络调用
        init_snap = eng.get_cached_account_snapshot()
        self.assertEqual(fake_ex.calls, 0)
        self.assertEqual(init_snap["cache_ttl_seconds"], 300)

        # 触发一次刷新后缓存命中且总览秒返
        refreshed = eng.refresh_account_snapshot_now()
        self.assertEqual(fake_ex.calls, 1)
        self.assertTrue(refreshed["available"])
        self.assertEqual(refreshed["cash_usd"], 312.5)
        self.assertEqual(refreshed["position_value_usd"], 487.5)
        self.assertEqual(refreshed["total_equity_usd"], 800.0)

        ov = eng.get_portfolio_overview()
        self.assertEqual(fake_ex.calls, 1)  # get_portfolio_overview 不再实时查网
        self.assertEqual(ov["account_snapshot"]["total_equity_usd"], 800.0)

        # 下一次刷新遇临时网络错误时，保留上次有效余额与持仓数值
        fake_ex.fail_next = True
        retained = eng.refresh_account_snapshot_now()
        self.assertEqual(retained["cash_usd"], 312.5)
        self.assertEqual(retained["position_value_usd"], 487.5)
        self.assertIn("transient timeout", retained["error"])


if __name__ == "__main__":
    unittest.main()
