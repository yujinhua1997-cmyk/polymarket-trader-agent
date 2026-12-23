"""Command-line interface for the V0 Polymarket trader research agent."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from polymarket_agent.clients.deepseek import DeepSeekAPIError
from polymarket_agent.clients.polymarket import PolymarketAPIError
from polymarket_agent.config import AppConfig, CopyConstraints
from polymarket_agent.demo_data import get_demo_cases
from polymarket_agent.evals.trajectory_eval import run_trajectory_eval_suite
from polymarket_agent.harness.recorder import FlightRecorder
from polymarket_agent.mcp.server import PolymarketMCPServer
from polymarket_agent.storage.sqlite_store import SQLiteStore
from polymarket_agent.web.server import create_web_server
from polymarket_agent.workflows.inspect_trader import (
    format_report_markdown,
    run_live_trader_inspection,
    run_trader_inspection_from_data,
)


def _build_parser() -> argparse.ArgumentParser:
    """构建命令行参数解析器，注册 `inspect`、`demo`、`eval`、`history` 四个子命令。

    Returns:
        配置完成的 `ArgumentParser` 实例。
    """
    parser = argparse.ArgumentParser(
        prog="pm-agent",
        description="Polymarket 跟单交易员调研助手 Agent (V0 - Python + DeepSeek)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # 1. inspect (live Polymarket + DeepSeek)
    p_inspect = sub.add_parser("inspect", help="在线体检单个 Polymarket 钱包地址")
    p_inspect.add_argument("address", help="Polymarket 代理钱包地址 (0x...)")
    p_inspect.add_argument("--delay", type=int, default=60, help="模拟跟单延迟秒数（默认 60s）")
    p_inspect.add_argument("--capital", type=float, default=5000.0, help="预计跟单资金 USD（默认 5000）")
    p_inspect.add_argument("--no-llm", action="store_true", help="仅跑 Python 量化与风控，不调用 DeepSeek")
    p_inspect.add_argument("--skip-price-history", action="store_true", help="跳过 CLOB 历史价格拉取（更快）")
    p_inspect.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出")

    # 2. demo (offline or live-DeepSeek demo with realistic synthetic traders)
    p_demo = sub.add_parser("demo", help="运行内置典型交易员样例（无需网络即可验证完整链路）")
    p_demo.add_argument(
        "--case",
        choices=[
            "swing_alpha",
            "politics_specialist",
            "mm_bot",
            "lottery_whale",
            "news_sniper",
            "low_liq_niche",
        ],
        default="swing_alpha",
        help="选择测试样例类型（默认 swing_alpha）",
    )
    p_demo.add_argument("--delay", type=int, default=60, help="模拟跟单延迟秒数（默认 60s）")
    p_demo.add_argument(
        "--live-deepseek",
        action="store_true",
        help="对内置样例调用真实 DeepSeek API（需在 .env 配置 DEEPSEEK_API_KEY）",
    )
    p_demo.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 格式输出")

    # 3. eval (regression check across all 4 archetypes)
    sub.add_parser("eval", help="运行 4 类典型交易员回归评测，校验风控过滤与护栏")

    # 4. history (inspect saved SQLite reports)
    p_hist = sub.add_parser("history", help="查看本地 SQLite 已保存的历史体检记录")
    p_hist.add_argument("--limit", type=int, default=10, help="展示条数（默认 10）")

    # 5. serve (V3 Web Dashboard + REST + SSE server)
    p_serve = sub.add_parser("serve", help="启动 V3 可视化 Web 研究台与异步工作流服务")
    p_serve.add_argument("--host", default="127.0.0.1", help="监听主机地址（默认 127.0.0.1）")
    p_serve.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")

    # 6. mcp (Model Context Protocol stdio server)
    sub.add_parser("mcp", help="以标准 MCP (JSON-RPC 2.0 over stdio) 服务端模式启动")

    # 7. eval-trajectory (V3 agent trajectory & groundedness eval suite)
    sub.add_parser("eval-trajectory", help="运行 V3 轨迹级评测（工具选型、Hooks 拦截、Skills、Subagent、MCP、零幻觉）")

    # 8. harness-bench (Harness Flight Recorder offline replay & benchmark)
    p_hb = sub.add_parser("harness-bench", help="对已录制的 Harness 黑匣子轨迹执行多策略离线回放压测")
    p_hb.add_argument("--limit", type=int, default=20, help="参与压测的轨迹条数上限（默认 20）")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI 主入口：解析命令参数并分发执行在线体检、离线演示、回归评测或历史查询。

    Args:
        argv: 可选的命令行参数列表；为 `None` 时自动读取 `sys.argv[1:]`。

    Returns:
        进程退出码（`0` 表示成功，`1` 表示调用失败或评测未通过）。
    """
    parser = _build_parser()
    args = parser.parse_args(argv)
    config = AppConfig.from_env(Path.cwd())

    if args.command == "inspect":
        constraints = CopyConstraints(
            capital_usd=args.capital,
            sim_delay_seconds=args.delay,
        )
        try:
            report = run_live_trader_inspection(
                address=args.address,
                config=config,
                constraints=constraints,
                use_llm=not args.no_llm,
                fetch_price_history=not args.skip_price_history,
            )
        except (PolymarketAPIError, DeepSeekAPIError) as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

        if args.as_json:
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(format_report_markdown(report))
        return 0

    if args.command == "demo":
        cases = get_demo_cases()
        case = cases[args.case]
        constraints = CopyConstraints(sim_delay_seconds=args.delay)
        try:
            report = run_trader_inspection_from_data(
                address=case.address,
                trades=case.trades,
                open_positions=case.open_positions,
                closed_positions=case.closed_positions,
                price_histories=case.price_histories,
                config=config,
                constraints=constraints,
                use_llm=True,
                use_mock_llm=not args.live_deepseek,
                reference_now_ts=case.reference_now_ts,
            )
        except DeepSeekAPIError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 1

        if args.as_json:
            print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            print(f"> 演示样例: **{case.label}**\n")
            print(format_report_markdown(report))
        return 0

    if args.command == "eval":
        cases = get_demo_cases()
        passed_all = True
        print(f"Running Eval Suite ({len(cases)} Polymarket trader archetypes)...\n")
        for key, case in cases.items():
            report = run_trader_inspection_from_data(
                address=case.address,
                trades=case.trades,
                open_positions=case.open_positions,
                closed_positions=case.closed_positions,
                price_histories=case.price_histories,
                config=config,
                constraints=CopyConstraints(sim_delay_seconds=60),
                use_llm=True,
                use_mock_llm=True,
                reference_now_ts=case.reference_now_ts,
            )
            fv = report.metrics.filter_verdict
            llm_verdict = report.llm_profile.verdict if report.llm_profile else "N/A"
            ok = (fv.passed == case.expected_passed) and (fv.tag == case.expected_tag)
            if not case.expected_passed and llm_verdict == "RECOMMEND":
                ok = False
            status = "PASS" if ok else "FAIL"
            if not ok:
                passed_all = False
            print(
                f"[{status}] {key:<14} | expected=({case.expected_passed}, {case.expected_tag:<15}) "
                f"| got=({fv.passed}, {fv.tag:<15}) | score={report.metrics.copyability_score:4.1f} "
                f"| llm={llm_verdict}"
            )
        print("\nEval result:", "ALL PASSED" if passed_all else "FAILED")
        return 0 if passed_all else 1

    if args.command == "history":
        store = SQLiteStore(config.db_path)
        rows = store.list_recent_reports(limit=args.limit)
        if not rows:
            print("暂无历史体检记录。请先运行 `demo` 或 `inspect`。")
            return 0
        print(f"最近 {len(rows)} 条体检记录（SQLite: {config.db_path}）:\n")
        for r in rows:
            print(
                f"#{r['id']:<3} | {r['address']} | tag={r['tag']:<15} "
                f"| score={r['copyability_score']:5.1f} | llm={r['llm_verdict'] or '-'}"
            )
        return 0

    if args.command == "serve":
        server = create_web_server(config=config, host=args.host, port=args.port)
        url = f"http://{args.host}:{args.port}"
        print(f"Polymarket Agent V1 研究台已启动: {url}")
        print("按 Ctrl+C 停止服务。")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\n正在关闭服务与后台任务线程池...")
        finally:
            server.copy_scheduler.stop()
            server.task_manager.shutdown()
            server.server_close()
        return 0

    if args.command == "mcp":
        mcp_server = PolymarketMCPServer(config=config)
        mcp_server.serve_stdio()
        return 0

    if args.command == "eval-trajectory":
        checks = run_trajectory_eval_suite(Path.cwd())
        passed_all = True
        print(f"Running V3 Trajectory Eval Suite ({len(checks)} checks)...\n")
        for c in checks:
            tag = "PASS" if c.passed else "FAIL"
            if not c.passed:
                passed_all = False
            print(f"[{tag}] {c.name:<36} | {c.detail}")
        print("\nTrajectory Eval result:", "ALL PASSED" if passed_all else "FAILED")
        return 0 if passed_all else 1

    if args.command == "harness-bench":
        store = SQLiteStore(config.db_path)
        recorder = FlightRecorder(store=store)
        bench = recorder.run_benchmark(limit=args.limit)
        print(json.dumps(bench, ensure_ascii=False, indent=2))
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
