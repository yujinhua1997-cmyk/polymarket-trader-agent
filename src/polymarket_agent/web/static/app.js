/* Polymarket 跟单交易员调研助手 V1 前端交互逻辑（REST + SSE + HITL） */

const state = {
  workflowNodes: [],
  demoCases: [],
  activeBatchTaskId: null,
  activeBatchES: null,
  activeBatchCards: [],
  activeSingleES: null,
  activeSingleReport: null,
  copySubscriptions: [],
  selectedCopySubId: null,
  enrollBaselineMetrics: {},
  chatSessions: [],
  activeSessionId: null,
};

const $ = (id) => document.getElementById(id);

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtUsd(val) {
  const n = Number(val || 0);
  const sign = n < 0 ? "-" : "";
  return `${sign}$${Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function fmtPct(val) {
  return `${(Number(val || 0) * 100).toFixed(1)}%`;
}

function fmtTime(ts) {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleTimeString("zh-CN", { hour12: false });
}

function fmtDateTime(ts) {
  if (!ts) return "-";
  return new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false });
}

function statusBadgeClass(status) {
  if (status === "completed") return "badge-pass";
  if (status === "waiting_review") return "badge-warn";
  if (status === "failed" || status === "cancelled") return "badge-reject";
  return "badge-running";
}

function tagBadgeHtml(passed, tag) {
  const cls = passed ? "badge-pass" : "badge-reject";
  return `<span class="badge ${cls}">${escapeHtml(tag)}</span>`;
}

function verdictBadgeHtml(verdict) {
  if (!verdict) return `<span class="badge">-</span>`;
  const cls = verdict === "RECOMMEND" ? "badge-pass" : verdict === "AVOID" ? "badge-reject" : "badge-warn";
  return `<span class="badge ${cls}">${escapeHtml(verdict)}</span>`;
}

async function apiFetch(url, options = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await resp.json();
  if (!resp.ok) {
    throw new Error(data.error || `HTTP ${resp.status}`);
  }
  return data;
}

/* ---------- 初始化与顶部状态 ---------- */
async function loadHealth() {
  try {
    const info = await apiFetch("/api/health");
    state.workflowNodes = info.workflow_nodes || [];
    state.demoCases = info.demo_cases || [];

    const dsPill = $("deepseek-pill");
    if (info.deepseek_configured) {
      dsPill.textContent = `DeepSeek 已就绪 (${info.deepseek_model})`;
      dsPill.className = "pill pill-ok";
    } else {
      dsPill.textContent = "DeepSeek 未配置（离线/Mock 模式）";
      dsPill.className = "pill pill-warn";
      $("batch-use-deepseek").checked = false;
      $("single-use-deepseek").checked = false;
    }

    const s = info.stats || {};
    $("stats-pill").textContent = `任务 ${s.tasks_count || 0} · 模拟跟单 ${s.copy_active_count || 0} · 会话 ${s.sessions_count || 0} · 记忆 ${s.memories_count || 0} · Traces ${s.llm_traces_count || 0}`;

    const sched = info.copy_scheduler || {};
    const schedPill = $("scheduler-pill");
    if (sched.running) {
      schedPill.textContent = `4h 复盘守护: 运行中 (已自动复盘 ${sched.total_auto_reviews || 0} 次)`;
      schedPill.className = "pill pill-ok";
    } else {
      schedPill.textContent = "4h 复盘守护: 未启动";
      schedPill.className = "pill pill-warn";
    }

    renderDemoChips();
  } catch (err) {
    $("deepseek-pill").textContent = `服务异常: ${err.message}`;
    $("deepseek-pill").className = "pill pill-warn";
  }
}

function renderDemoChips() {
  const wrap = $("single-demo-chips");
  wrap.innerHTML = "";
  state.demoCases.forEach((c) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "chip";
    btn.textContent = `${c.key} · ${c.label.split("（")[0]}`;
    btn.addEventListener("click", () => {
      document.querySelectorAll("#single-demo-chips .chip").forEach((el) => el.classList.remove("active"));
      btn.classList.add("active");
      $("single-address").value = c.address;
      $("single-demo-key").value = c.key;
    });
    wrap.appendChild(btn);
  });
}

/* ---------- Tab 切换 ---------- */
function switchTab(tabName) {
  document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
  if (tabName === "history") {
    loadHistoryPanel();
  }
  if (tabName === "copy") {
    loadCopyPortfolio();
  }
  if (tabName === "chat") {
    loadChatWorkspace();
  }
}

/* ---------- 工作流节点状态图与 SSE 日志 ---------- */
function renderWorkflowNodes(currentNode, completedNodes = [], taskStatus = "running") {
  const wrap = $("workflow-nodes");
  wrap.innerHTML = "";
  const doneSet = new Set(completedNodes);
  state.workflowNodes.forEach((node) => {
    let cls = "wf-node";
    let icon = "○";
    if (doneSet.has(node.id) || taskStatus === "completed") {
      cls += " done";
      icon = "✓";
    } else if (node.id === currentNode) {
      if (taskStatus === "waiting_review") {
        cls += " waiting";
        icon = "⏸";
      } else if (taskStatus === "failed" || taskStatus === "cancelled") {
        cls += " failed";
        icon = "✕";
      } else {
        cls += " active";
        icon = "●";
      }
    }
    const div = document.createElement("div");
    div.className = cls;
    div.innerHTML = `<span>${escapeHtml(node.label)}</span><span>${icon}</span>`;
    wrap.appendChild(div);
  });
}

function appendSseLog(evt) {
  const log = $("sse-log");
  const line = document.createElement("div");
  line.className = "sse-line";
  line.innerHTML = `
    <span class="sse-time">${fmtTime(evt.created_at)}</span>
    <span class="sse-node">[${escapeHtml(evt.node || evt.event_type)}]</span>
    <span class="sse-msg">${escapeHtml(evt.message)}</span>
  `;
  log.appendChild(line);
  log.scrollTop = log.scrollHeight;
}

function updateProgress(cur, total) {
  const pct = total > 0 ? Math.min(100, Math.round((cur / total) * 100)) : 0;
  $("progress-fill").style.width = `${pct}%`;
  $("progress-label").textContent = `${cur} / ${total}`;
}

/* ---------- 候选榜单与 HITL 复核 ---------- */
function renderCandidatesTable(cards, recommendedAddresses = [], selectedAddresses = [], allowCheck = false) {
  state.activeBatchCards = cards || [];
  const tbody = $("candidates-tbody");
  tbody.innerHTML = "";

  if (!cards || cards.length === 0) {
    $("candidates-panel").classList.add("hidden");
    return;
  }
  $("candidates-panel").classList.remove("hidden");

  const defaultChecked = new Set(
    (selectedAddresses && selectedAddresses.length > 0 ? selectedAddresses : recommendedAddresses).map((a) => a.toLowerCase())
  );

  cards.forEach((card, idx) => {
    const m = card.metrics;
    const fv = m.filter_verdict;
    const checked = defaultChecked.has(card.address.toLowerCase());
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td>
        <input type="checkbox" class="cand-check" value="${escapeHtml(card.address)}"
          ${checked ? "checked" : ""} ${allowCheck ? "" : "disabled"} />
      </td>
      <td>
        <div><strong>${escapeHtml(card.display_name || card.address.slice(0, 10))}</strong></div>
        <div class="mono">${escapeHtml(card.address.slice(0, 14))}...${escapeHtml(card.address.slice(-4))}</div>
      </td>
      <td><strong>${Number(m.copyability_score).toFixed(1)}</strong> / 100</td>
      <td>${tagBadgeHtml(fv.passed, fv.tag)}</td>
      <td class="${m.total_pnl_usd >= 0 ? "pos" : "neg"}">${fmtUsd(m.total_pnl_usd)}<br><span class="mono">ROI ${fmtPct(m.overall_roi)}</span></td>
      <td class="${m.delayed_total_pnl_usd >= 0 ? "pos" : "neg"}">${fmtUsd(m.delayed_total_pnl_usd)}<br><span class="mono">留存 ${fmtPct(m.delay_retention_ratio)}</span></td>
      <td>${fmtPct(m.win_rate)}<br><span class="mono">PF ${Number(m.profit_factor).toFixed(2)}</span></td>
      <td>${Number(m.median_holding_hours).toFixed(1)}h<br><span class="mono">流动性 ${fmtUsd(m.median_market_liquidity_usd)}</span></td>
      <td>${verdictBadgeHtml(card.llm_profile?.verdict)}</td>
      <td>
        <div class="row-actions">
          <button type="button" class="btn btn-secondary btn-detail" data-idx="${idx}">详情</button>
          <button type="button" class="btn btn-primary btn-sm btn-enroll-card" data-idx="${idx}">+ 模拟跟单</button>
        </div>
      </td>
    `;
    tbody.appendChild(tr);
  });

  tbody.querySelectorAll(".btn-detail").forEach((btn) => {
    btn.addEventListener("click", () => {
      const card = state.activeBatchCards[Number(btn.dataset.idx)];
      if (card) openTraderModal(card);
    });
  });

  tbody.querySelectorAll(".btn-enroll-card").forEach((btn) => {
    btn.addEventListener("click", () => {
      const card = state.activeBatchCards[Number(btn.dataset.idx)];
      if (card) openEnrollModalFromReport(card);
    });
  });
}

