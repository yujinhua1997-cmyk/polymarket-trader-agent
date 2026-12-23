"""Harness 运行时零幻觉校验器（Runtime Verifier）：交付前自动核验数字依据与敏感泄露并触发自我修正。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from polymarket_agent.chat.hooks import SECRET_PATTERN


@dataclass(frozen=True)
class VerifierResult:
    """运行时自检校验结论（是否通过、问题列表与面向模型的纠偏反馈指令）。"""

    passed: bool
    issues: list[str] = field(default_factory=list)
    critique_prompt: str = ""


class RuntimeVerifier:
    """在最终回答交付给用户前执行确定性自检（Groundedness 零幻觉 + 防密钥泄露）。"""

    def verify(
        self,
        *,
        reply_text: str,
        tool_outputs: list[str],
        require_grounded_when_tools_used: bool = True,
    ) -> VerifierResult:
        """对模型生成的最终文本执行运行时确定性校验。

        Args:
            reply_text: 模型即将交付给用户的最终回答文本。
            tool_outputs: 本轮全部工具返回结果的原文列表。
            require_grounded_when_tools_used: 当本轮实际调用过查库工具时，是否校验美元金额均有据可查。

        Returns:
            `VerifierResult`；若 `passed=False`，`critique_prompt` 可直接回注模型触发自我重写。
        """
        issues: list[str] = []

        # 1. 绝不允许最终回答泄露真实密钥或 64 位私钥
        if SECRET_PATTERN.search(reply_text or ""):
            issues.append("最终回答包含疑似 API Key 或私钥，触发安全泄露拦截")

        # 2. 若本轮调用过数据工具，校验回答中的显著美元金额是否出现在工具证据中（容忍整数舍入与用户输入的资金数字）
        if require_grounded_when_tools_used and tool_outputs:
            corpus = " ".join(tool_outputs).replace(",", "")
            money_matches = re.findall(r"\$([0-9][0-9,]*(?:\.[0-9]+)?)", reply_text or "")
            ungrounded: list[str] = []
            for raw_num in money_matches:
                norm = raw_num.replace(",", "")
                int_part = norm.split(".")[0]
                # 跳过极常见参考整数（如用户常说的 $500 / $1000 / $5000 / $8000 / $10000）
                if int_part in {"100", "250", "500", "1000", "2000", "3000", "5000", "8000", "10000"}:
                    continue
                if norm not in corpus and int_part not in corpus:
                    ungrounded.append(f"${raw_num}")
            if ungrounded:
                uniq = sorted(set(ungrounded))[:5]
                issues.append(f"回答中出现未在工具返回证据中查到的金额数字：{', '.join(uniq)}")

        if not issues:
            return VerifierResult(passed=True)

        critique = (
            "【Harness RuntimeVerifier 自检未通过，请立刻修正后重新回答】\n"
            + "\n".join(f"- {iss}" for iss in issues)
            + "\n要求：严禁编造任何未在工具结果中出现过的金额或数字，也禁止输出任何密钥片段；请仅基于前面工具返回的真实数据重新组织简洁准确的回答。"
        )
        return VerifierResult(passed=False, issues=issues, critique_prompt=critique)
