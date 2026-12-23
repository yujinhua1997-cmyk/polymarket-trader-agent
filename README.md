# Polymarket 跟单交易员调研助手 Agent（V2 完整版）

基于 **Python（零第三方依赖）+ DeepSeek** 从 0 构建的 Polymarket 跟单交易员调研与智能模拟跟单系统，完整落地 Agent 工程五大核心模块：

1. **工作流编排（Workflow Orchestration）**：5 节点显式状态机（`意图解析 → 拉取候选池 → 量化筛选与画像 → 人工复核 HITL → 组合对比研报`），每步刷新 SQLite Checkpoint，支持断点恢复与人工勾选门禁。
2. **异步长任务（Async Long-Running Tasks）**：后台线程池调度 + 无竞态 SSE 实时进度流 + 一键取消 + **每 4 小时自动复盘后台守护调度器**。
3. **智能模拟跟单（Paper Copy-Trading & 4h AI 复盘）**：支持将分析好的交易员一键加入模拟跟单池，自动同步真实 Polymarket 成交并计算延迟滑点、板块黑名单拦截与模拟净值；每 4 小时由 DeepSeek 自动复盘，智能决定 `KEEP` / `ADJUST_PARAMS` / `PAUSE` / `STOP`（附带最大回撤代码级硬熔断）。
4. **会话管理与多轮 Tool Calling（V2 新增）**：支持多会话持久化、同会话互斥锁、DeepSeek 原生 Function Calling（7 个本地 SQLite 查库与记忆工具）以及前端可折叠的工具调用轨迹可视化。
5. **记忆与上下文管理 + PromptOps（V2 完善）**：
   - **跨会话长期记忆**：`user_memories` 自动注入 System Prompt，支持手动增删或在对话中让 AI 自动保存偏好与黑白名单。
   - **短期上下文滚动压缩**：超限时自动将早期对话压缩为 `session.summary`，保留最近轮次原文，防止长聊爆上下文。
   - **PromptOps 与可观测性**：4 个版本化 Markdown 模板（`prompts/*_v1.md`）、严格 JSON Schema 校验、全链路 `llm_traces` Token/耗时日志与 6 类交易员自动化回归评测。

---

## 快速启动

### 1. 配置 DeepSeek API Key

```bash
cp .env.example .env
# 编辑 .env，填入 DEEPSEEK_API_KEY=sk-...
```

### 2. 启动 V2 可视化 Web 研究台

```bash
PYTHONPATH=src python3 -m polymarket_agent.cli serve --host 127.0.0.1 --port 8765
```

在浏览器打开 `http://127.0.0.1:8765` 即可使用 5 大功能页签：
- **批量海选工作流 (HITL)** · **单地址深度体检** · **智能模拟跟单 (4h AI 复盘)** · **AI 对话助手 (多轮追问 & 记忆)** · **历史任务与 LLM 追踪**

### 3. CLI 与自动化测试

```bash
# 运行 6 类典型交易员回归评测
PYTHONPATH=src python3 -m polymarket_agent.cli eval

# 在线体检单个真实 Polymarket 钱包地址（Polymarket Data API v2）
PYTHONPATH=src python3 -m polymarket_agent.cli inspect 0x目标钱包地址 --delay 60 --capital 5000

# 运行全量自动化测试（V0 + V1 + 模拟跟单 + V2 对话与记忆）
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

> 免责声明：本项目仅用于链上数据研究与 Agent 工程学习，不构成任何投资建议。