function renderComparisonReport(result) {
  const panel = $("comparison-panel");
  if (!result || !result.comparison) {
    panel.classList.add("hidden");
    return;
  }
  panel.classList.remove("hidden");

  const comp = result.comparison;
  const meta = result.comparison_meta || {};
  const usage = meta.token_usage || {};
  $("comparison-meta").textContent = `模型: ${meta.model || "-"} ${usage.total_tokens ? `· Tokens: ${usage.total_tokens}` : ""}`;

  const allocHtml = (comp.recommended_allocation || [])
    .map(
      (a) => `
      <div class="alloc-card">
        <div style="display:flex;justify-content:space-between;align-items:center;">
          <strong>${escapeHtml(a.label)}</strong>
          <span class="badge badge-pass">建议配比 ${Number(a.weight_pct).toFixed(1)}%</span>
        </div>
        <div class="mono" style="margin-top:4px;">${escapeHtml(a.address)}</div>
        <div class="alloc-bar"><div class="alloc-fill" style="width:${Math.min(100, Number(a.weight_pct))}%"></div></div>
        <p style="font-size:13px;margin:8px 0;">${escapeHtml(a.rationale)}</p>
        ${
          a.avoid_categories && a.avoid_categories.length
            ? `<div style="font-size:12px;color:#fca5a5;">建议避开板块: ${escapeHtml(a.avoid_categories.join(", "))}</div>`
            : ""
        }
        <div style="margin-top:10px;">
          <button type="button" class="btn btn-primary btn-sm btn-enroll-alloc"
            data-addr="${escapeHtml(a.address)}"
            data-label="${escapeHtml(a.label)}"
            data-avoid="${escapeHtml((a.avoid_categories || []).join(","))}">+ 加入模拟跟单</button>
        </div>
      </div>`
    )
    .join("");

  $("comparison-content").innerHTML = `
    <div class="section-block" style="margin-top:0;">
      <h4>核心结论</h4>
      <p style="margin:0;font-size:14px;">${escapeHtml(comp.executive_summary)}</p>
    </div>
    <div class="alloc-grid">${allocHtml}</div>
    <div class="section-block">
      <h4>板块互补性与相关性分析</h4>
      <p style="margin:0;font-size:13px;">${escapeHtml(comp.complementarity_analysis)}</p>
    </div>
    <div class="two-col">
      <div class="section-block">
        <h4>组合层风险警告</h4>
        <ul>${(comp.portfolio_red_flags || []).map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul>
      </div>
      <div class="section-block">
        <h4>跟单执行纪律</h4>
        <ul>${(comp.execution_playbook || []).map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul>
      </div>
    </div>
  `;

  $("comparison-content").querySelectorAll(".btn-enroll-alloc").forEach((btn) => {
    btn.addEventListener("click", () => {
      const addr = btn.dataset.addr;
      const matchCard = state.activeBatchCards.find((c) => c.address.toLowerCase() === addr.toLowerCase());
      if (matchCard) {
        openEnrollModalFromReport(matchCard, btn.dataset.avoid ? btn.dataset.avoid.split(",") : null);
      } else {
        openCopyModal({
          mode: "enroll",
          address: addr,
          display_name: btn.dataset.label || addr.slice(0, 12),
          avoid_categories: btn.dataset.avoid ? btn.dataset.avoid.split(",") : [],
        });
      }
    });
  });
}

