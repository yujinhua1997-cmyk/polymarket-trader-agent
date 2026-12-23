# Polymarket 跟单交易员调研助手 Agent（V1）

基于 **Python（零第三方依赖）+ DeepSeek** 构建的 Polymarket 跟单交易员调研助手，现已升级至 **V1（工作流状态机 + 异步长任务 SSE + 人工复核门禁 HITL + 可视化 Web 研究台）**。

---

## 核心能力（V0 + V1）

1. **确定性量化与硬风控引擎**（`src/polymarket_agent/analytics/quant_engine.py`）：纯 Python 精确计算胜率、盈亏比、回撤、**跟单延迟衰减模拟**，自动拦截 `MM_BOT`（做市商）、`ONE_HIT_LOTTERY`（一次性彩票）、`HIGH_SLIPPAGE`（抢新闻高滑点）与 `LOW_LIQUIDITY`（冷门小盘口）。
2. **显式工作流编排与 Checkpoint（V1 新增）**（`src/polymarket_agent/workflows/batch_workflow.py`）：
   - 5 节点状态图：`1. 意图解析 → 2. 拉取候选池 → 3. 量化筛选与画像 → 4. 人工复核 (HITL) → 5. 组合对比研报`
   - 每节点落盘 SQLite Checkpoint，支持在「人工复核」节点暂停，待用户勾选候选人后再从断点恢复执行组合对比。
3. **异步长任务调度与 SSE 实时推送（V1 新增）**（`src/polymarket_agent/tasks/manager.py`）：后台线程池执行耗时海选任务，支持实时 SSE 事件流、断线续传和中途一键取消。
4. **可视化 Web 研究台（V1 新增）**（`src/polymarket_agent/web/`）：
   - **批量海选工作流**：实时状态机进度图、SSE 事件终端、候选榜单勾选复核与 DeepSeek 组合配比卡片。
   - **单地址深度体检**：支持输入真实 `0x...` 钱包地址或一键体验 6 类内置样例。
   - **历史任务与 LLM 追踪**：支持任意历史任务回放、报告弹窗查看与 `llm_traces` Token/耗时监控。
5. **PromptOps 工程化**：版本化模板（`prompts/intent_parser_v1.md`、`prompts/trader_profiler_v1.md`、`prompts/portfolio_comparator_v1.md`），强 JSON 校验与硬风控护栏。

---

## 快速启动

### 1. 启动 V1 可视化 Web 研究台（推荐）

```bash
PYTHONPATH=src python3 -m polymarket_agent.cli serve --host 127.0.0.1 --port 8765
```

启动后在浏览器打开 `http://127.0.0.1:8765` 即可使用完整界面。

### 2. CLI 快捷命令

```bash
# 运行 6 类典型交易员回归评测
PYTHONPATH=src python3 -m polymarket_agent.cli eval

# 离线/在线样例体验
PYTHONPATH=src python3 -m polymarket_agent.cli demo --case swing_alpha --live-deepseek

# 在线体检单个真实 Polymarket 钱包地址
PYTHONPATH=src python3 -m polymarket_agent.cli inspect 0x你的目标钱包地址 --delay 60 --capital 5000

# 运行全量自动化测试（V0 + V1）
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

> 免责声明：本项目仅用于链上数据研究与 Agent 工程学习，不构成任何投资建议。
