"""Harness 运行时预算控制器（Token / 费用 / 耗时）与 Doom-Loop 死循环熔断器。"""

from __future__ import annotations

import json
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class HarnessBudgetConfig:
    """单轮 Agent 执行的资源预算红线与死循环拦截阈值配置。"""

    max_steps: int = 6
    max_total_tokens: int = 60_000
    max_cost_usd: float = 0.15
    max_wall_seconds: float = 120.0
    max_identical_tool_calls: int = 2
    max_consecutive_tool_errors: int = 3
    max_verifier_retries: int = 1


def estimate_deepseek_cost_usd(
    *,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    cache_hit_tokens: int = 0,
) -> float:
    """按 DeepSeek 官方分层费率（含 KV-Cache 前缀缓存 10x 折扣）估算单次调用费用（USD）。

    Args:
        model: 模型名称（`deepseek-chat` 或 `deepseek-reasoner`）。
        prompt_tokens: 总输入 Token 数。
        completion_tokens: 输出 Token 数。
        cache_hit_tokens: 命中前缀缓存的输入 Token 数。

    Returns:
        估算的美元费用（保留 6 位小数）。
    """
    cache_miss = max(0, prompt_tokens - cache_hit_tokens)
    if "reasoner" in (model or "").lower():
        # deepseek-reasoner 参考价：hit $0.14/1M, miss $0.55/1M, output $2.19/1M
        cost = (cache_hit_tokens * 0.14 + cache_miss * 0.55 + completion_tokens * 2.19) / 1_000_000.0
    else:
        # deepseek-chat 参考价：hit $0.07/1M, miss $0.27/1M, output $1.10/1M
        cost = (cache_hit_tokens * 0.07 + cache_miss * 0.27 + completion_tokens * 1.10) / 1_000_000.0
    return round(cost, 6)


class BudgetAndLoopGuard:
    """实时追踪单轮执行的步数、Token、美元费用、墙钟耗时，并检测 Doom-Loop 重复调用死循环。"""

    def __init__(self, config: HarnessBudgetConfig | None = None) -> None:
        """初始化预算与死循环监控实例。

        Args:
            config: 预算与死循环阈值配置；未传时使用默认安全值。
        """
        self.config = config or HarnessBudgetConfig()
        self.started_at = time.monotonic()
        self.steps_used = 0
        self.total_tokens = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cache_hit_tokens = 0
        self.estimated_cost_usd = 0.0
        self.doom_loop_triggers = 0
        self._call_counter: Counter[str] = Counter()
        self._consecutive_errors = 0

    def elapsed_ms(self) -> int:
        """返回从本轮启动至今的耗时（毫秒）。"""
        return int((time.monotonic() - self.started_at) * 1000)

    def record_llm_usage(self, model: str, usage: dict[str, int]) -> None:
        """累计一次 LLM 请求消耗的 Token、缓存命中数与估算美元费用。"""
        pt = int(usage.get("prompt_tokens", 0))
        ct = int(usage.get("completion_tokens", 0))
        hit = int(usage.get("cache_hit_tokens", 0))
        self.prompt_tokens += pt
        self.completion_tokens += ct
        self.total_tokens += pt + ct
        self.cache_hit_tokens += hit
        self.estimated_cost_usd = round(
            self.estimated_cost_usd
            + estimate_deepseek_cost_usd(
                model=model,
                prompt_tokens=pt,
                completion_tokens=ct,
                cache_hit_tokens=hit,
            ),
            6,
        )

    def check_budget_before_step(self, next_step: int) -> tuple[bool, str]:
        """在发起下一轮 LLM 推理前检查步数、Token、费用与墙钟耗时预算。

        Args:
            next_step: 即将执行的步骤序号（从 1 开始）。

        Returns:
            `(allowed, halt_reason)` 二元组；`allowed=False` 时 Harness 必须立即熔断止损。
        """
        self.steps_used = next_step
        if next_step > self.config.max_steps:
            return False, f"达到单轮最大推理步数上限 ({self.config.max_steps} 步)，Harness 已熔断。"
        if self.total_tokens >= self.config.max_total_tokens:
            return False, f"达到单轮 Token 预算上限 ({self.total_tokens}/{self.config.max_total_tokens})，Harness 已熔断。"
        if self.estimated_cost_usd >= self.config.max_cost_usd:
            return False, f"达到单轮费用预算上限 (${self.estimated_cost_usd:.4f} >= ${self.config.max_cost_usd:.4f})，Harness 已熔断。"
        elapsed_s = time.monotonic() - self.started_at
        if elapsed_s >= self.config.max_wall_seconds:
            return False, f"超过单轮墙钟超时上限 ({elapsed_s:.1f}s >= {self.config.max_wall_seconds:.0f}s)，Harness 已熔断。"
        return True, ""

    def inspect_tool_call(self, tool_name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        """检测是否出现相同工具+相同参数的重复死循环（Doom-Loop）。

        Args:
            tool_name: 工具名称。
            arguments: 参数字典。

        Returns:
            `(ok, warning_or_block_reason)`；返回 `False` 时阻止重复执行并向模型注入纠偏提示。
        """
        fingerprint = f"{tool_name}:{json.dumps(arguments, sort_keys=True, ensure_ascii=False)}"
        self._call_counter[fingerprint] += 1
        count = self._call_counter[fingerprint]
        if count > self.config.max_identical_tool_calls:
            self.doom_loop_triggers += 1
            return (
                False,
                f"DoomLoopDetector 拦截：检测到连续第 {count} 次以完全相同参数重复调用 `{tool_name}`，"
                "请勿重复查库，直接利用已有结果回答或换用其他工具。",
            )
        return True, ""

    def record_tool_outcome(self, *, had_error: bool) -> tuple[bool, str]:
        """记录单次工具执行是否报错；连续报错超限时触发死循环熔断。

        Args:
            had_error: 本次工具是否返回错误或被策略拦截。

        Returns:
            `(continue_ok, halt_reason)` 二元组。
        """
        if had_error:
            self._consecutive_errors += 1
            if self._consecutive_errors >= self.config.max_consecutive_tool_errors:
                self.doom_loop_triggers += 1
                return (
                    False,
                    f"DoomLoopDetector 熔断：连续 {self._consecutive_errors} 次工具调用失败或被拦截，强制停止继续循环。",
                )
        else:
            self._consecutive_errors = 0
        return True, ""