/* ---------- 渲染单个交易员完整体检内容（复用于弹窗与单地址 Tab） ---------- */
function renderTraderDetailHtml(report) {
  const m = report.metrics;
  const fv = m.filter_verdict;
  const p = report.llm_profile;

  const catsRows = Object.entries(m.category_breakdown || {})
    .map(
      ([cat, s]) => `
      <tr>
        <td>${escapeHtml(cat)}</td>
        <td>${Number(s.markets)}</td>
        <td>${fmtPct(s.win_rate)}</td>
        <td class="${s.pnl_usd >= 0 ? "pos" : "neg"}">${fmtUsd(s.pnl_usd)}</td>
        <td>${fmtPct(s.roi)}</td>
      </tr>`
    )
    .join("");

  const winnersHtml = (report.top_winning_markets || [])
    .map(
      (x) =>
        `<li>[${escapeHtml(x.category)}] ${escapeHtml(x.market_title)} · <span class="pos">${fmtUsd(x.net_pnl_usd)}</span>（延迟模拟 ${fmtUsd(x.delayed_pnl_usd)}，持仓 ${Number(x.holding_hours).toFixed(1)}h）</li>`
    )
    .join("");

  const losersHtml = (report.top_losing_markets || [])
    .map(
      (x) =>
        `<li>[${escapeHtml(x.category)}] ${escapeHtml(x.market_title)} · <span class="neg">${fmtUsd(x.net_pnl_usd)}</span>（持仓 ${Number(x.holding_hours).toFixed(1)}h）</li>`
    )
    .join("");

  const llmHtml = p
    ? `
      <div class="section-block">
        <h4>DeepSeek 定性画像（${escapeHtml(p.model)} / Prompt ${escapeHtml(p.prompt_version)}）</h4>
        <div style="margin-bottom:8px;">最终建议: ${verdictBadgeHtml(p.verdict)} · 置信度: <span class="badge">${escapeHtml(p.confidence)}</span></div>
        <p style="font-size:13px;margin:6px 0;"><strong>风格定性：</strong>${escapeHtml(p.style_summary)}</p>
        <p style="font-size:13px;margin:6px 0;"><strong>盈利归因：</strong>${escapeHtml(p.edge_hypothesis)}</p>
        <div class="two-col">
          <div>
            <strong style="font-size:12px;color:#34d399;">核心优势</strong>
            <ul>${(p.strengths || []).map((s) => `<li>${escapeHtml(s)}</li>`).join("")}</ul>
          </div>
          <div>
            <strong style="font-size:12px;color:#fca5a5;">风险红旗</strong>
            <ul>${(p.red_flags || []).map((s) => `<li>${escapeHtml(s)}</li>`).join("")}</ul>
          </div>
        </div>
        <p style="font-size:13px;margin:10px 0 0;"><strong>跟单执行建议：</strong>${escapeHtml(p.copy_advice?.execution_notes || "-")}</p>
      </div>`
    : `<div class="section-block"><h4>DeepSeek 定性画像</h4><p class="hint">本次体检未启用 LLM 定性分析。</p></div>`;

  return `
    <div style="margin-bottom:12px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
      <span class="mono">${escapeHtml(report.address)}</span>
      ${tagBadgeHtml(fv.passed, fv.tag)}
      <span class="badge">可跟单分 ${Number(m.copyability_score).toFixed(1)} / 100</span>
    </div>
    ${
      fv.reasons && fv.reasons.length
        ? `<div class="section-block" style="border-color:rgba(239,68,68,.4);margin-bottom:12px;">
            <h4 style="color:#fca5a5;">硬风控说明</h4>
            <ul>${fv.reasons.map((r) => `<li>${escapeHtml(r)}</li>`).join("")}</ul>
          </div>`
        : ""
    }
    <div class="kpi-grid">
      <div class="kpi"><div class="kpi-label">原始总收益 / ROI</div><div class="kpi-val ${m.total_pnl_usd >= 0 ? "pos" : "neg"}">${fmtUsd(m.total_pnl_usd)} (${fmtPct(m.overall_roi)})</div></div>
      <div class="kpi"><div class="kpi-label">延迟 ${m.sim_delay_seconds}s 模拟收益</div><div class="kpi-val ${m.delayed_total_pnl_usd >= 0 ? "pos" : "neg"}">${fmtUsd(m.delayed_total_pnl_usd)}</div></div>
      <div class="kpi"><div class="kpi-label">延迟收益留存率</div><div class="kpi-val">${fmtPct(m.delay_retention_ratio)}</div></div>
      <div class="kpi"><div class="kpi-label">胜率 / 盈亏比</div><div class="kpi-val">${fmtPct(m.win_rate)} / ${Number(m.profit_factor).toFixed(2)}</div></div>
      <div class="kpi"><div class="kpi-label">市场数 / 成交笔数</div><div class="kpi-val">${m.unique_markets} / ${m.total_trades}</div></div>
      <div class="kpi"><div class="kpi-label">中位持仓 / 均价</div><div class="kpi-val">${Number(m.median_holding_hours).toFixed(1)}h / ${Number(m.avg_entry_price).toFixed(3)}</div></div>
      <div class="kpi"><div class="kpi-label">双边挂单占比 / 集中度</div><div class="kpi-val">${fmtPct(m.both_sides_market_ratio)} / ${fmtPct(m.top_market_profit_share)}</div></div>
      <div class="kpi"><div class="kpi-label">最大回撤 / 中位流动性</div><div class="kpi-val">${fmtUsd(m.max_drawdown_usd)} / ${fmtUsd(m.median_market_liquidity_usd)}</div></div>
    </div>
    ${
      catsRows
        ? `<div class="section-block"><h4>细分板块表现</h4>
            <table class="data-table">
              <thead><tr><th>板块</th><th>市场数</th><th>胜率</th><th>净收益</th><th>ROI</th></tr></thead>
              <tbody>${catsRows}</tbody>
            </table>
          </div>`
        : ""
    }
    <div class="two-col">
      <div class="section-block"><h4>代表性盈利市场</h4><ul>${winnersHtml || "<li>无</li>"}</ul></div>
      <div class="section-block"><h4>代表性亏损市场</h4><ul>${losersHtml || "<li>无</li>"}</ul></div>
    </div>
    ${llmHtml}
  `;
}

function openTraderModal(reportObj) {
  $("modal-title").textContent = `交易员体检详情 · ${reportObj.display_name || reportObj.address}`;
  $("modal-body").innerHTML = renderTraderDetailHtml(reportObj);
  $("detail-modal").classList.remove("hidden");
}

function closeTraderModal() {
  $("detail-modal").classList.add("hidden");
}

/* ---------- 绑定与回放批量海选任务 ---------- */
function applyBatchTaskSnapshot(task) {
  state.activeBatchTaskId = task.task_id;
  $("workflow-panel").classList.remove("hidden");
  $("active-task-meta").textContent = `当前任务: ${task.task_id}`;

  const badge = $("task-status-badge");
  badge.textContent = task.status;
  badge.className = `badge ${statusBadgeClass(task.status)}`;

  const cp = task.checkpoint || {};
  $("parsed-summary").textContent = cp.parsed_constraints?.summary
    ? `解析策略：${cp.parsed_constraints.summary}`
    : "";

  renderWorkflowNodes(task.current_node, cp.completed_nodes || [], task.status);
  updateProgress(task.progress_current || 0, task.progress_total || 0);

  const isRunning = task.status === "running" || task.status === "pending";
  const isWaiting = task.status === "waiting_review";
  $("btn-cancel-batch").classList.toggle("hidden", !(isRunning || isWaiting));
  $("hitl-banner").classList.toggle("hidden", !isWaiting);

  const cards = (task.result && task.result.candidates) || cp.candidate_cards || [];
  renderCandidatesTable(cards, cp.recommended_addresses || [], cp.selected_addresses || [], isWaiting);
  renderComparisonReport(task.result);
}

function subscribeBatchTask(taskId, afterId = 0) {
  if (state.activeBatchES) {
    state.activeBatchES.close();
    state.activeBatchES = null;
  }

  const es = new EventSource(`/api/tasks/${encodeURIComponent(taskId)}/stream?after_id=${afterId}`);
  state.activeBatchES = es;

  const handleEvent = (e) => {
    const evt = JSON.parse(e.data);
    appendSseLog(evt);
    if (evt.payload && typeof evt.payload.current === "number" && typeof evt.payload.total === "number") {
      updateProgress(evt.payload.current, evt.payload.total);
    }
    if (evt.event_type === "node_enter") {
      renderWorkflowNodes(evt.node, [], "running");
      $("task-status-badge").textContent = "running";
      $("task-status-badge").className = "badge badge-running";
    }
    if (evt.event_type === "candidate_done" && evt.payload && evt.payload.card) {
      const existing = state.activeBatchCards.filter((c) => c.address !== evt.payload.card.address);
      existing.push(evt.payload.card);
      renderCandidatesTable(existing, [], [], false);
    }
  };

  ["created", "node_enter", "node_info", "node_warn", "progress", "candidate_done", "candidate_error", "waiting_review", "review_submitted", "completed", "failed", "cancelled", "cancel_requested"].forEach(
    (name) => es.addEventListener(name, handleEvent)
  );

  es.addEventListener("task_snapshot", (e) => {
    const task = JSON.parse(e.data);
    applyBatchTaskSnapshot(task);
    es.close();
    state.activeBatchES = null;
    loadHealth();
  });

  es.onerror = () => {
    es.close();
    state.activeBatchES = null;
  };
}

async function replayTaskById(taskId) {
  const task = await apiFetch(`/api/tasks/${encodeURIComponent(taskId)}`);
  if (task.task_type === "batch_scan") {
    switchTab("batch");
    $("sse-log").innerHTML = "";
    (task.events || []).forEach(appendSseLog);
    applyBatchTaskSnapshot(task);
    if (task.status === "running" || task.status === "pending") {
      const lastId = task.events && task.events.length ? task.events[task.events.length - 1].id : 0;
      subscribeBatchTask(task.task_id, lastId);
    }
  } else {
    switchTab("single");
    if (task.result && task.result.report) {
      showSingleResult(task.result.report);
    }
  }
}

