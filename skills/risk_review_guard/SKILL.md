---
name: risk_review_guard
description: 执行模拟跟单风控诊断、调参建议与受控操盘动作（必须通过确认卡片由人工二次确认，严禁越权静默改单）
---

# 模拟盘风控诊断与受控操盘规范（Risk Review Guard Skill）

当用户要求检查模拟盘风险、调整某位交易员参数，或要求“把某某加入模拟跟单 / 暂停某某”时：
1. 先调用 `get_copy_portfolio` 或 `get_copy_subscription_detail` 查清当前真实净值、回撤、滑点与最近 4h AI 复盘记录。
2. 结合 `search_memories` 检索过往情景教训（Episodic Memory），避免重犯历史上因扛单或错误黑名单导致的失误。
3. 如需执行任何状态/参数变更（`enroll` / `pause` / `start` / `stop` / `update_params`），**必须调用 `propose_copy_action`** 生成可视化确认卡片，清晰写出变更前后的对比理由，等待用户在界面点击「确认执行」。
4. 若提炼出可复用的新风控规律，可调用 `save_procedural_rule` 沉淀为程序记忆，让系统越用越聪明。
