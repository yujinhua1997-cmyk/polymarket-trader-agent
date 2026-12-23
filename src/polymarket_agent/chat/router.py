"""自适应模型路由器（Model Routing）：按任务复杂度在 `deepseek-chat` 与 `deepseek-reasoner` 间动态切换。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RouteDecision:
    """单次模型路由决策（目标模型名、模式与可读路由依据）。"""

    model: str
    mode: str  # "fast" | "reasoning"
    reason: str


class ModelRouter:
    """根据用户提问复杂度与手动偏好，在高速对话模型与深度推理模型之间自适应分流。"""

    REASONING_KEYWORDS = (
        "深度分析",
        "对比",
        "组合配置",
        "为什么",
        "归因",
        "策略设计",
        "风险评估",
        "回撤原因",
        "相关性",
        "漂移",
        "反思",
        "总结规律",
        "reason",
        "compare",
        "portfolio",
        "deep dive",
    )

    def __init__(
        self,
        *,
        fast_model: str = "deepseek-chat",
        reasoning_model: str = "deepseek-reasoner",
    ) -> None:
        """初始化自适应模型路由器。

        Args:
            fast_model: 简单查库、单步问答与上下文压缩使用的高速模型。
            reasoning_model: 复杂多维对比、归因分析与策略反思使用的深度推理模型。
        """
        self.fast_model = fast_model
        self.reasoning_model = reasoning_model

    def select(self, user_message: str, *, mode: str = "auto") -> RouteDecision:
        """基于路由模式与提问语义特征选择本次调用的目标模型。

        Args:
            user_message: 用户当前提问文本。
            mode: 路由模式（`auto` 自动判断、`chat` 强制高速、`reasoner` 强制深度推理）。

        Returns:
            `RouteDecision` 对象，包含最终选定的模型名称与选择依据。
        """
        clean_mode = (mode or "auto").lower().strip()
        if clean_mode == "chat":
            return RouteDecision(model=self.fast_model, mode="fast", reason="用户手动指定高速模式 (deepseek-chat)")
        if clean_mode == "reasoner":
            return RouteDecision(
                model=self.reasoning_model,
                mode="reasoning",
                reason="用户手动指定深度推理模式 (deepseek-reasoner)",
            )

        text = (user_message or "").strip().lower()
        hit_kw = [kw for kw in self.REASONING_KEYWORDS if kw in text]
        if len(hit_kw) >= 2 or (len(hit_kw) >= 1 and len(text) >= 24):
            return RouteDecision(
                model=self.reasoning_model,
                mode="reasoning",
                reason=f"命中复杂推理特征（{', '.join(hit_kw[:3])}），自动路由至深度推理模型",
            )

        return RouteDecision(
            model=self.fast_model,
            mode="fast",
            reason="常规查库/单点问答，路由至高速低成本模型 (deepseek-chat)",
        )