/* ---------- 单地址体检 ---------- */
function showSingleResult(report) {
  state.activeSingleReport = report;
  $("single-result-panel").classList.remove("hidden");
  $("btn-single-enroll").classList.remove("hidden");
  const badge = $("single-verdict-badge");
  const fv = report.metrics.filter_verdict;
  badge.textContent = `${fv.tag} · ${Number(report.metrics.copyability_score).toFixed(1)}分`;
  badge.className = `badge ${fv.passed ? "badge-pass" : "badge-reject"}`;
  $("single-result-content").innerHTML = renderTraderDetailHtml(report);
}

/* ---------- 智能模拟跟单 & 4h AI 复盘面板 ---------- */
function copyStatusBadge(status) {
  if (status === "active") return `<span class="badge badge-pass">跟单中 ACTIVE</span>`;
  if (status === "paused") return `<span class="badge badge-warn">已暂停 PAUSED</span>`;
  return `<span class="badge badge-reject">已停止 STOPPED</span>`;
}

function aiActionBadge(action) {
  if (action === "KEEP") return `<span class="badge badge-pass">KEEP 保持跟单</span>`;
  if (action === "ADJUST_PARAMS") return `<span class="badge badge-running">ADJUST_PARAMS 调整参数</span>`;
  if (action === "PAUSE") return `<span class="badge badge-warn">PAUSE 暂停观察</span>`;
  return `<span class="badge badge-reject">STOP 停止跟单</span>`;
}

function orderStatusBadge(status) {
  if (status === "FILLED") return `<span class="badge badge-pass">已成交</span>`;
  if (status === "STOPPED_OUT") return `<span class="badge badge-warn">触发止损</span>`;
  if (status === "SKIPPED_AVOID_CATEGORY") return `<span class="badge badge-reject">黑名单拦截</span>`;
  if (status === "SKIPPED_SLIPPAGE") return `<span class="badge badge-reject">滑点超限拦截</span>`;
  return `<span class="badge">${escapeHtml(status)}</span>`;
}

function openEnrollModalFromReport(report, overrideAvoid = null) {
  const m = report.metrics || {};
  const advice = report.llm_profile?.copy_advice || {};
  const losingCats = Object.entries(m.category_breakdown || {})
    .filter(([, v]) => Number(v.pnl_usd) < 0)
    .map(([k]) => k);

  state.enrollBaselineMetrics = {
    copyability_score: m.copyability_score,
    win_rate: m.win_rate,
    overall_roi: m.overall_roi,
    delay_retention_ratio: m.delay_retention_ratio,
  };

  openCopyModal({
    mode: "enroll",
    address: report.address,
    display_name: report.display_name || `${report.address.slice(0, 10)}...${report.address.slice(-4)}`,
    allocation_usd: 1000,
    max_position_pct: advice.suggested_position_cap_pct && advice.suggested_position_cap_pct > 0 ? advice.suggested_position_cap_pct : 5,
    max_delay_seconds: advice.max_recommended_delay_seconds && advice.max_recommended_delay_seconds > 0 ? Math.min(300, advice.max_recommended_delay_seconds) : (m.sim_delay_seconds || 60),
    max_slippage_cents: 0.025,
    stop_loss_pct: 0.30,
    max_drawdown_stop_pct: 0.15,
    review_interval_hours: 4,
    avoid_categories: overrideAvoid || losingCats,
    auto_apply_ai: true,
  });
}

function openCopyModal(opts) {
  const isEdit = opts.mode === "edit";
  $("copy-modal-title").textContent = isEdit ? `编辑跟单参数 · ${opts.display_name}` : `加入智能模拟跟单 · ${opts.display_name}`;
  $("cm-mode").value = isEdit ? "edit" : "enroll";
  $("cm-sub-id").value = opts.sub_id || "";
  $("cm-address").value = opts.address || "";
  $("cm-demo-key").value = opts.demo_key || "";
  $("cm-name").value = opts.display_name || "";
  $("cm-name").disabled = isEdit;
  $("cm-allocation").value = opts.allocation_usd ?? 1000;
  $("cm-allocation").disabled = isEdit;
  $("cm-max-pos").value = opts.max_position_pct ?? 5;
  $("cm-delay").value = opts.max_delay_seconds ?? 60;
  $("cm-slippage").value = opts.max_slippage_cents ?? 0.025;
  $("cm-sl").value = opts.stop_loss_pct ?? 0.30;
  $("cm-dd").value = opts.max_drawdown_stop_pct ?? 0.15;
  $("cm-interval").value = opts.review_interval_hours ?? 4;
  $("cm-avoid").value = (opts.avoid_categories || []).join(", ");
  $("cm-auto-apply").checked = opts.auto_apply_ai !== false;
  $("cm-submit-btn").textContent = isEdit ? "保存参数修改" : "确认加入并开始模拟跟单";
  $("copy-modal").classList.remove("hidden");
}

function closeCopyModal() {
  $("copy-modal").classList.add("hidden");
}

