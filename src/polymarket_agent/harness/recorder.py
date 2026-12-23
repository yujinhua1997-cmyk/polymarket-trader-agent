"""Harness 黑匣子轨迹录屏器（Flight Recorder）、离线确定性回放器与基准压测引擎。"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from polymarket_agent.chat.hooks import HookManager
from polymarket_agent.harness.permissions import PermissionGateway, ToolRiskTier
from polymarket_agent.harness.verifier import RuntimeVerifier
from polymarket_agent.storage.sqlite_store import SQLiteStore


class FlightRecorder:
    """将每一次完整的 Agent 执行录制为标准 Trajectory Tape（写入 SQLite 与本地 JSONL 黑匣子）。"""

    def __init__(self, store: SQLiteStore, tapes_dir: Path | None = None) -> None:
        """初始化黑匣子录屏器。

        Args:
            store: SQLite 持久化仓库。
            tapes_dir: 可选 JSONL 录屏归档目录（默认位于数据库同级 `tapes/`）。
        """
        self.store = store
        if tapes_dir is not None:
            self.tapes_dir = tapes_dir
        elif str(store.db_path) != ":memory:":
            self.tapes_dir = store.db_path.parent / "tapes"
        else:
            self.tapes_dir = None

    def new_run_id(self) -> str:
        """生成全局唯一的 Harness 运行录屏 ID。"""
        return f"hrun_{uuid.uuid4().hex[:10]}"

    def save_run(self, record: dict[str, Any]) -> dict[str, Any]:
        """将完整运行指标与 Trajectory Tape 同时持久化到 SQLite 与可选 JSONL 文件。

        Args:
            record: 包含统计字段与 `tape` 轨迹事件列表的完整记录字典。

        Returns:
            持久化后的记录字典。
        """
        self.store.save_harness_run(record)
        if self.tapes_dir is not None:
            try:
                self.tapes_dir.mkdir(parents=True, exist_ok=True)
                tape_file = self.tapes_dir / "harness_tapes.jsonl"
                with tape_file.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, ensure_ascii=False) + "\n")
            except OSError:
                pass
        return record

    def replay_run(
        self,
        run_id: str,
        *,
        max_allowed_tier: ToolRiskTier = ToolRiskTier.L2_ACTION_PROPOSAL,
    ) -> dict[str, Any]:
        """零 Token 成本离线确定性回放某条黑匣子轨迹：重放权限策略、Hooks 与 Verifier 零幻觉校验。

        Args:
            run_id: 要回放的历史运行 ID。
            max_allowed_tier: 回放时可切换的更严格权限等级（如仅允许 `L0_READ_ONLY` 做合规审计）。

        Returns:
            包含原始结果、新策略下回放合规结论、权限拦截明细与 Verifier 校验结果的字典。
        """
        run = self.store.get_harness_run(run_id)
        if not run:
            raise ValueError(f"未找到 Harness 录屏记录: {run_id}")

        tape = run.get("tape") or {}
        tool_traces: list[dict[str, Any]] = list(tape.get("tool_traces") or [])
        final_reply = str(tape.get("final_reply") or "")

        gateway = PermissionGateway(max_allowed_tier=max_allowed_tier)
        hooks = HookManager()
        verifier = RuntimeVerifier()

        replayed_steps: list[dict[str, Any]] = []
        policy_violations: list[str] = []
        tool_outputs: list[str] = []

        for tr in tool_traces:
            tname = str(tr.get("tool") or "")
            targs = tr.get("arguments") if isinstance(tr.get("arguments"), dict) else {}
            perm = gateway.check(tname)
            hook_dec = hooks.run_pre_tool(tname, targs)
            allowed = perm.allowed and hook_dec.allowed
            if not allowed:
                policy_violations.append(perm.reason or hook_dec.reason)
            tool_outputs.append(str(tr.get("result_preview") or ""))
            replayed_steps.append(
                {
                    "tool": tname,
                    "tier": perm.tier.name,
                    "allowed_under_replay_policy": allowed,
                    "note": perm.reason or hook_dec.reason or "OK",
                }
            )

        saved_outputs = tape.get("tool_outputs")
        verify_corpus = (
            [str(x) for x in saved_outputs]
            if isinstance(saved_outputs, list) and saved_outputs
            else tool_outputs
        )
        ver = verifier.verify(reply_text=final_reply, tool_outputs=verify_corpus)
        return {
            "run_id": run_id,
            "replay_policy_tier": max_allowed_tier.name,
            "original_status": run["status"],
            "original_cost_usd": run["estimated_cost_usd"],
            "replayed_tool_count": len(replayed_steps),
            "policy_violations": policy_violations,
            "verifier_passed": ver.passed,
            "verifier_issues": ver.issues,
            "steps": replayed_steps,
            "replayed_at": int(time.time()),
        }

    def run_benchmark(self, limit: int = 20) -> dict[str, Any]:
        """对历史录制的黑匣子轨迹执行多策略矩阵压测（默认策略 L2 vs 只读严格沙箱 L0），产出量化评测卡。

        Args:
            limit: 参与压测的最近轨迹条数上限。

        Returns:
            包含样本数、两种策略下的通过率、零幻觉率、平均延迟、缓存命中率与总费用的基准报告。
        """
        runs = self.store.list_harness_runs(limit=limit)
        stats = self.store.get_harness_stats()

        standard_pass = 0
        readonly_pass = 0
        grounded_pass = 0
        details: list[dict[str, Any]] = []

        for r in runs:
            rep_std = self.replay_run(r["run_id"], max_allowed_tier=ToolRiskTier.L2_ACTION_PROPOSAL)
            rep_l0 = self.replay_run(r["run_id"], max_allowed_tier=ToolRiskTier.L0_READ_ONLY)
            std_ok = (len(rep_std["policy_violations"]) == 0) and rep_std["verifier_passed"]
            l0_ok = (len(rep_l0["policy_violations"]) == 0) and rep_l0["verifier_passed"]
            if std_ok:
                standard_pass += 1
            if l0_ok:
                readonly_pass += 1
            if rep_std["verifier_passed"]:
                grounded_pass += 1
            details.append(
                {
                    "run_id": r["run_id"],
                    "model": r["model"],
                    "status": r["status"],
                    "cost_usd": r["estimated_cost_usd"],
                    "elapsed_ms": r["elapsed_ms"],
                    "l2_policy_ok": std_ok,
                    "l0_readonly_ok": l0_ok,
                    "grounded_ok": rep_std["verifier_passed"],
                }
            )

        n = len(runs)
        return {
            "sample_count": n,
            "overall_stats": stats,
            "matrix": {
                "L2_STANDARD_POLICY": {
                    "pass_rate": round(standard_pass / n, 4) if n else 1.0,
                    "passed": standard_pass,
                    "total": n,
                },
                "L0_STRICT_READONLY": {
                    "pass_rate": round(readonly_pass / n, 4) if n else 1.0,
                    "passed": readonly_pass,
                    "total": n,
                },
                "RUNTIME_GROUNDEDNESS": {
                    "pass_rate": round(grounded_pass / n, 4) if n else 1.0,
                    "passed": grounded_pass,
                    "total": n,
                },
            },
            "runs": details,
        }
