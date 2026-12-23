# Polymarket 跟单交易员调研助手 Agent（V3 前沿全栈版）

基于 **Python（零第三方依赖）+ DeepSeek** 从 0 构建的 Polymarket 跟单交易员调研与智能模拟跟单系统，完整落地现代 Agent 工程全套核心与前沿技术：

## 核心架构与前沿 Agent 技术全景

1. **标准 MCP Server（Model Context Protocol）**：[mcp/server.py](src/polymarket_agent/mcp/server.py) 实现标准 JSON-RPC 2.0 over stdio（`tools` / `resources` / `prompts` 三大原语），可通过 `pm-agent mcp` 直接挂载给外部 MCP 客户端复用。
2. **Skills 渐进式披露（Progressive Disclosure）**：[skills/](skills/) 下内置 3 套专家技能包（`quant_audit`、`esports_bot_copy`、`risk_review_guard`），System Prompt 仅放一句话索引，命中领域时通过 `load_skill` 按需加载。
3. **Hooks 策略中间件（Policy-as-Code）**：[chat/hooks.py](src/polymarket_agent/chat/hooks.py) 在工具执行前后统一实施密钥防泄露拦截、参数边界钳制、输出脱敏裁剪与写操作人工确认门禁。
4. **Prompt Caching 前缀优化 + 自适应模型路由**：[chat/router.py](src/polymarket_agent/chat/router.py) 在 `deepseek-chat` 与 `deepseek-reasoner` 间自动分流；静态 System Prompt 严格锁定首位最大化命中 DeepSeek KV-Cache，`llm_traces` 实时监控缓存命中率与思维链长度。
5. **三层认知记忆 + SQLite FTS5 混合检索**：[storage/sqlite_store.py](src/polymarket_agent/storage/sqlite_store.py) 覆盖 Semantic（用户偏好）、Episodic（4h 复盘自动沉淀的历史教训）与 Procedural（方法论规则），支持 BM25 + 中文二元组混合召回与会话上下文滚动压缩。
6. **Subagent 上下文隔离**：[chat/subagent.py](src/polymarket_agent/chat/subagent.py) 在独立上下文中深挖多位交易员档案，仅回传精炼简报，不污染主会话。
7. **Chat SSE 逐字流式 + Generative UI 交互操盘卡**：[web/static/app.js](src/polymarket_agent/web/static/app.js) 实时流式展示思考链、工具审计轨迹、评分/净值可视化柱图与带二次确认按钮的模拟盘操盘卡片。
8. **Durable Execution 启动自愈 + Trajectory Eval 零幻觉评测**：服务重启自动从 SQLite Checkpoint 恢复中断任务；`eval-trajectory` 端到端检验工具路由、Hooks 拦截、Skills、Subagent、MCP 协议与数字零幻觉（Groundedness）。
9. **Agent Harness 控制底座（`src/polymarket_agent/harness/`）**：
   - **预算与死循环熔断**（`budget.py`）：单轮 Token/费用（含 KV-Cache 折算）/耗时红线 + Doom-Loop 重复调用/连续报错熔断器。
   - **声明式权限分级网关**（`permissions.py`）：`L0_READ_ONLY` / `L1_MEMORY_WRITE` / `L2_ACTION_PROPOSAL` / `L3_STATE_MUTATION` 统一沙箱鉴权。
   - **运行时零幻觉自检重写闭环**（`verifier.py`）：交付前校验数字依据与防密钥泄露，未通过时自动触发模型自我修正重试。
   - **黑匣子轨迹录屏与离线压测**（`recorder.py`）：每轮自动录制 Trajectory Tape（SQLite + JSONL），支持零 Token 离线多策略回放与 `pm-agent harness-bench` 基准压测。

---

## 快速启动

```bash
# 1. 配置 DeepSeek Key
cp .env.example .env

# 2. 启动 V3 可视化研究台（含每 4 小时自动复盘守护 + 启动自愈）
PYTHONPATH=src python3 -m polymarket_agent.cli serve --host 127.0.0.1 --port 8765

# 3. 以标准 MCP Server (stdio) 启动，接入 Claude / Cursor / Antigravity 等客户端
PYTHONPATH=src python3 -m polymarket_agent.cli mcp

# 4. 运行 6 类交易员风控回归评测 & V3 轨迹级零幻觉评测
PYTHONPATH=src python3 -m polymarket_agent.cli eval
PYTHONPATH=src python3 -m polymarket_agent.cli eval-trajectory

# 5. 运行全部单元测试（V0 + V1 + 模拟跟单 + V2 + V3）
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

> 免责声明：本项目仅用于链上数据研究与 Agent 工程学习，不构成任何投资建议。