async function loadCopyPortfolio() {
  try {
    const data = await apiFetch("/api/copy/overview");
    state.copySubscriptions = data.subscriptions || [];
    const s = data.summary || {};
    const sched = data.scheduler || {};

    $("copy-scheduler-detail").textContent =
      `4h 后台复盘守护：${sched.running ? "运行中" : "已停止"} · 轮询间隔 ${sched.poll_interval_seconds || 30}s · ` +
      `上次巡检 ${sched.last_tick_at ? fmtTime(sched.last_tick_at) : "刚刚"} · 累计自动复盘 ${sched.total_auto_reviews || 0} 次`;

    $("copy-kpi-grid").innerHTML = `
      <div class="kpi"><div class="kpi-label">活跃 / 暂停 / 已停跟单</div><div class="kpi-val">${s.active_count || 0} / ${s.paused_count || 0} / ${s.stopped_count || 0}</div></div>
      <div class="kpi"><div class="kpi-label">总模拟分配资金</div><div class="kpi-val">${fmtUsd(s.total_allocation_usd)}</div></div>
      <div class="kpi"><div class="kpi-label">当前模拟总净值</div><div class="kpi-val">${fmtUsd(s.total_equity_usd)}</div></div>
      <div class="kpi"><div class="kpi-label">累计模拟盈亏 / ROI</div><div class="kpi-val ${(s.total_pnl_usd || 0) >= 0 ? "pos" : "neg"}">${fmtUsd(s.total_pnl_usd)} (${fmtPct(s.total_roi)})</div></div>
    `;

    const tbody = $("copy-subs-tbody");
    if (state.copySubscriptions.length === 0) {
      tbody.innerHTML = `<tr><td colspan="8" class="hint">暂无模拟跟单交易员。请先在「批量海选工作流」或「单地址深度体检」中点击「+ 模拟跟单」添加交易员。</td></tr>`;
      $("copy-detail-panel").classList.add("hidden");
      return;
    }

    tbody.innerHTML = state.copySubscriptions
      .map((sub) => {
        const pnl = Number(sub.equity_usd) - Number(sub.allocation_usd);
        const roi = Number(sub.allocation_usd) > 0 ? pnl / Number(sub.allocation_usd) : 0;
        const avoidTxt = sub.avoid_categories && sub.avoid_categories.length ? sub.avoid_categories.join(",") : "无";
        const isSelected = state.selectedCopySubId === sub.sub_id;
        const orderCnt = Number(sub.orders_count ?? 0);
        const startPauseBtn =
          sub.status === "active"
            ? `<button type="button" class="btn btn-secondary btn-copy-status" data-id="${escapeHtml(sub.sub_id)}" data-status="paused">暂停</button>
               <button type="button" class="btn btn-danger btn-sm btn-copy-status" data-id="${escapeHtml(sub.sub_id)}" data-status="stopped">停止</button>`
            : `<button type="button" class="btn btn-primary btn-sm btn-copy-status" data-id="${escapeHtml(sub.sub_id)}" data-status="active">启动跟单</button>
               ${
                 sub.status === "paused"
                   ? `<button type="button" class="btn btn-danger btn-sm btn-copy-status" data-id="${escapeHtml(sub.sub_id)}" data-status="stopped">停止</button>`
                   : ""
               }`;
        return `
          <tr data-sub-id="${escapeHtml(sub.sub_id)}" class="${isSelected ? "row-selected" : ""}">
            <td>
              <div><strong>${escapeHtml(sub.display_name)}</strong> <span class="badge">${escapeHtml(sub.source)}</span></div>
              <div class="mono">${escapeHtml(sub.address.slice(0, 14))}...${escapeHtml(sub.address.slice(-4))}</div>
            </td>
            <td>${copyStatusBadge(sub.status)}</td>
            <td>${fmtUsd(sub.allocation_usd)}<br><strong class="mono">净值 ${fmtUsd(sub.equity_usd)}</strong></td>
            <td class="${pnl >= 0 ? "pos" : "neg"}">${fmtUsd(pnl)} (${fmtPct(roi)})<br><span class="mono">最大回撤 ${fmtPct(sub.max_drawdown_pct)} / 熔断 ${fmtPct(sub.max_drawdown_stop_pct)}</span></td>
            <td class="mono">仓位≤${sub.max_position_pct}% · 延迟≤${sub.max_delay_seconds}s<br>滑点≤${sub.max_slippage_cents} · 止损${fmtPct(sub.stop_loss_pct)} · 避开:${escapeHtml(avoidTxt)}</td>
            <td class="mono">每 ${sub.review_interval_hours}h<br>${sub.status === "active" ? fmtDateTime(sub.next_review_at) : "-"}</td>
            <td>${sub.auto_apply_ai ? `<span class="badge badge-pass">自动生效</span>` : `<span class="badge badge-warn">仅建议</span>`}</td>
            <td>
              <div class="row-actions">
                <button type="button" class="btn btn-secondary btn-copy-view" data-id="${escapeHtml(sub.sub_id)}">明细 (${orderCnt}笔)</button>
                ${startPauseBtn}
                <button type="button" class="btn btn-warning btn-sm btn-copy-review" data-id="${escapeHtml(sub.sub_id)}">立即AI复盘</button>
              </div>
            </td>
          </tr>`;
      })
      .join("");

    tbody.querySelectorAll(".btn-copy-view").forEach((b) =>
      b.addEventListener("click", () => loadCopyDetail(b.dataset.id, true))
    );
    tbody.querySelectorAll(".btn-copy-status").forEach((b) =>
      b.addEventListener("click", () => setCopyStatus(b.dataset.id, b.dataset.status))
    );
    tbody.querySelectorAll(".btn-copy-review").forEach((b) =>
      b.addEventListener("click", () => triggerAiReview(b.dataset.id, b))
    );

    if (state.selectedCopySubId && state.copySubscriptions.some((x) => x.sub_id === state.selectedCopySubId)) {
      await loadCopyDetail(state.selectedCopySubId, false);
    } else if (state.copySubscriptions.length > 0) {
      await loadCopyDetail(state.copySubscriptions[0].sub_id, false);
    }
  } catch (err) {
    console.error("Failed loading copy portfolio:", err);
  }
}

async function setCopyStatus(subId, nextStatus) {
  const reasonMap = {
    active: "",
    paused: "用户手动暂停模拟跟单",
    stopped: "用户手动停止模拟跟单",
  };
  try {
    await apiFetch(`/api/copy/subscriptions/${encodeURIComponent(subId)}/params`, {
      method: "POST",
      body: JSON.stringify({
        status: nextStatus,
        stop_reason: reasonMap[nextStatus] ?? "",
      }),
    });
    state.selectedCopySubId = subId;
    await loadCopyPortfolio();
    loadHealth();
  } catch (err) {
    alert(`状态更新失败：${err.message}`);
  }
}

async function loadCopyDetail(subId, scrollToDetail = false) {
  try {
    state.selectedCopySubId = subId;
    document.querySelectorAll("#copy-subs-tbody tr[data-sub-id]").forEach((tr) => {
      tr.classList.toggle("row-selected", tr.dataset.subId === subId);
    });

    const detail = await apiFetch(`/api/copy/subscriptions/${encodeURIComponent(subId)}`);
    const panel = $("copy-detail-panel");
    panel.classList.remove("hidden");
    $("copy-detail-title").textContent = `模拟跟单明细 · ${detail.display_name}`;
    const m = detail.post_copy_metrics || {};
    $("copy-detail-subtitle").textContent =
      `状态: ${detail.status.toUpperCase()} | 模拟盈亏 ${fmtUsd(m.paper_pnl_usd)} (${fmtPct(m.paper_roi)}) | ` +
      `总镜像 ${m.total_orders || 0} 笔（已成交 ${m.filled_orders || 0} 笔） · 胜率 ${fmtPct(m.paper_win_rate)} · 平均滑点 ${Number(m.avg_slippage_cents || 0).toFixed(4)}` +
      (detail.stop_reason ? ` | 原因: ${detail.stop_reason}` : "");

    $("btn-detail-start").classList.toggle("hidden", detail.status === "active");
    $("btn-detail-pause").classList.toggle("hidden", detail.status !== "active");
    $("btn-detail-stop").classList.toggle("hidden", detail.status === "stopped");

  const ordersTbody = $("copy-orders-tbody");
  ordersTbody.innerHTML =
    (detail.orders || [])
      .map(
        (o) => `
        <tr>
          <td>
            <div>${escapeHtml(o.market_title)}</div>
            <div class="mono">[${escapeHtml(o.category)}] ${escapeHtml(o.side)} ${escapeHtml(o.outcome)} · ${fmtDateTime(o.trade_ts)}</div>
          </td>
          <td class="mono">${Number(o.trader_price).toFixed(3)} → ${Number(o.sim_fill_price).toFixed(3)}</td>
          <td class="mono">${Number(o.slippage_cents).toFixed(3)}</td>
          <td>${orderStatusBadge(o.status)}${o.skip_reason ? `<div class="mono">${escapeHtml(o.skip_reason)}</div>` : ""}</td>
          <td class="${Number(o.pnl_usd) >= 0 ? "pos" : "neg"}">${fmtUsd(o.pnl_usd)}</td>
        </tr>`
      )
      .join("") || `<tr><td colspan="5" class="hint">暂无模拟成交记录，可点击上方「同步最新成交」触发镜像。</td></tr>`;

  const reviewsWrap = $("copy-reviews-list");
  reviewsWrap.innerHTML =
    (detail.reviews || [])
      .map((r) => {
        const diffLines = Object.keys(r.recommended_params || {})
          .map((k) => {
            const b = JSON.stringify((r.before_params || {})[k]);
            const a = JSON.stringify((r.recommended_params || {})[k]);
            return b !== a ? `${k}: ${b} -> ${a}` : null;
          })
          .filter(Boolean);
        return `
          <div class="review-item">
            <div class="review-head">
              <div>${aiActionBadge(r.action)} <span class="badge">${r.trigger_type === "scheduled_4h" ? "4h 自动巡检" : "手动复盘"}</span></div>
              <span class="mono">${fmtDateTime(r.created_at)} · ${escapeHtml(r.model || "-")}</span>
            </div>
            <p style="margin:6px 0;font-size:13px;">${escapeHtml(r.summary)}</p>
            ${
              r.drift_signals && r.drift_signals.length
                ? `<ul style="margin:6px 0;padding-left:18px;font-size:12px;color:#cbd5e1;">${r.drift_signals.map((x) => `<li>${escapeHtml(x)}</li>`).join("")}</ul>`
                : ""
            }
            ${
              diffLines.length
                ? `<div class="param-diff"><strong>建议参数变更：</strong><br>${diffLines.map(escapeHtml).join("<br>")}</div>`
                : ""
            }
            <div style="margin-top:8px;display:flex;justify-content:space-between;align-items:center;">
              <span class="mono">${r.applied ? "✓ 已自动/人工生效" : "⏳ 尚未生效（仅建议）"}</span>
              ${
                !r.applied && r.action !== "KEEP"
                  ? `<button class="btn btn-primary btn-sm btn-apply-review" data-sub="${escapeHtml(detail.sub_id)}" data-rid="${r.id}">一键采纳此建议</button>`
                  : ""
              }
            </div>
          </div>`;
      })
      .join("") || `<p class="hint">尚无 4 小时 AI 复盘记录。系统将在到期自动执行，或可点击「立即执行 AI 复盘」马上体验。</p>`;

  reviewsWrap.querySelectorAll(".btn-apply-review").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await apiFetch(`/api/copy/subscriptions/${encodeURIComponent(btn.dataset.sub)}/reviews/${btn.dataset.rid}/apply`, {
          method: "POST",
          body: JSON.stringify({}),
        });
        await loadCopyPortfolio();
        loadHealth();
      } catch (err) {
        alert(`采纳失败：${err.message}`);
      }
    });
  });

    if (scrollToDetail) {
      panel.scrollIntoView({ behavior: "smooth", block: "start" });
      const card = panel.querySelector(".card");
      if (card) {
        card.classList.remove("panel-flash");
        void card.offsetWidth;
        card.classList.add("panel-flash");
      }
    }
  } catch (err) {
    console.error("loadCopyDetail failed:", err);
    alert(`加载跟单明细失败：${err.message}`);
  }
}

