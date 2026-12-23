"""Policy-as-Code 策略拦截中间件：在工具执行前后实施安全校验、敏感信息脱敏与审计日志。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

# 常见 API Key / 私钥模式（防止模型误将密钥写入记忆或日志）
SECRET_PATTERN = re.compile(r"\b(sk-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|0x[a-fA-F0-9]{64})\b")


@dataclass
class HookDecision:
    """Pre-tool Hook 返回的策略裁决结果（放行/拦截、改写后的安全参数与审计说明）。"""

    allowed: bool
    reason: str = ""
    sanitized_args: dict[str, Any] = field(default_factory=dict)
    audit_tags: list[str] = field(default_factory=list)


class HookManager:
    """统一管理 Pre-tool 与 Post-tool 拦截钩子的策略引擎（Policy-as-Code）。"""

    def __init__(self, max_output_chars: int = 6000) -> None:
        """初始化策略钩子管理器。

        Args:
            max_output_chars: Post-tool 阶段允许返回给 LLM 的最大字符预算。
        """
        self.max_output_chars = max_output_chars

    @staticmethod
    def redact_secrets(text: str) -> tuple[str, bool]:
        """对任意文本中的疑似 API Key / 64 位私钥执行正则脱敏替换。

        Args:
            text: 待扫描文本。

        Returns:
            `(cleaned_text, had_secret)` 二元组。
        """
        if not text:
            return text, False
        replaced, count = SECRET_PATTERN.subn("[REDACTED_SECRET]", text)
        return replaced, count > 0

    def run_pre_tool(self, tool_name: str, arguments: dict[str, Any]) -> HookDecision:
        """Pre-tool 拦截点：在工具执行前检查参数边界、阻断密钥泄露并强制受控写操作确认门禁。

        Args:
            tool_name: 即将调用的工具名称。
            arguments: 模型传入的工具参数字典。

        Returns:
            `HookDecision` 裁决结果；`allowed=False` 时调用方必须阻断执行并把原因回传模型。
        """
        sanitized = dict(arguments or {})
        tags: list[str] = ["pre_checked"]

        # 1. 全局密钥泄露拦截：禁止把真实 API Key / 私钥写入长期记忆或规则表
        serialized_args = json.dumps(sanitized, ensure_ascii=False)
        if SECRET_PATTERN.search(serialized_args):
            if tool_name in ("save_user_memory", "save_procedural_rule"):
                return HookDecision(
                    allowed=False,
                    reason="PreToolHook 安全拦截：禁止将疑似 API Key 或私钥写入长期记忆库。",
                    sanitized_args=sanitized,
                    audit_tags=["blocked_secret_leak"],
                )
            tags.append("secret_redacted_in_args")

        # 2. 查询类工具上限保护，防止一次拉取过多记录撑爆上下文
        if "limit" in sanitized:
            try:
                raw_lim = int(sanitized["limit"])
                clamped = max(1, min(30, raw_lim))
                if clamped != raw_lim:
                    sanitized["limit"] = clamped
                    tags.append(f"limit_clamped:{raw_lim}->{clamped}")
            except (TypeError, ValueError):
                sanitized["limit"] = 10
                tags.append("limit_defaulted")

        # 3. 操盘写操作边界守护：propose_copy_action 仅允许生成待人工确认卡片，并对资金/仓位做硬边界校验
        if tool_name == "propose_copy_action":
            action_type = str(sanitized.get("action_type") or "").lower().strip()
            if action_type not in ("enroll", "pause", "start", "stop", "update_params"):
                return HookDecision(
                    allowed=False,
                    reason=f"PreToolHook 拦截：不支持的操盘动作类型 '{action_type}'。",
                    sanitized_args=sanitized,
                    audit_tags=["blocked_invalid_action"],
                )
            params = sanitized.get("params") if isinstance(sanitized.get("params"), dict) else {}
            if "allocation_usd" in params:
                try:
                    alloc = float(params["allocation_usd"])
                    if alloc > 100_000:
                        return HookDecision(
                            allowed=False,
                            reason="PreToolHook 风控拦截：单账户模拟分配资金不得超过 100,000 USD。",
                            sanitized_args=sanitized,
                            audit_tags=["blocked_excessive_allocation"],
                        )
                except (TypeError, ValueError):
                    pass
            tags.append("human_confirm_required")

        return HookDecision(allowed=True, sanitized_args=sanitized, audit_tags=tags)

    def run_post_tool(self, tool_name: str, raw_result: dict[str, Any]) -> tuple[str, list[str]]:
        """Post-tool 拦截点：对工具返回值做敏感信息脱敏与上下文长度裁剪。

        Args:
            tool_name: 已执行的工具名称。
            raw_result: 工具返回的原始字典。

        Returns:
            `(safe_serialized_json, audit_tags)` 二元组。
        """
        tags: list[str] = ["post_checked"]
        text = json.dumps(raw_result, ensure_ascii=False)
        text, redacted = self.redact_secrets(text)
        if redacted:
            tags.append("post_secret_redacted")
        if len(text) > self.max_output_chars:
            text = text[: self.max_output_chars - 45] + "... [truncated by PostToolHook]"
            tags.append("post_truncated")
        return text, tags
