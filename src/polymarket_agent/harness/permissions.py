"""Harness 声明式工具权限分级网关（L0 只读 / L1 记忆写入 / L2 提案确认 / L3 状态变更）。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum


class ToolRiskTier(IntEnum):
    """工具风险等级枚举，数值越大表示对系统状态的潜在影响越高。"""

    L0_READ_ONLY = 0
    L1_MEMORY_WRITE = 1
    L2_ACTION_PROPOSAL = 2
    L3_STATE_MUTATION = 3


# 显式声明系统中所有工具的默认权限等级（单一权威策略表）
TOOL_RISK_REGISTRY: dict[str, ToolRiskTier] = {
    "search_traders": ToolRiskTier.L0_READ_ONLY,
    "get_trader_detail": ToolRiskTier.L0_READ_ONLY,
    "query_trader_trades": ToolRiskTier.L0_READ_ONLY,
    "get_copy_portfolio": ToolRiskTier.L0_READ_ONLY,
    "get_copy_subscription_detail": ToolRiskTier.L0_READ_ONLY,
    "list_user_memories": ToolRiskTier.L0_READ_ONLY,
    "search_memories": ToolRiskTier.L0_READ_ONLY,
    "load_skill": ToolRiskTier.L0_READ_ONLY,
    "delegate_research_subagent": ToolRiskTier.L0_READ_ONLY,
    "save_user_memory": ToolRiskTier.L1_MEMORY_WRITE,
    "save_procedural_rule": ToolRiskTier.L1_MEMORY_WRITE,
    "propose_copy_action": ToolRiskTier.L2_ACTION_PROPOSAL,
}


@dataclass(frozen=True)
class PermissionCheckResult:
    """权限网关单次裁决结果。"""

    allowed: bool
    tier: ToolRiskTier
    reason: str = ""


class PermissionGateway:
    """按会话最高允许风险等级（`max_allowed_tier`）与显式禁用清单统一管控工具执行权限。"""

    def __init__(
        self,
        *,
        max_allowed_tier: ToolRiskTier = ToolRiskTier.L2_ACTION_PROPOSAL,
        denied_tools: set[str] | None = None,
    ) -> None:
        """初始化声明式工具权限网关。

        Args:
            max_allowed_tier: 本次执行允许的最高工具风险等级，默认 `L2_ACTION_PROPOSAL`（禁止静默 L3 写盘）。
            denied_tools: 显式黑名单工具集合。
        """
        self.max_allowed_tier = max_allowed_tier
        self.denied_tools = set(denied_tools or set())

    def check(self, tool_name: str) -> PermissionCheckResult:
        """校验目标工具是否在当前会话的权限沙箱允许范围内。

        Args:
            tool_name: 工具名称。

        Returns:
            `PermissionCheckResult` 裁决结果。
        """
        tier = TOOL_RISK_REGISTRY.get(tool_name, ToolRiskTier.L3_STATE_MUTATION)
        if tool_name in self.denied_tools:
            return PermissionCheckResult(
                allowed=False,
                tier=tier,
                reason=f"PermissionGateway 拦截：工具 `{tool_name}` 位于当前策略禁用名单。",
            )
        if tier > self.max_allowed_tier:
            return PermissionCheckResult(
                allowed=False,
                tier=tier,
                reason=(
                    f"PermissionGateway 拦截：工具 `{tool_name}` 权限等级为 {tier.name}，"
                    f"超出当前会话上限 {self.max_allowed_tier.name}。"
                ),
            )
        return PermissionCheckResult(allowed=True, tier=tier)