async function triggerAiReview(subId, btnEl = null) {
  const prevText = btnEl ? btnEl.textContent : "";
  try {
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.textContent = "DeepSeek 复盘中...";
    }
    const res = await apiFetch(`/api/copy/subscriptions/${encodeURIComponent(subId)}/review`, {
      method: "POST",
      body: JSON.stringify({
        use_deepseek: $("batch-use-deepseek").checked,
        sync_before_review: false,
      }),
    });
    await loadCopyPortfolio();
    await loadCopyDetail(subId);
    loadHealth();
    if (res.review) {
      alert(`AI 复盘完成！\n决策：${res.review.action}\n说明：${res.review.summary}`);
    }
  } catch (err) {
    alert(`AI 复盘失败：${err.message}`);
  } finally {
    if (btnEl) {
      btnEl.disabled = false;
      btnEl.textContent = prevText;
    }
  }
}

/* ---------- V2 多轮会话与长期记忆面板 ---------- */
async function loadChatWorkspace() {
  await Promise.all([loadChatSessions(), loadMemories()]);
}

async function loadChatSessions() {
  try {
    const res = await apiFetch("/api/chat/sessions");
    state.chatSessions = res.sessions || [];
    const wrap = $("chat-sessions-list");
    if (state.chatSessions.length === 0) {
      const created = await apiFetch("/api/chat/sessions", {
        method: "POST",
        body: JSON.stringify({ title: "新调研对话" }),
      });
      state.chatSessions = [created];
      state.activeSessionId = created.session_id;
    } else if (!state.activeSessionId || !state.chatSessions.some((s) => s.session_id === state.activeSessionId)) {
      state.activeSessionId = state.chatSessions[0].session_id;
    }

    wrap.innerHTML = state.chatSessions
      .map(
        (s) => `
        <div class="session-item ${s.session_id === state.activeSessionId ? "active" : ""}" data-sid="${escapeHtml(s.session_id)}">
          <div style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">
            <strong>${escapeHtml(s.title)}</strong>
            <div class="mono">${s.message_count || 0} 条消息</div>
          </div>
          <button type="button" class="btn btn-secondary btn-del-sess" data-sid="${escapeHtml(s.session_id)}" title="删除会话">✕</button>
        </div>`
      )
      .join("");

    wrap.querySelectorAll(".session-item").forEach((el) => {
      el.addEventListener("click", (e) => {
        if (e.target.classList.contains("btn-del-sess")) return;
        loadSessionMessages(el.dataset.sid);
      });
    });
    wrap.querySelectorAll(".btn-del-sess").forEach((btn) => {
      btn.addEventListener("click", async (e) => {
        e.stopPropagation();
        await apiFetch(`/api/chat/sessions/${encodeURIComponent(btn.dataset.sid)}/delete`, { method: "POST" });
        if (state.activeSessionId === btn.dataset.sid) state.activeSessionId = null;
        await loadChatSessions();
        loadHealth();
      });
    });

    if (state.activeSessionId) {
      await loadSessionMessages(state.activeSessionId);
    }
  } catch (err) {
    console.error("Failed loading chat sessions:", err);
  }
}

async function loadSessionMessages(sessionId) {
  state.activeSessionId = sessionId;
  document.querySelectorAll(".session-item").forEach((el) => {
    el.classList.toggle("active", el.dataset.sid === sessionId);
  });
  const data = await apiFetch(`/api/chat/sessions/${encodeURIComponent(sessionId)}`);
  const sess = data.session || {};
  $("chat-session-title").textContent = sess.title || "AI 调研追问助手";
  $("chat-summary-banner").textContent = sess.summary
    ? `【已触发上下文滚动压缩摘要】${sess.summary}`
    : "可直接对已体检交易员、历史成交、模拟跟单现状与 4h 复盘记录任意多轮追问，或让 AI 记住你的长期偏好";

  const box = $("chat-messages");
  const msgs = data.messages || [];
  if (msgs.length === 0) {
    box.innerHTML = `<div class="hint" style="margin:auto;text-align:center;">开始提问吧！例如点击上方快捷问题，AI 将自动调用本地 SQLite 工具精准查询并回答。</div>`;
    return;
  }

  box.innerHTML = msgs
    .map((m) => {
      const meta = m.meta || {};
      const traces = meta.tool_traces || [];
      const traceHtml =
        traces.length > 0
          ? `<details class="tool-trace-box">
              <summary>🔧 本轮调用了 ${traces.length} 次本地工具 ${meta.token_usage?.total_tokens ? `· Tokens: ${meta.token_usage.total_tokens}` : ""} ${meta.compacted ? "· 已压缩早期上下文" : ""}</summary>
              ${traces
                .map(
                  (t) =>
                    `<div class="tool-trace-item">• <strong>${escapeHtml(t.tool)}</strong>(${escapeHtml(JSON.stringify(t.arguments || {}))}) ${t.latency_ms !== undefined ? `[${t.latency_ms}ms]` : ""}</div>`
                )
                .join("")}
            </details>`
          : "";
      const footerHtml =
        m.role === "assistant" && meta.model
          ? `<div class="mono" style="margin-top:6px;font-size:11px;">${escapeHtml(meta.model)} · ${fmtTime(m.created_at)}</div>`
          : "";
      return `<div class="chat-bubble ${escapeHtml(m.role)}">${traceHtml}<div>${escapeHtml(m.content)}</div>${footerHtml}</div>`;
    })
    .join("");
  box.scrollTop = box.scrollHeight;
}

async function loadMemories() {
  try {
    const res = await apiFetch("/api/memories");
    const items = res.memories || [];
    const wrap = $("memories-list");
    if (items.length === 0) {
      wrap.innerHTML = `<div class="hint">暂无长期记忆。可在上方添加，或在对话中直接说“记住我偏好...”。</div>`;
      return;
    }
    wrap.innerHTML = items
      .map(
        (m) => `
        <div class="memory-item">
          <div>
            <span class="badge">${escapeHtml(m.category)}</span> <strong>${escapeHtml(m.mem_key)}</strong>
            <div style="margin-top:3px;color:#cbd5e1;">${escapeHtml(m.mem_value)}</div>
            <div class="mono" style="font-size:10px;">来源: ${escapeHtml(m.source)}</div>
          </div>
          <button type="button" class="btn btn-secondary btn-del-mem" data-mid="${m.id}">✕</button>
        </div>`
      )
      .join("");
    wrap.querySelectorAll(".btn-del-mem").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await apiFetch(`/api/memories/${btn.dataset.mid}/delete`, { method: "POST" });
        await loadMemories();
        loadHealth();
      });
    });
  } catch (err) {
    console.error("Failed loading memories:", err);
  }
}

async function sendChatPrompt(text) {
  if (!text.trim()) return;
  if (!state.activeSessionId) {
    await loadChatSessions();
  }
  const sid = state.activeSessionId;
  const box = $("chat-messages");
  const pending = document.createElement("div");
  pending.className = "chat-bubble user";
  pending.textContent = text;
  box.appendChild(pending);

  const thinking = document.createElement("div");
  thinking.className = "chat-bubble assistant";
  thinking.textContent = "思考并调用查库工具中...";
  box.appendChild(thinking);
  box.scrollTop = box.scrollHeight;

  $("btn-send-chat").disabled = true;
  try {
    await apiFetch(`/api/chat/sessions/${encodeURIComponent(sid)}/messages`, {
      method: "POST",
      body: JSON.stringify({
        message: text,
        use_deepseek: $("chat-use-deepseek").checked,
      }),
    });
    await loadChatSessions();
    await loadMemories();
    loadHealth();
  } catch (err) {
    thinking.textContent = `发送失败：${err.message}`;
  } finally {
    $("btn-send-chat").disabled = false;
  }
}

/* ---------- 历史与观测日志 Tab ---------- */
async function loadHistoryPanel() {
  try {
    const [tasksRes, reportsRes, tracesRes] = await Promise.all([
      apiFetch("/api/tasks?limit=25"),
      apiFetch("/api/reports?limit=25"),
      apiFetch("/api/traces?limit=25"),
    ]);

    const tBody = $("tasks-history-tbody");
    tBody.innerHTML = (tasksRes.tasks || [])
      .map(
        (t) => `
        <tr>
          <td class="mono">${escapeHtml(t.task_id)}</td>
          <td>${escapeHtml(t.task_type)}</td>
          <td>${escapeHtml(t.title)}</td>
          <td><span class="badge ${statusBadgeClass(t.status)}">${escapeHtml(t.status)}</span></td>
          <td class="mono">${escapeHtml(t.current_node)}</td>
          <td>${t.progress_current}/${t.progress_total}</td>
          <td class="mono">${fmtDateTime(t.created_at)}</td>
          <td><button class="btn btn-secondary btn-replay" data-id="${escapeHtml(t.task_id)}">查看回放</button></td>
        </tr>`
      )
      .join("") || `<tr><td colspan="8" class="hint">暂无异步任务记录</td></tr>`;

    tBody.querySelectorAll(".btn-replay").forEach((b) =>
      b.addEventListener("click", () => replayTaskById(b.dataset.id))
    );

    const rBody = $("reports-history-tbody");
    rBody.innerHTML = (reportsRes.reports || [])
      .map(
        (r) => `
        <tr>
          <td>#${r.id}</td>
          <td class="mono">${escapeHtml(r.address.slice(0, 12))}...</td>
          <td>${tagBadgeHtml(r.tag === "COPYABLE" || r.tag === "WATCH", r.tag)}</td>
          <td><strong>${Number(r.copyability_score).toFixed(1)}</strong></td>
          <td>${verdictBadgeHtml(r.llm_verdict)}</td>
          <td><button class="btn btn-secondary btn-open-rep" data-id="${r.id}">详情</button></td>
        </tr>`
      )
      .join("") || `<tr><td colspan="6" class="hint">暂无体检存档</td></tr>`;

    rBody.querySelectorAll(".btn-open-rep").forEach((b) =>
      b.addEventListener("click", async () => {
        const rec = await apiFetch(`/api/reports/${b.dataset.id}`);
        openTraderModal(rec.report);
      })
    );

    const trBody = $("traces-history-tbody");
    trBody.innerHTML = (tracesRes.traces || [])
      .map(
        (tr) => `
        <tr>
          <td>#${tr.id}</td>
          <td class="mono">${escapeHtml(tr.trace_type)}</td>
          <td class="mono">${escapeHtml(tr.model)} (${escapeHtml(tr.prompt_version)})</td>
          <td class="mono">${tr.prompt_tokens} / ${tr.completion_tokens}</td>
          <td class="mono">${tr.latency_ms}ms</td>
          <td>${tr.error ? `<span class="badge badge-reject">ERR</span>` : `<span class="badge badge-pass">OK</span>`}</td>
        </tr>`
      )
      .join("") || `<tr><td colspan="6" class="hint">暂无 LLM Trace 记录</td></tr>`;
  } catch (err) {
    console.error("Failed loading history:", err);
  }
}

/* ---------- 事件绑定 ---------- */
document.addEventListener("DOMContentLoaded", () => {
  loadHealth();

  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  $("batch-source").addEventListener("change", (e) => {
    $("custom-addresses-wrap").classList.toggle("hidden", e.target.value !== "custom_addresses");
  });

  $("batch-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const source = $("batch-source").value;
    const payload = {
      user_goal: $("user-goal").value.trim(),
      source,
      candidate_limit: Number($("batch-limit").value || 6),
      sim_delay_seconds: Number($("batch-delay").value || 60),
      capital_usd: Number($("batch-capital").value || 5000),
      use_deepseek: $("batch-use-deepseek").checked,
      require_human_review: $("batch-require-hitl").checked,
      addresses:
        source === "custom_addresses"
          ? $("custom-addresses").value.split(/\s+/).filter(Boolean)
          : [],
    };

    try {
      $("btn-start-batch").disabled = true;
      $("sse-log").innerHTML = "";
      $("comparison-panel").classList.add("hidden");
      $("hitl-banner").classList.add("hidden");
      state.activeBatchCards = [];
      renderCandidatesTable([]);

      const task = await apiFetch("/api/tasks/batch-scan", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      applyBatchTaskSnapshot(task);
      subscribeBatchTask(task.task_id, 0);
    } catch (err) {
      alert(`创建任务失败：${err.message}`);
    } finally {
      $("btn-start-batch").disabled = false;
    }
  });

  $("btn-confirm-hitl").addEventListener("click", async () => {
    if (!state.activeBatchTaskId) return;
    const selected = Array.from(document.querySelectorAll(".cand-check:checked")).map((el) => el.value);
    if (selected.length === 0) {
      alert("请至少勾选 1 位候选交易员再生成组合对比研报。");
      return;
    }
    try {
      $("btn-confirm-hitl").disabled = true;
      $("hitl-banner").classList.add("hidden");
      const currentTask = await apiFetch(`/api/tasks/${encodeURIComponent(state.activeBatchTaskId)}`);
      const lastId = currentTask.events && currentTask.events.length ? currentTask.events[currentTask.events.length - 1].id : 0;

      const resumed = await apiFetch(`/api/tasks/${encodeURIComponent(state.activeBatchTaskId)}/review`, {
        method: "POST",
        body: JSON.stringify({ selected_addresses: selected }),
      });
      applyBatchTaskSnapshot(resumed);
      subscribeBatchTask(resumed.task_id, lastId);
    } catch (err) {
      alert(`恢复工作流失败：${err.message}`);
      $("hitl-banner").classList.remove("hidden");
    } finally {
      $("btn-confirm-hitl").disabled = false;
    }
  });

  $("btn-cancel-batch").addEventListener("click", async () => {
    if (!state.activeBatchTaskId) return;
    try {
      const updated = await apiFetch(`/api/tasks/${encodeURIComponent(state.activeBatchTaskId)}/cancel`, {
        method: "POST",
      });
      applyBatchTaskSnapshot(updated);
    } catch (err) {
      alert(`取消失败：${err.message}`);
    }
  });

  $("single-address").addEventListener("input", () => {
    $("single-demo-key").value = "";
    document.querySelectorAll("#single-demo-chips .chip").forEach((el) => el.classList.remove("active"));
  });

  $("single-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const demoKey = $("single-demo-key").value.trim();
    const address = $("single-address").value.trim();
    if (!demoKey && !address) {
      alert("请输入 0x 钱包地址，或点击上方内置样例。");
      return;
    }

    try {
      $("btn-start-single").disabled = true;
      $("single-status-text").textContent = "已提交异步体检任务，处理中...";
      const task = await apiFetch("/api/tasks/single-inspect", {
        method: "POST",
        body: JSON.stringify({
          address,
          demo_key: demoKey,
          sim_delay_seconds: Number($("single-delay").value || 60),
          capital_usd: Number($("single-capital").value || 5000),
          use_deepseek: $("single-use-deepseek").checked,
        }),
      });

      if (state.activeSingleES) state.activeSingleES.close();
      const es = new EventSource(`/api/tasks/${encodeURIComponent(task.task_id)}/stream`);
      state.activeSingleES = es;

      es.addEventListener("progress", (ev) => {
        const d = JSON.parse(ev.data);
        $("single-status-text").textContent = d.message;
      });
      es.addEventListener("task_snapshot", (ev) => {
        const snap = JSON.parse(ev.data);
        es.close();
        state.activeSingleES = null;
        $("btn-start-single").disabled = false;
        if (snap.status === "completed" && snap.result && snap.result.report) {
          $("single-status-text").textContent = `体检完成（任务 ${snap.task_id}）`;
          showSingleResult(snap.result.report);
          loadHealth();
        } else {
          $("single-status-text").textContent = `体检失败：${snap.error || snap.status}`;
        }
      });
      es.onerror = () => {
        es.close();
        state.activeSingleES = null;
        $("btn-start-single").disabled = false;
      };
    } catch (err) {
      $("single-status-text").textContent = `提交失败：${err.message}`;
      $("btn-start-single").disabled = false;
    }
  });

  $("btn-refresh-history").addEventListener("click", loadHistoryPanel);
  $("modal-close-btn").addEventListener("click", closeTraderModal);
  $("modal-close-backdrop").addEventListener("click", closeTraderModal);

  /* --- 智能模拟跟单事件 --- */
  $("btn-single-enroll").addEventListener("click", () => {
    if (state.activeSingleReport) openEnrollModalFromReport(state.activeSingleReport);
  });
  $("copy-modal-close").addEventListener("click", closeCopyModal);
  $("copy-modal-backdrop").addEventListener("click", closeCopyModal);

  $("copy-modal-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const mode = $("cm-mode").value;
    const payload = {
      address: $("cm-address").value,
      display_name: $("cm-name").value.trim(),
      demo_key: $("cm-demo-key").value,
      allocation_usd: Number($("cm-allocation").value),
      max_position_pct: Number($("cm-max-pos").value),
      max_delay_seconds: Number($("cm-delay").value),
      max_slippage_cents: Number($("cm-slippage").value),
      stop_loss_pct: Number($("cm-sl").value),
      max_drawdown_stop_pct: Number($("cm-dd").value),
      review_interval_hours: Number($("cm-interval").value),
      avoid_categories: $("cm-avoid").value.split(",").map((s) => s.trim()).filter(Boolean),
      auto_apply_ai: $("cm-auto-apply").checked,
      baseline_metrics: state.enrollBaselineMetrics || {},
    };
    try {
      $("cm-submit-btn").disabled = true;
      if (mode === "edit") {
        const subId = $("cm-sub-id").value;
        await apiFetch(`/api/copy/subscriptions/${encodeURIComponent(subId)}/params`, {
          method: "POST",
          body: JSON.stringify(payload),
        });
        closeCopyModal();
        await loadCopyPortfolio();
      } else {
        const created = await apiFetch("/api/copy/subscriptions", {
          method: "POST",
          body: JSON.stringify(payload),
        });
        closeCopyModal();
        state.selectedCopySubId = created.sub_id;
        switchTab("copy");
        loadHealth();
      }
    } catch (err) {
      alert(`保存失败：${err.message}`);
    } finally {
      $("cm-submit-btn").disabled = false;
    }
  });

  $("btn-refresh-copy").addEventListener("click", () => {
    loadCopyPortfolio();
    loadHealth();
  });

  $("btn-detail-sync").addEventListener("click", async () => {
    if (!state.selectedCopySubId) return;
    try {
      $("btn-detail-sync").disabled = true;
      const scenario = $("copy-demo-scenario").value;
      await apiFetch(`/api/copy/subscriptions/${encodeURIComponent(state.selectedCopySubId)}/sync`, {
        method: "POST",
        body: JSON.stringify({ scenario }),
      });
      await loadCopyPortfolio();
    } catch (err) {
      alert(`同步失败：${err.message}`);
    } finally {
      $("btn-detail-sync").disabled = false;
    }
  });

  $("btn-detail-review").addEventListener("click", () => {
    if (state.selectedCopySubId) triggerAiReview(state.selectedCopySubId, $("btn-detail-review"));
  });

  $("btn-detail-edit").addEventListener("click", () => {
    const sub = state.copySubscriptions.find((x) => x.sub_id === state.selectedCopySubId);
    if (sub) {
      openCopyModal({ mode: "edit", ...sub });
    }
  });

  $("btn-detail-start").addEventListener("click", () => {
    if (state.selectedCopySubId) setCopyStatus(state.selectedCopySubId, "active");
  });
  $("btn-detail-pause").addEventListener("click", () => {
    if (state.selectedCopySubId) setCopyStatus(state.selectedCopySubId, "paused");
  });
  $("btn-detail-stop").addEventListener("click", () => {
    if (state.selectedCopySubId) setCopyStatus(state.selectedCopySubId, "stopped");
  });

  /* --- V2 AI 对话与长期记忆事件 --- */
  $("btn-new-session").addEventListener("click", async () => {
    const created = await apiFetch("/api/chat/sessions", {
      method: "POST",
      body: JSON.stringify({ title: "新调研对话" }),
    });
    state.activeSessionId = created.session_id;
    await loadChatSessions();
    loadHealth();
  });

  $("memory-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await apiFetch("/api/memories", {
        method: "POST",
        body: JSON.stringify({
          category: $("mem-category").value,
          key: $("mem-key").value.trim(),
          value: $("mem-value").value.trim(),
        }),
      });
      $("mem-key").value = "";
      $("mem-value").value = "";
      await loadMemories();
      loadHealth();
    } catch (err) {
      alert(`写入记忆失败：${err.message}`);
    }
  });

  $("chat-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = $("chat-input").value.trim();
    if (!text) return;
    $("chat-input").value = "";
    await sendChatPrompt(text);
  });

  $("chat-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      $("chat-form").requestSubmit();
    }
  });

  document.querySelectorAll(".chat-prompt-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      sendChatPrompt(chip.textContent.trim());
    });
  });
});
