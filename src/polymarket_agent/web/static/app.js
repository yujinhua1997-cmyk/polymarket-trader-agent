/* Polymarket 跟单交易员调研助手 V1 前端交互逻辑（REST + SSE + HITL） */

const state = {
  workflowNodes: [],
  demoCases: [],
  seedTraders: [],
  activeBatchTaskId: null,
  activeBatchES: null,
  activeBatchCards: [],
  activeSingleES: null,
  activeSingleReport: null,
  copySubscriptions: [],
  selectedCopySubId: null,
  copySort: { field: null, dir: "desc" },
  liveSubscriptions: [],
  selectedLiveSubId: null,
  promotingPaperSub: null,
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
  const timeoutMs = options.timeoutMs ?? 60000;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      signal: controller.signal,
      ...options,
    });
    const data = await resp.json();
    if (!resp.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data;
  } catch (err) {
    if (err && err.name === "AbortError") {
      throw new Error("请求超时，请稍后重试");
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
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
    $("stats-pill").textContent = `任务 ${s.tasks_count || 0} · 模拟跟单 ${s.copy_active_count || 0} · 实盘跟单 ${s.live_active_count || 0} · 会话 ${s.sessions_count || 0} · 记忆 ${s.memories_count || 0}`;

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
    loadSeedTraders();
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

async function loadSeedTraders() {
  try {
    const res = await apiFetch("/api/traders/seeds");
    state.seedTraders = res.seeds || [];
    const sel = $("batch-seed-select");
    if (!sel) return;
    const prev = sel.value;
    sel.innerHTML =
      `<option value="">-- 不启用相似画像搜索（常规海选） --</option>` +
      state.seedTraders
        .map((s) => {
          const scoreTxt = s.copyability_score > 0 ? ` · ${Number(s.copyability_score).toFixed(1)}分` : "";
          const catTxt = s.categories && s.categories.length ? ` [${s.categories.join("/")}]` : "";
          return `<option value="${escapeHtml(s.address)}">${escapeHtml(s.display_name)}${scoreTxt}${escapeHtml(catTxt)}</option>`;
        })
        .join("");
    if (prev && state.seedTraders.some((x) => x.address === prev)) {
      sel.value = prev;
    }
  } catch (err) {
    console.error("Failed loading seed traders:", err);
  }
}

function jumpToSimilarSearch(address, displayName) {
  switchTab("batch");
  $("batch-seed-address").value = address;
  const sel = $("batch-seed-select");
  if (sel && Array.from(sel.options).some((o) => o.value.toLowerCase() === address.toLowerCase())) {
    sel.value = address.toLowerCase();
  } else if (sel) {
    sel.value = "";
  }
  const label = displayName || `${address.slice(0, 10)}...`;
  $("user-goal").value = `帮我找和 ${label} (${address}) 画像风格类似、近7天有交易量、近一个月收益为正的高分可跟单交易员 15 名`;
  $("batch-source").value = "auto";
  $("custom-addresses-wrap").classList.add("hidden");
  $("user-goal").scrollIntoView({ behavior: "smooth", block: "center" });
}

function renderSeedProfileCard(seed) {
  const el = $("seed-profile-card");
  if (!el) return;
  if (!seed) {
    el.classList.add("hidden");
    el.innerHTML = "";
    return;
  }
  el.classList.remove("hidden");
  const cats = (seed.dominant_categories || []).join(" / ") || "全板块";
  const boards = (seed.leaderboard_categories || []).join("+") || "OVERALL";
  el.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
      <div><strong>🎯 相似画像检索基准（种子交易员）：${escapeHtml(seed.display_name || seed.address)}</strong> <span class="mono">${escapeHtml(seed.address)}</span></div>
      <span class="badge badge-sim">自动召回榜单：${escapeHtml(boards)}</span>
    </div>
    <div class="mono" style="margin-top:6px;">
      优势赛道：<strong>${escapeHtml(cats)}</strong> · 可跟单分 ${Number(seed.copyability_score || 0).toFixed(1)} · 中位持仓 ${Number(seed.median_holding_hours || 0).toFixed(1)}h · 日均 ${Number(seed.trades_per_day || 0).toFixed(1)} 笔 · 入场均价 ${Number(seed.avg_entry_price || 0).toFixed(2)} · 胜率 ${fmtPct(seed.win_rate || 0)}
    </div>
    ${seed.style_summary ? `<div style="margin-top:4px;font-size:12px;color:#e2e8f0;">风格画像：${escapeHtml(seed.style_summary)}</div>` : ""}
  `;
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
  if (tabName === "live") {
    loadLivePortfolio();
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
    const cm = card.category_match || {};
    const cmBadge =
      cm.matched_categories && cm.matched_categories.length
        ? `<div style="margin-top:3px;"><span class="badge badge-pass" style="font-size:10px;padding:1px 6px;">命中板块: ${escapeHtml(cm.matched_categories.join(", "))}</span></div>`
        : cm.source_board && !["DEMO", "CUSTOM", "OVERALL"].includes(cm.source_board)
        ? `<div style="margin-top:3px;"><span class="badge badge-running" style="font-size:10px;padding:1px 6px;">榜单: ${escapeHtml(cm.source_board)}</span></div>`
        : cm.matched === false
        ? `<div style="margin-top:3px;"><span class="badge" style="font-size:10px;padding:1px 6px;opacity:.7;">非目标板块</span></div>`
        : "";
    const sim = card.similarity || null;
    const simBadge = sim
      ? `<div style="margin-top:3px;"><span class="badge badge-sim" style="font-size:10px;padding:1px 6px;">画像相似度 ${Number(sim.similarity_score).toFixed(1)}%</span></div>${
          sim.match_reasons && sim.match_reasons.length
            ? `<div class="mono" style="font-size:11px;color:#c4b5fd;margin-top:2px;">${escapeHtml(sim.match_reasons.slice(0, 2).join(" · "))}</div>`
            : ""
        }`
      : "";
    const tr = document.createElement("tr");
    tr.innerHTML = `
      <td>
        <input type="checkbox" class="cand-check" value="${escapeHtml(card.address)}"
          ${checked ? "checked" : ""} ${allowCheck ? "" : "disabled"} />
      </td>
      <td>
        <div><strong>${escapeHtml(card.display_name || card.address.slice(0, 10))}</strong></div>
        <div class="mono">${escapeHtml(card.address.slice(0, 14))}...${escapeHtml(card.address.slice(-4))}</div>
        ${simBadge}
        ${cmBadge}
      </td>
      <td><strong>${Number(m.copyability_score).toFixed(1)}</strong> / 100${sim ? `<br><span class="mono" style="color:#c4b5fd;">相似 ${Number(sim.similarity_score).toFixed(1)}%</span>` : ""}</td>
      <td>${tagBadgeHtml(fv.passed, fv.tag)}</td>
      <td class="${m.total_pnl_usd >= 0 ? "pos" : "neg"}">${fmtUsd(m.total_pnl_usd)}<br><span class="mono">ROI ${fmtPct(m.overall_roi)}</span></td>
      <td class="${m.delayed_total_pnl_usd >= 0 ? "pos" : "neg"}">${fmtUsd(m.delayed_total_pnl_usd)}<br><span class="mono">留存 ${fmtPct(m.delay_retention_ratio)}</span></td>
      <td>${fmtPct(m.win_rate)}<br><span class="mono">PF ${Number(m.profit_factor).toFixed(2)}</span></td>
      <td>${Number(m.median_holding_hours).toFixed(1)}h<br><span class="mono">流动性 ${fmtUsd(m.median_market_liquidity_usd)}</span><br><span class="mono">近${m.recent_volume_days || 7}d量 ${fmtUsd(m.recent_volume_usd || 0)} (${m.recent_trades_count || 0}笔)</span><br><span class="mono ${(m.recent_pnl_usd || 0) >= 0 ? "pos" : "neg"}">近${m.recent_pnl_days || 30}d收益 ${fmtUsd(m.recent_pnl_usd || 0)}</span></td>
      <td>${verdictBadgeHtml(card.llm_profile?.verdict)}</td>
      <td>
        <div class="row-actions">
          <button type="button" class="btn btn-secondary btn-detail" data-idx="${idx}">详情</button>
          <button type="button" class="btn btn-secondary btn-similar-card" data-idx="${idx}" title="按此交易员画像搜索类似交易员">🔍 找类似</button>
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

  tbody.querySelectorAll(".btn-similar-card").forEach((btn) => {
    btn.addEventListener("click", () => {
      const card = state.activeBatchCards[Number(btn.dataset.idx)];
      if (card) jumpToSimilarSearch(card.address, card.display_name);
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

  const sim = report.similarity || null;
  const simSectionHtml = sim
    ? (() => {
        const d = sim.dimension_scores || {};
        return `
          <div class="section-block" style="border-color:rgba(167,139,250,.45);margin-bottom:12px;">
            <h4 style="color:#ddd6fe;">🎯 与种子交易员 6 维画像相似度：${Number(sim.similarity_score).toFixed(1)}%</h4>
            <div class="sim-dims-grid">
              <div class="sim-dim-item">赛道分布：<strong>${Number(d.category || 0).toFixed(1)}%</strong></div>
              <div class="sim-dim-item">持仓周期：<strong>${Number(d.holding_style || 0).toFixed(1)}%</strong></div>
              <div class="sim-dim-item">交易频率：<strong>${Number(d.trade_frequency || 0).toFixed(1)}%</strong></div>
              <div class="sim-dim-item">入场赔率：<strong>${Number(d.entry_price_style || 0).toFixed(1)}%</strong></div>
              <div class="sim-dim-item">胜率/盈亏比：<strong>${Number(d.win_pf_structure || 0).toFixed(1)}%</strong></div>
              <div class="sim-dim-item">流动性/集中度：<strong>${Number(d.liquidity_concentration || 0).toFixed(1)}%</strong></div>
            </div>
            <div style="font-size:12px;color:#c4b5fd;">相似点：${escapeHtml((sim.match_reasons || []).join("；") || "-")}</div>
            ${sim.diff_notes && sim.diff_notes.length ? `<div style="font-size:12px;color:#fca5a5;margin-top:3px;">差异提示：${escapeHtml(sim.diff_notes.join("；"))}</div>` : ""}
          </div>`;
      })()
    : "";

  return `
    <div style="margin-bottom:12px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;">
      <span class="mono">${escapeHtml(report.address)}</span>
      ${tagBadgeHtml(fv.passed, fv.tag)}
      <span class="badge">可跟单分 ${Number(m.copyability_score).toFixed(1)} / 100</span>
      ${sim ? `<span class="badge badge-sim">画像相似度 ${Number(sim.similarity_score).toFixed(1)}%</span>` : ""}
    </div>
    ${simSectionHtml}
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
      <div class="kpi"><div class="kpi-label">近 ${m.recent_volume_days || 7} 天成交量 / 笔数</div><div class="kpi-val">${fmtUsd(m.recent_volume_usd || 0)} (${m.recent_trades_count || 0} 笔)</div></div>
      <div class="kpi"><div class="kpi-label">近 ${m.recent_pnl_days || 30} 天净收益</div><div class="kpi-val ${(m.recent_pnl_usd || 0) >= 0 ? "pos" : "neg"}">${fmtUsd(m.recent_pnl_usd || 0)}</div></div>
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
function formatParsedConstraintsLine(pc) {
  if (!pc) return "";
  const src = pc.effective_source || pc.source || "-";
  const lim = pc.effective_limit || pc.candidate_limit || "-";
  const boards = (pc.effective_leaderboard_categories || pc.leaderboard_categories || []).join("+") || pc.leaderboard_category || "-";
  const period = pc.effective_time_period || pc.leaderboard_time_period || "MONTH";
  const cats = (pc.preferred_categories || []).join("/") || "全板块";
  const extras = [];
  if (Number(pc.recent_active_days || 0) > 0) {
    const minV = Number(pc.min_recent_volume_usd || 0);
    extras.push(`近${pc.recent_active_days}天${minV > 1 ? `交易量>=${fmtUsd(minV)}` : "必须有交易量"}`);
  }
  if (pc.require_positive_recent_pnl && Number(pc.recent_pnl_days || 0) > 0) {
    extras.push(`近${pc.recent_pnl_days}天收益>0`);
  }
  if (pc.prefer_high_score) {
    extras.push("高分优先扩容");
  }
  const extraStr = extras.length ? ` · 附加硬约束 [${extras.join(" & ")}]` : "";
  return `生效意图：数据源 [${src}] · 上限 ${lim} 人 · 资金 ${fmtUsd(pc.capital_usd)} · 延迟 ${pc.sim_delay_seconds}s · 榜单 [${boards}/${period}] · 板块 [${cats}]${extraStr}${pc.summary ? ` — ${pc.summary}` : ""}`;
}

function applyBatchTaskSnapshot(task) {
  state.activeBatchTaskId = task.task_id;
  $("workflow-panel").classList.remove("hidden");
  $("active-task-meta").textContent = `当前任务: ${task.task_id}`;

  const badge = $("task-status-badge");
  badge.textContent = task.status;
  badge.className = `badge ${statusBadgeClass(task.status)}`;

  const cp = task.checkpoint || {};
  $("parsed-summary").textContent = cp.parsed_constraints
    ? formatParsedConstraintsLine(cp.parsed_constraints)
    : "";
  renderSeedProfileCard((task.result && task.result.seed_trader_profile) || cp.seed_trader_profile || null);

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
    if (evt.event_type === "node_info" && evt.node === "parse_intent" && evt.payload && evt.payload.parsed_constraints) {
      $("parsed-summary").textContent = formatParsedConstraintsLine(evt.payload.parsed_constraints);
    }
    if (evt.event_type === "seed_profile_ready" && evt.payload && evt.payload.seed_trader_profile) {
      renderSeedProfileCard(evt.payload.seed_trader_profile);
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

  ["created", "node_enter", "node_info", "node_warn", "seed_profile_ready", "progress", "candidate_done", "candidate_error", "waiting_review", "review_submitted", "completed", "failed", "cancelled", "cancel_requested"].forEach(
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
  $("btn-single-find-similar").classList.remove("hidden");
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

function orderStatusBadge(status, pnlUsd = 0) {
  if (status === "OPEN") return `<span class="badge badge-running">未平仓 OPEN</span>`;
  if (status === "CLOSED_SOLD") {
    return `<span class="badge ${Number(pnlUsd) >= 0 ? "badge-pass" : "badge-reject"}">已平仓·跟卖</span>`;
  }
  if (status === "CLOSED_SETTLED") {
    return `<span class="badge ${Number(pnlUsd) >= 0 ? "badge-pass" : "badge-reject"}">已平仓·结算</span>`;
  }
  if (status === "FILLED") return `<span class="badge badge-pass">已成交</span>`;
  if (status === "STOPPED_OUT") return `<span class="badge badge-warn">已平仓·止损</span>`;
  if (status === "SKIPPED_AVOID_CATEGORY") return `<span class="badge badge-reject">黑名单拦截</span>`;
  if (status === "SKIPPED_SLIPPAGE") return `<span class="badge badge-reject">滑点超限拦截</span>`;
  if (status === "SKIPPED_CAP") return `<span class="badge badge-reject">现金不足拦截</span>`;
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
  $("cm-submit-btn").disabled = false;
  $("cm-submit-btn").textContent = isEdit ? "保存参数修改" : "确认加入并开始模拟跟单";
  $("copy-modal").classList.remove("hidden");
}

function closeCopyModal() {
  $("copy-modal").classList.add("hidden");
}

function getSortedCopySubscriptions() {
  const list = [...(state.copySubscriptions || [])];
  const { field, dir } = state.copySort || {};
  if (!field) return list;

  const statusOrder = { active: 1, paused: 2, stopped: 3 };
  const valOf = (sub) => {
    if (field === "status") return statusOrder[sub.status] ?? 9;
    if (field === "allocation") return Number(sub.allocation_usd || 0);
    if (field === "equity") return Number(sub.equity_usd || 0);
    if (field === "pnl") return Number(sub.equity_usd || 0) - Number(sub.allocation_usd || 0);
    if (field === "drawdown") return Number(sub.max_drawdown_pct || 0);
    return 0;
  };

  const sign = dir === "asc" ? 1 : -1;
  list.sort((a, b) => {
    const diff = valOf(a) - valOf(b);
    if (diff !== 0) return diff * sign;
    return Number(b.created_at || 0) - Number(a.created_at || 0);
  });
  return list;
}

function updateCopySortIndicators() {
  const { field, dir } = state.copySort || {};
  document.querySelectorAll(".sort-btn[data-copy-sort]").forEach((btn) => {
    const isActive = btn.dataset.copySort === field;
    btn.classList.toggle("active", isActive);
    const arrow = btn.querySelector(".sort-arrow");
    if (arrow) {
      arrow.textContent = isActive ? (dir === "asc" ? "↑" : "↓") : "⇅";
    }
  });
}

function renderCopySubscriptionsTable() {
  const tbody = $("copy-subs-tbody");
  if (!state.copySubscriptions || state.copySubscriptions.length === 0) {
    tbody.innerHTML = `<tr><td colspan="8" class="hint">暂无模拟跟单交易员。请先在「批量海选工作流」或「单地址深度体检」中点击「+ 模拟跟单」添加交易员。</td></tr>`;
    $("copy-detail-panel").classList.add("hidden");
    return;
  }

  updateCopySortIndicators();
  const sorted = getSortedCopySubscriptions();

  tbody.innerHTML = sorted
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
      const srcBadge =
        sub.source === "demo"
          ? `<span class="badge badge-warn">虚拟样例 demo</span>`
          : `<span class="badge badge-pass">真实链上 live</span>`;
      const promoteLabel = sub.source === "demo" ? "🚀 同步实盘(仅预演)" : "🚀 同步到实盘";
      return `
        <tr data-sub-id="${escapeHtml(sub.sub_id)}" class="${isSelected ? "row-selected" : ""}">
          <td>
            <div><strong>${escapeHtml(sub.display_name)}</strong> ${srcBadge}</div>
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
              <button type="button" class="btn btn-live btn-sm btn-copy-promote" data-id="${escapeHtml(sub.sub_id)}">${promoteLabel}</button>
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
  tbody.querySelectorAll(".btn-copy-promote").forEach((b) =>
    b.addEventListener("click", () => {
      const sub = state.copySubscriptions.find((x) => x.sub_id === b.dataset.id);
      if (sub) openPromoteLiveModal(sub);
    })
  );
  tbody.querySelectorAll(".btn-copy-status").forEach((b) =>
    b.addEventListener("click", () => setCopyStatus(b.dataset.id, b.dataset.status))
  );
  tbody.querySelectorAll(".btn-copy-review").forEach((b) =>
    b.addEventListener("click", () => triggerAiReview(b.dataset.id, b))
  );
}

async function loadCopyPortfolio() {
  try {
    const data = await apiFetch("/api/copy/overview");
    state.copySubscriptions = data.subscriptions || [];
    const s = data.summary || {};
    const sched = data.scheduler || {};

    $("copy-scheduler-detail").textContent =
      `后台守护：${sched.running ? "运行中" : "已停止"} · 每 60s 自动同步真实链上新单（已镜像 ${sched.total_paper_auto_orders || 0} 笔） · ` +
      `每 4h 自动 AI 复盘（累计 ${sched.total_auto_reviews || 0} 次） · ` +
      `上次同步 ${sched.last_paper_sync_at ? fmtTime(sched.last_paper_sync_at) : "刚刚"}`;

    $("copy-kpi-grid").innerHTML = `
      <div class="kpi"><div class="kpi-label">活跃 / 暂停 / 已停跟单</div><div class="kpi-val">${s.active_count || 0} / ${s.paused_count || 0} / ${s.stopped_count || 0}</div></div>
      <div class="kpi"><div class="kpi-label">总模拟分配资金</div><div class="kpi-val">${fmtUsd(s.total_allocation_usd)}</div></div>
      <div class="kpi"><div class="kpi-label">当前模拟总净值</div><div class="kpi-val">${fmtUsd(s.total_equity_usd)}</div></div>
      <div class="kpi"><div class="kpi-label">累计模拟盈亏 / ROI</div><div class="kpi-val ${(s.total_pnl_usd || 0) >= 0 ? "pos" : "neg"}">${fmtUsd(s.total_pnl_usd)} (${fmtPct(s.total_roi)})</div></div>
    `;

    renderCopySubscriptionsTable();
    if (state.copySubscriptions.length === 0) {
      return;
    }

    if (state.selectedCopySubId && state.copySubscriptions.some((x) => x.sub_id === state.selectedCopySubId)) {
      await loadCopyDetail(state.selectedCopySubId, false);
    } else if (state.copySubscriptions.length > 0) {
      await loadCopyDetail(getSortedCopySubscriptions()[0].sub_id, false);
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
      `状态: ${detail.status.toUpperCase()} | 未平仓 ${m.open_orders || 0} 笔（占用 ${fmtUsd(m.open_cost_usd || 0)}） · 已平仓 ${m.closed_orders || 0} 笔（跟卖 ${m.closed_sold_orders || 0} / 结算 ${m.closed_settled_orders || 0}） | ` +
      `累计已实现盈利 ${fmtUsd(m.paper_pnl_usd)} (${fmtPct(m.paper_roi)}) · 平仓胜率 ${fmtPct(m.paper_win_rate)} · 平均滑点 ${Number(m.avg_slippage_cents || 0).toFixed(4)}` +
      (detail.stop_reason ? ` | 原因: ${detail.stop_reason}` : "");

    $("btn-detail-start").classList.toggle("hidden", detail.status === "active");
    $("btn-detail-pause").classList.toggle("hidden", detail.status !== "active");
    $("btn-detail-stop").classList.toggle("hidden", detail.status === "stopped");

  const ordersTbody = $("copy-orders-tbody");
  ordersTbody.innerHTML =
    (detail.orders || [])
      .map(
        (o) => {
          const isOpen = o.status === "OPEN" || o.position_status === "OPEN";
          const isClosed = o.status === "CLOSED_SOLD" || o.status === "CLOSED_SETTLED";
          const isSkipped = String(o.status || "").startsWith("SKIPPED");
          const priceCell = isClosed
            ? `买 ${Number(o.sim_fill_price).toFixed(3)} → 平 ${Number(o.exit_price).toFixed(3)}<br><span class="mono">原价 ${Number(o.trader_price).toFixed(3)}</span>`
            : `${Number(o.trader_price).toFixed(3)} → ${Number(o.sim_fill_price).toFixed(3)}`;
          const pnlCell = isOpen
            ? `<span class="mono">持仓中<br>本金 ${fmtUsd(o.notional_usd)}</span>`
            : isSkipped
            ? `<span class="mono">-</span>`
            : `<span class="${Number(o.pnl_usd) >= 0 ? "pos" : "neg"}">${fmtUsd(o.pnl_usd)}</span><br><span class="mono">本金 ${fmtUsd(o.notional_usd)}</span>`;
          return `
        <tr>
          <td>
            <div>${escapeHtml(o.market_title)}</div>
            <div class="mono">[${escapeHtml(o.category)}] ${escapeHtml(o.side)} ${escapeHtml(o.outcome)} · ${fmtDateTime(o.trade_ts)}${o.closed_at ? ` → 平仓 ${fmtDateTime(o.closed_at)}` : ""}</div>
          </td>
          <td class="mono">${priceCell}</td>
          <td class="mono">${Number(o.slippage_cents).toFixed(3)}</td>
          <td>${orderStatusBadge(o.status, o.pnl_usd)}${o.skip_reason ? `<div class="mono">${escapeHtml(o.skip_reason)}</div>` : ""}</td>
          <td>${pnlCell}</td>
        </tr>`;
        }
      )
      .join("") || `<tr><td colspan="5" class="hint">暂无模拟成交记录，后台每 60 秒自动同步或可点击上方「同步最新成交」。</td></tr>`;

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

/* ---------- 真实跟单（Live Copy-Trading）与模拟盘一键同比例同步 ---------- */
function liveModeBadge(mode) {
  if (mode === "live_clob") {
    return `<span class="badge badge-reject">LIVE_CLOB 实盘下单</span>`;
  }
  return `<span class="badge badge-warn">DRY_RUN 实盘预演</span>`;
}

function liveOrderStatusBadge(status) {
  if (status === "LIVE_FILLED") return `<span class="badge badge-pass">实盘已提交</span>`;
  if (status === "DRY_RUN_FILLED") return `<span class="badge badge-running">预演已成交</span>`;
  if (status === "STOPPED_OUT") return `<span class="badge badge-warn">触发单笔止损</span>`;
  if (status === "BLOCKED_BUDGET_CAP") return `<span class="badge badge-reject">总额度硬拦截</span>`;
  if (status === "BLOCKED_DAILY_CAP") return `<span class="badge badge-reject">日限额拦截</span>`;
  if (status === "BLOCKED_EXECUTOR_NOT_READY") return `<span class="badge badge-reject">CLOB未配置拦截</span>`;
  if (status === "SKIPPED_AVOID_CATEGORY") return `<span class="badge badge-reject">黑名单拦截</span>`;
  if (status === "SKIPPED_SLIPPAGE") return `<span class="badge badge-reject">滑点超限拦截</span>`;
  return `<span class="badge">${escapeHtml(status)}</span>`;
}

function openPromoteLiveModal(paperSub) {
  state.promotingPaperSub = paperSub;
  const isDemo = paperSub.source === "demo";
  $("promote-modal-title").textContent = `🚀 一键同步到真实跟单 · ${paperSub.display_name}`;
  $("pm-paper-sub-id").value = paperSub.sub_id;
  // 故意清空最大额度输入框并聚焦，强制用户明确输入真实资金硬上限
  $("pm-budget").value = "";
  $("pm-daily-ratio").value = 50;
  const modeSel = $("pm-exec-mode");
  modeSel.value = "dry_run";
  const liveOpt = modeSel.querySelector('option[value="live_clob"]');
  if (liveOpt) {
    liveOpt.disabled = isDemo;
    liveOpt.textContent = isDemo
      ? "live_clob（不可用：虚拟样例 demo 无链上真实成交）"
      : "live_clob（Polymarket CLOB 真实签名限价下单）";
  }
  $("pm-auto-apply").checked = paperSub.auto_apply_ai !== false;
  $("pm-submit-btn").disabled = false;
  $("pm-submit-btn").textContent = "确认同步并启动真实跟单";
  renderPromotePreview();
  $("promote-live-modal").classList.remove("hidden");
  setTimeout(() => $("pm-budget").focus(), 50);
}

function closePromoteLiveModal() {
  $("promote-live-modal").classList.add("hidden");
  state.promotingPaperSub = null;
}

function renderPromotePreview() {
  const box = $("promote-preview-box");
  const sub = state.promotingPaperSub;
  if (!sub) return;
  const budget = Number($("pm-budget").value);
  const dailyRatio = Math.max(0.1, Math.min(1.0, Number($("pm-daily-ratio").value || 50) / 100));
  const paperAlloc = Math.max(1, Number(sub.allocation_usd || 1000));
  const posPct = Number(sub.max_position_pct || 5);
  const ddPct = Number(sub.max_drawdown_stop_pct || 0.15);
  const paperOrder = paperAlloc * (posPct / 100);
  const paperLossStop = paperAlloc * ddPct;

  if (!Number.isFinite(budget) || budget < 10) {
    box.innerHTML = `
      <div><strong>源模拟策略：</strong>${escapeHtml(sub.display_name)} · 模拟分配资金 <strong>${fmtUsd(paperAlloc)}</strong> · 单市场仓位上限 <strong>${posPct}%</strong>（约 ${fmtUsd(paperOrder)}/笔）· 最大回撤熔断 <strong>${fmtPct(ddPct)}</strong></div>
      <div style="margin-top:6px;color:#fbbf24;">⚠ 请在上方输入「真实最大使用金额额度（至少 $10）」以生成同比例调整方案。</div>
    `;
    return;
  }

  const scaleRatio = budget / paperAlloc;
  const liveOrder = Math.min(budget, Math.max(1, paperOrder * scaleRatio));
  const liveDaily = Math.min(budget, Math.max(liveOrder, budget * dailyRatio));
  const liveLossStop = budget * ddPct;
  const avoidTxt = sub.avoid_categories && sub.avoid_categories.length ? sub.avoid_categories.join(", ") : "无";

  box.innerHTML = `
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:6px;">
      <strong>📐 同比例策略换算结果（缩放比例 ${(scaleRatio * 100).toFixed(1)}%）</strong>
      <span class="badge badge-pass">模拟 ${fmtUsd(paperAlloc)} → 实盘硬顶 ${fmtUsd(budget)}</span>
    </div>
    <div class="promote-grid">
      <div class="promote-stat">
        <div class="lbl">单笔最大下单金额（同比例 ${posPct}%）</div>
        <div class="val">${fmtUsd(paperOrder)} → <span class="pos">${fmtUsd(liveOrder)}</span></div>
      </div>
      <div class="promote-stat">
        <div class="lbl">单日最大投入限额（占额度 ${(dailyRatio * 100).toFixed(0)}%）</div>
        <div class="val">${fmtUsd(liveDaily)} / 24h</div>
      </div>
      <div class="promote-stat">
        <div class="lbl">最大回撤硬熔断线（保持同比例 ${fmtPct(ddPct)}）</div>
        <div class="val">${fmtUsd(paperLossStop)} → <span class="neg">-${fmtUsd(liveLossStop)}</span></div>
      </div>
      <div class="promote-stat">
        <div class="lbl">1:1 继承的风控规则与复盘周期</div>
        <div class="val" style="font-size:12px;">延迟≤${sub.max_delay_seconds}s · 滑点≤${sub.max_slippage_cents} · 止损${fmtPct(sub.stop_loss_pct)} · 每${sub.review_interval_hours}h复盘</div>
      </div>
    </div>
    <div class="mono" style="margin-top:6px;">继承避开板块：${escapeHtml(avoidTxt)} · AI 复盘严禁调高您的最大使用额度 ${fmtUsd(budget)}</div>
  `;
}

function openLiveEditModal(sub) {
  $("live-edit-title").textContent = `调整真实跟单额度与参数 · ${sub.display_name}`;
  $("le-sub-id").value = sub.live_sub_id;
  $("le-budget").value = sub.max_usage_budget_usd;
  $("le-daily-cap").value = sub.daily_spend_cap_usd;
  $("le-exec-mode").value = sub.execution_mode || "dry_run";
  $("le-max-pos").value = sub.max_position_pct;
  $("le-delay").value = sub.max_delay_seconds;
  $("le-slippage").value = sub.max_slippage_cents;
  $("le-sl").value = sub.stop_loss_pct;
  $("le-dd").value = sub.max_drawdown_stop_pct;
  $("le-interval").value = sub.review_interval_hours;
  $("le-avoid").value = (sub.avoid_categories || []).join(", ");
  $("le-auto-apply").checked = sub.auto_apply_ai !== false;
  $("le-submit-btn").disabled = false;
  $("le-submit-btn").textContent = "保存实盘额度与参数";
  $("live-edit-modal").classList.remove("hidden");
}

function closeLiveEditModal() {
  $("live-edit-modal").classList.add("hidden");
}

function renderLiveAccountSnapshot(snap) {
  const walletEl = $("live-account-wallet");
  const metaEl = $("live-account-meta");
  const gridEl = $("live-account-grid");
  if (!walletEl || !metaEl || !gridEl) return;

  const s = snap || {};
  walletEl.textContent = `${s.wallet_address_masked || "未配置"} · ${s.signature_type || "-"}`;
  const ttlMin = Math.max(1, Math.round(Number(s.cache_ttl_seconds || 300) / 60));
  if (s.updated_at && s.available) {
    const nextTxt = s.next_refresh_at ? ` · 下次自动刷新 ${fmtTime(s.next_refresh_at)}` : "";
    metaEl.textContent = `缓存更新于 ${fmtDateTime(s.updated_at)}（每 ${ttlMin} 分钟后台自动更新${nextTxt}）`;
  } else if (s.refreshing) {
    metaEl.textContent = `正在后台首次拉取账号余额与持仓...（每 ${ttlMin} 分钟缓存）`;
  } else if (s.error) {
    metaEl.textContent = `暂未获取到资产缓存：${s.error}`;
  } else {
    metaEl.textContent = `等待后台每 ${ttlMin} 分钟缓存更新...`;
  }

  const fmtOptUsd = (v) => (v === null || v === undefined ? "-" : fmtUsd(v));
  gridEl.innerHTML = `
    <div class="kpi">
      <div class="kpi-label">可用 USDC 余额 (Cash)</div>
      <div class="kpi-val pos">${fmtOptUsd(s.cash_usd)}</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">当前持仓价值 (Positions)</div>
      <div class="kpi-val" style="color:#60a5fa;">${fmtOptUsd(s.position_value_usd)}</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">账号总资产 (余额 + 持仓)</div>
      <div class="kpi-val">${fmtOptUsd(s.total_equity_usd)}</div>
    </div>
  `;
}

async function loadLivePortfolio() {
  try {
    const data = await apiFetch("/api/live/overview");
    state.liveSubscriptions = data.subscriptions || [];
    const s = data.summary || {};
    const exec = data.executor || {};
    const sched = data.scheduler || {};
    renderLiveAccountSnapshot(data.account_snapshot || {});

    $("live-scheduler-detail").textContent =
      `后台实盘守护：${sched.running ? "运行中" : "已停止"} · 每 ${sched.poll_interval_seconds || 30}s 自动同步新成交（已处理 ${sched.total_live_auto_orders || 0} 笔） · ` +
      `每 4h 自动 AI 复盘（累计 ${sched.total_live_auto_reviews || 0} 次） · ` +
      `上次同步 ${sched.last_live_sync_at ? fmtTime(sched.last_live_sync_at) : "刚刚"}`;

    const banner = $("live-executor-banner");
    if (exec.ready_for_live_clob) {
      banner.className = "live-banner live-ready";
      banner.innerHTML = `✅ <strong>Polymarket CLOB 实盘执行器已就绪</strong> · Host: <span class="mono">${escapeHtml(exec.clob_host)}</span> · Funder: <span class="mono">${escapeHtml(exec.funder_address_masked)}</span> · 支持 <code>dry_run</code> 预演与 <code>live_clob</code> 真实签名限价下单`;
    } else {
      banner.className = "live-banner";
      banner.innerHTML = `🛡 <strong>安全保护状态（当前仅允许 dry_run 实盘风控预演）</strong>：${escapeHtml((exec.missing_requirements || []).join("；"))}。预演模式同样执行真实额度硬顶、日限额与 4h AI 复盘。`;
    }

    $("live-kpi-grid").innerHTML = `
      <div class="kpi"><div class="kpi-label">活跃 / 暂停 / 已停实盘</div><div class="kpi-val">${s.active_count || 0} / ${s.paused_count || 0} / ${s.stopped_count || 0}</div></div>
      <div class="kpi"><div class="kpi-label">总最大使用额度上限</div><div class="kpi-val">${fmtUsd(s.total_budget_usd)}</div></div>
      <div class="kpi"><div class="kpi-label">已使用额度 / 剩余可用</div><div class="kpi-val">${fmtUsd(s.total_spent_usd)} / <span class="pos">${fmtUsd(s.total_remaining_usd)}</span></div></div>
      <div class="kpi"><div class="kpi-label">实盘累计盈亏 / ROI</div><div class="kpi-val ${(s.total_pnl_usd || 0) >= 0 ? "pos" : "neg"}">${fmtUsd(s.total_pnl_usd)} (${fmtPct(s.total_roi)})</div></div>
    `;

    const tbody = $("live-subs-tbody");
    if (state.liveSubscriptions.length === 0) {
      tbody.innerHTML = `<tr><td colspan="7" class="hint">暂无真实跟单交易员。请前往「智能模拟跟单」页面，点击某位表现优秀的交易员右侧「🚀 同步到实盘」，设置最大使用金额额度后即可同比例同步过来。</td></tr>`;
      $("live-detail-panel").classList.add("hidden");
      return;
    }

    tbody.innerHTML = state.liveSubscriptions
      .map((sub) => {
        const pnl = Number(sub.realized_pnl_usd || 0);
        const roi = Number(sub.max_usage_budget_usd) > 0 ? pnl / Number(sub.max_usage_budget_usd) : 0;
        const utilPct = Math.min(100, Math.round(Number(sub.budget_utilization_pct || 0) * 100));
        const avoidTxt = sub.avoid_categories && sub.avoid_categories.length ? sub.avoid_categories.join(",") : "无";
        const isSelected = state.selectedLiveSubId === sub.live_sub_id;
        const orderCnt = Number(sub.orders_count ?? 0);
        const scaleBadge = sub.source_paper_sub_id
          ? `<span class="badge badge-pass">来自模拟盘 · 同比例 ${(Number(sub.scale_ratio) * 100).toFixed(1)}%</span>`
          : `<span class="badge">直接入池</span>`;
        const statusBtns =
          sub.status === "active"
            ? `<button type="button" class="btn btn-secondary btn-live-status" data-id="${escapeHtml(sub.live_sub_id)}" data-status="paused">暂停</button>
               <button type="button" class="btn btn-danger btn-sm btn-live-status" data-id="${escapeHtml(sub.live_sub_id)}" data-status="stopped">停止</button>`
            : `<button type="button" class="btn btn-primary btn-sm btn-live-status" data-id="${escapeHtml(sub.live_sub_id)}" data-status="active">启动</button>
               ${
                 sub.status === "paused"
                   ? `<button type="button" class="btn btn-danger btn-sm btn-live-status" data-id="${escapeHtml(sub.live_sub_id)}" data-status="stopped">停止</button>`
                   : ""
               }`;
        return `
          <tr data-live-sub-id="${escapeHtml(sub.live_sub_id)}" class="${isSelected ? "row-selected" : ""}">
            <td>
              <div><strong>${escapeHtml(sub.display_name)}</strong> ${scaleBadge}</div>
              <div class="mono">${escapeHtml(sub.address.slice(0, 14))}...${escapeHtml(sub.address.slice(-4))}</div>
            </td>
            <td>
              <div>${liveModeBadge(sub.execution_mode)}</div>
              <div style="margin-top:4px;">${copyStatusBadge(sub.status)}</div>
            </td>
            <td>
              <div><strong>${fmtUsd(sub.spent_usd)} / ${fmtUsd(sub.max_usage_budget_usd)}</strong> (${utilPct}%)</div>
              <div class="budget-bar"><div class="budget-fill ${utilPct >= 80 ? "warn" : ""}" style="width:${utilPct}%"></div></div>
              <div class="mono">剩余 ${fmtUsd(sub.remaining_budget_usd)} · 今日 ${fmtUsd(sub.daily_spent_usd || 0)}/${fmtUsd(sub.daily_spend_cap_usd)}</div>
            </td>
            <td class="${pnl >= 0 ? "pos" : "neg"}">
              ${fmtUsd(pnl)} (${fmtPct(roi)})<br>
              <span class="mono">回撤 ${fmtPct(sub.max_drawdown_pct)} / 熔断 ${fmtPct(sub.max_drawdown_stop_pct)}</span>
            </td>
            <td class="mono">
              单笔≤${fmtUsd(sub.max_order_usd)} (${sub.max_position_pct}%)<br>
              延迟≤${sub.max_delay_seconds}s · 滑点≤${sub.max_slippage_cents}<br>
              止损${fmtPct(sub.stop_loss_pct)} · 避开:${escapeHtml(avoidTxt)}
            </td>
            <td class="mono">
              每 ${sub.review_interval_hours}h<br>
              ${sub.status === "active" ? fmtDateTime(sub.next_review_at) : "-"}<br>
              ${sub.auto_apply_ai ? `<span class="badge badge-pass">AI自动风控</span>` : `<span class="badge badge-warn">仅建议</span>`}
            </td>
            <td>
              <div class="row-actions">
                <button type="button" class="btn btn-secondary btn-live-view" data-id="${escapeHtml(sub.live_sub_id)}">明细 (${orderCnt}笔)</button>
                <button type="button" class="btn btn-secondary btn-live-edit" data-id="${escapeHtml(sub.live_sub_id)}">调额度</button>
                ${statusBtns}
                <button type="button" class="btn btn-warning btn-sm btn-live-review" data-id="${escapeHtml(sub.live_sub_id)}">立即AI复盘</button>
              </div>
            </td>
          </tr>`;
      })
      .join("");

    tbody.querySelectorAll(".btn-live-view").forEach((b) =>
      b.addEventListener("click", () => loadLiveDetail(b.dataset.id, true))
    );
    tbody.querySelectorAll(".btn-live-edit").forEach((b) =>
      b.addEventListener("click", () => {
        const sub = state.liveSubscriptions.find((x) => x.live_sub_id === b.dataset.id);
        if (sub) openLiveEditModal(sub);
      })
    );
    tbody.querySelectorAll(".btn-live-status").forEach((b) =>
      b.addEventListener("click", () => setLiveStatus(b.dataset.id, b.dataset.status))
    );
    tbody.querySelectorAll(".btn-live-review").forEach((b) =>
      b.addEventListener("click", () => triggerLiveAiReview(b.dataset.id, b))
    );

    if (state.selectedLiveSubId && state.liveSubscriptions.some((x) => x.live_sub_id === state.selectedLiveSubId)) {
      await loadLiveDetail(state.selectedLiveSubId, false);
    } else if (state.liveSubscriptions.length > 0) {
      await loadLiveDetail(state.liveSubscriptions[0].live_sub_id, false);
    }
  } catch (err) {
    console.error("Failed loading live portfolio:", err);
  }
}

async function setLiveStatus(liveSubId, nextStatus) {
  const reasonMap = {
    active: "",
    paused: "用户手动暂停真实跟单",
    stopped: "用户手动停止真实跟单",
  };
  try {
    await apiFetch(`/api/live/subscriptions/${encodeURIComponent(liveSubId)}/params`, {
      method: "POST",
      body: JSON.stringify({
        status: nextStatus,
        stop_reason: reasonMap[nextStatus] ?? "",
      }),
    });
    state.selectedLiveSubId = liveSubId;
    await loadLivePortfolio();
    loadHealth();
  } catch (err) {
    alert(`实盘状态更新失败：${err.message}`);
  }
}

async function loadLiveDetail(liveSubId, scrollToDetail = false) {
  try {
    state.selectedLiveSubId = liveSubId;
    document.querySelectorAll("#live-subs-tbody tr[data-live-sub-id]").forEach((tr) => {
      tr.classList.toggle("row-selected", tr.dataset.liveSubId === liveSubId);
    });

    const detail = await apiFetch(`/api/live/subscriptions/${encodeURIComponent(liveSubId)}`);
    const panel = $("live-detail-panel");
    panel.classList.remove("hidden");
    $("live-detail-title").textContent = `真实跟单明细 · ${detail.display_name} (${detail.execution_mode})`;
    const m = detail.post_metrics || {};
    $("live-detail-subtitle").textContent =
      `状态: ${detail.status.toUpperCase()} | 额度 ${fmtUsd(detail.spent_usd)} / ${fmtUsd(detail.max_usage_budget_usd)}（剩余 ${fmtUsd(detail.remaining_budget_usd)}） | ` +
      `单笔上限 ${fmtUsd(detail.max_order_usd)} | 实盘盈亏 ${fmtUsd(m.realized_pnl_usd)} (${fmtPct(m.live_roi)}) | 订单 ${m.total_orders || 0} 笔（成交 ${m.filled_orders || 0} / 额度拦截 ${m.blocked_budget_count || 0}）` +
      (detail.stop_reason ? ` | 原因: ${detail.stop_reason}` : "");

    $("btn-live-detail-start").classList.toggle("hidden", detail.status === "active");
    $("btn-live-detail-pause").classList.toggle("hidden", detail.status !== "active");
    $("btn-live-detail-stop").classList.toggle("hidden", detail.status === "stopped");

    const ordersTbody = $("live-orders-tbody");
    ordersTbody.innerHTML =
      (detail.orders || [])
        .map(
          (o) => `
          <tr>
            <td>
              <div>${escapeHtml(o.market_title)}</div>
              <div class="mono">[${escapeHtml(o.category)}] ${escapeHtml(o.side)} ${escapeHtml(o.outcome)} · ${fmtDateTime(o.trade_ts)}</div>
            </td>
            <td class="mono">${Number(o.trader_price).toFixed(3)} → ${Number(o.limit_price).toFixed(3)}<br>滑点 ${Number(o.slippage_cents).toFixed(3)}</td>
            <td class="mono"><strong>${fmtUsd(o.notional_usd)}</strong><br>${escapeHtml(o.execution_mode)}</td>
            <td>${liveOrderStatusBadge(o.status)}${o.exchange_order_id ? `<div class="mono">ID: ${escapeHtml(o.exchange_order_id)}</div>` : ""}${o.skip_reason ? `<div class="mono">${escapeHtml(o.skip_reason)}</div>` : ""}</td>
            <td class="${Number(o.pnl_usd) >= 0 ? "pos" : "neg"}">${fmtUsd(o.pnl_usd)}</td>
          </tr>`
        )
        .join("") || `<tr><td colspan="5" class="hint">暂无实盘订单记录。点击「立即同步信号」或等待新成交触发。</td></tr>`;

    const reviewsWrap = $("live-reviews-list");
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
                <div>${aiActionBadge(r.action)} <span class="badge">${r.trigger_type === "scheduled_4h" ? "4h 自动实盘巡检" : "手动实盘复盘"}</span></div>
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
                  ? `<div class="param-diff"><strong>建议实盘参数调整：</strong><br>${diffLines.map(escapeHtml).join("<br>")}</div>`
                  : ""
              }
              <div style="margin-top:8px;display:flex;justify-content:space-between;align-items:center;">
                <span class="mono">${r.applied ? "✓ 已自动/人工生效" : "⏳ 尚未生效（待人工采纳）"}</span>
                ${
                  !r.applied && r.action !== "KEEP"
                    ? `<button class="btn btn-live btn-sm btn-apply-live-review" data-sub="${escapeHtml(detail.live_sub_id)}" data-rid="${r.id}">一键采纳实盘建议</button>`
                    : ""
                }
              </div>
            </div>`;
        })
        .join("") || `<p class="hint">尚无 4 小时实盘 AI 复盘记录。系统将在到期自动执行，或可点击「立即执行 4h AI 复盘」体验。</p>`;

    reviewsWrap.querySelectorAll(".btn-apply-live-review").forEach((btn) => {
      btn.addEventListener("click", async () => {
        try {
          await apiFetch(`/api/live/subscriptions/${encodeURIComponent(btn.dataset.sub)}/reviews/${btn.dataset.rid}/apply`, {
            method: "POST",
            body: JSON.stringify({}),
          });
          await loadLivePortfolio();
          loadHealth();
        } catch (err) {
          alert(`采纳实盘建议失败：${err.message}`);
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
    console.error("loadLiveDetail failed:", err);
    alert(`加载实盘明细失败：${err.message}`);
  }
}

async function triggerLiveAiReview(liveSubId, btnEl = null) {
  const prevText = btnEl ? btnEl.textContent : "";
  try {
    if (btnEl) {
      btnEl.disabled = true;
      btnEl.textContent = "DeepSeek 实盘复盘中...";
    }
    const res = await apiFetch(`/api/live/subscriptions/${encodeURIComponent(liveSubId)}/review`, {
      method: "POST",
      body: JSON.stringify({
        use_deepseek: $("batch-use-deepseek").checked,
        sync_before_review: false,
      }),
    });
    await loadLivePortfolio();
    await loadLiveDetail(liveSubId);
    loadHealth();
    if (res.decision) {
      alert(`实盘 AI 复盘完成！\n决策：${res.decision.action}\n说明：${res.decision.summary}`);
    }
  } catch (err) {
    alert(`实盘 AI 复盘失败：${err.message}`);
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

function renderGenUiWidgetHtml(widget, idx = 0) {
  if (!widget || !widget.widget_type) return "";
  if (widget.widget_type === "trader_score_chart") {
    const rows = (widget.items || [])
      .map(
        (it) => `
        <div class="genui-bar-row">
          <div class="genui-bar-head">
            <span><strong>${escapeHtml(it.label)}</strong> <span class="badge">${escapeHtml(it.tag)}</span></span>
            <span class="mono">${Number(it.score).toFixed(1)}分 · 延迟收益 ${fmtUsd(it.delayed_pnl)}</span>
          </div>
          <div class="genui-bar-track"><div class="genui-bar-fill" style="width:${Math.min(100, Number(it.score))}%"></div></div>
        </div>`
      )
      .join("");
    return `<div class="genui-widget"><div class="genui-widget-title">📊 ${escapeHtml(widget.title || "交易员评分对比")}</div>${rows}</div>`;
  }
  if (widget.widget_type === "copy_portfolio_chart") {
    const items = widget.items || [];
    const maxEq = Math.max(1, ...items.map((x) => Number(x.equity_usd || 0)));
    const rows = items
      .map((it) => {
        const pct = Math.min(100, Math.round((Number(it.equity_usd || 0) / maxEq) * 100));
        return `
          <div class="genui-bar-row">
            <div class="genui-bar-head">
              <span><strong>${escapeHtml(it.display_name)}</strong> (${escapeHtml(it.status)})</span>
              <span class="${Number(it.pnl_usd) >= 0 ? "pos" : "neg"}">${fmtUsd(it.equity_usd)} (${fmtUsd(it.pnl_usd)})</span>
            </div>
            <div class="genui-bar-track"><div class="genui-bar-fill" style="width:${pct}%"></div></div>
          </div>`;
      })
      .join("");
    return `<div class="genui-widget"><div class="genui-widget-title">📈 ${escapeHtml(widget.title || "模拟盘净值分布")}</div>${rows}</div>`;
  }
  if (widget.widget_type === "action_confirm_card" && widget.proposal) {
    const p = widget.proposal;
    const encoded = encodeURIComponent(JSON.stringify(p));
    return `
      <div class="genui-widget genui-confirm-card">
        <div class="genui-widget-title">🛡️ ${escapeHtml(widget.title || "待人工确认操盘卡片")}</div>
        <div style="font-size:12.5px;margin-bottom:6px;">
          动作: <span class="badge badge-warn">${escapeHtml(p.action_type)}</span> · 目标: <strong>${escapeHtml(p.display_name || p.target_trader)}</strong>
        </div>
        <div style="font-size:12px;color:#fde68a;margin-bottom:6px;">理由：${escapeHtml(p.reason || "-")}</div>
        <div class="mono" style="margin-bottom:8px;">参数：${escapeHtml(JSON.stringify(p.params || {}))}</div>
        <button type="button" class="btn btn-warning btn-sm btn-exec-proposal" data-proposal="${encoded}">✓ 确认执行此操作</button>
        <span class="mono proposal-status" style="margin-left:8px;"></span>
      </div>`;
  }
  return "";
}

function bindGenUiButtons(containerEl) {
  containerEl.querySelectorAll(".btn-exec-proposal").forEach((btn) => {
    if (btn.dataset.bound === "1") return;
    btn.dataset.bound = "1";
    btn.addEventListener("click", async () => {
      const statusEl = btn.parentElement.querySelector(".proposal-status");
      try {
        btn.disabled = true;
        statusEl.textContent = "执行中...";
        const proposal = JSON.parse(decodeURIComponent(btn.dataset.proposal));
        const res = await apiFetch("/api/chat/actions/execute", {
          method: "POST",
          body: JSON.stringify({ proposal }),
        });
        statusEl.textContent = `✓ ${res.message || "已生效"}`;
        btn.textContent = "已执行";
        loadHealth();
      } catch (err) {
        btn.disabled = false;
        statusEl.textContent = `✕ 失败: ${err.message}`;
      }
    });
  });
}

async function loadSessionMessages(sessionId) {
  state.activeSessionId = sessionId;
  document.querySelectorAll(".session-item").forEach((el) => {
    el.classList.toggle("active", el.dataset.sid === sessionId);
  });
  const data = await apiFetch(`/api/chat/sessions/${encodeURIComponent(sessionId)}`);
  const sess = data.session || {};
  $("chat-session-title").textContent = sess.title || "V3 AI 调研助手";
  $("chat-summary-banner").textContent = sess.summary
    ? `【已触发上下文滚动压缩摘要】${sess.summary}`
    : "支持自动路由 deepseek-reasoner、渐进加载 Skills、隔离 Subagent 深挖与受控模拟盘确认卡片";

  const box = $("chat-messages");
  const msgs = data.messages || [];
  if (msgs.length === 0) {
    box.innerHTML = `<div class="hint" style="margin:auto;text-align:center;">开始提问吧！点击上方快捷问题体验 SSE 流式、深度推理链、子代理隔离与交互确认卡片。</div>`;
    return;
  }

  box.innerHTML = msgs
    .map((m) => {
      const meta = m.meta || {};
      const traces = meta.tool_traces || [];
      const widgets = meta.ui_widgets || [];
      const reasoning = meta.reasoning_content || "";
      const cachePct = meta.cache_hit_rate ? `${(Number(meta.cache_hit_rate) * 100).toFixed(0)}%` : "0%";

      const reasoningHtml = reasoning
        ? `<details class="reasoning-box"><summary>🧠 深度思考链 (${reasoning.length} 字)</summary><div class="reasoning-body">${escapeHtml(reasoning)}</div></details>`
        : "";
      const traceHtml =
        traces.length > 0
          ? `<details class="tool-trace-box">
              <summary>🔧 本轮调用 ${traces.length} 次工具 ${meta.token_usage?.total_tokens ? `· Tokens: ${meta.token_usage.total_tokens} · Cache命中 ${cachePct}` : ""} ${meta.compacted ? "· 已压缩上下文" : ""}</summary>
              ${traces
                .map(
                  (t) =>
                    `<div class="tool-trace-item">• <strong>${escapeHtml(t.tool)}</strong>(${escapeHtml(JSON.stringify(t.arguments || {}))}) ${t.latency_ms !== undefined ? `[${t.latency_ms}ms]` : ""} ${t.hook_tags ? `<code>[${escapeHtml(t.hook_tags.join(","))}]</code>` : ""}</div>`
                )
                .join("")}
            </details>`
          : "";
      const widgetsHtml = widgets.map((w, i) => renderGenUiWidgetHtml(w, i)).join("");
      const h = meta.harness || null;
      const harnessBadgeHtml = h
        ? `<span class="badge ${h.grounded_ok ? "badge-pass" : "badge-warn"}">🛡️ Verifier ${h.grounded_ok ? "✓" : "重试" + h.verifier_retries}</span> ` +
          `<span class="mono">费用 $${Number(h.estimated_cost_usd || 0).toFixed(5)} · Tape ${escapeHtml(h.run_id)}</span>`
        : "";
      const footerHtml =
        m.role === "assistant" && meta.model
          ? `<div class="mono" style="margin-top:6px;font-size:11px;">${escapeHtml(meta.model)} ${meta.route_reason ? `(${escapeHtml(meta.route_reason)})` : ""} · ${fmtTime(m.created_at)} ${harnessBadgeHtml ? "· " + harnessBadgeHtml : ""}</div>`
          : "";
      return `<div class="chat-bubble ${escapeHtml(m.role)}">${reasoningHtml}${traceHtml}${widgetsHtml}<div>${escapeHtml(m.content)}</div>${footerHtml}</div>`;
    })
    .join("");
  bindGenUiButtons(box);
  box.scrollTop = box.scrollHeight;
}

async function loadMemories() {
  try {
    const res = await apiFetch("/api/memories");
    const semantic = res.memories || [];
    const episodic = res.episodic || [];
    const procedural = res.procedural || [];
    const skills = res.skills || [];
    const wrap = $("memories-list");

    const sections = [];
    if (semantic.length) {
      sections.push(`<div class="mem-section-label">语义记忆 Semantic (${semantic.length})</div>`);
      semantic.forEach((m) => {
        sections.push(`
          <div class="memory-item">
            <div>
              <span class="badge">${escapeHtml(m.category)}</span> <strong>${escapeHtml(m.mem_key)}</strong>
              <div style="margin-top:3px;color:#cbd5e1;">${escapeHtml(m.mem_value)}</div>
            </div>
            <button type="button" class="btn btn-secondary btn-del-mem" data-mid="${m.id}">✕</button>
          </div>`);
      });
    }
    if (episodic.length) {
      sections.push(`<div class="mem-section-label">情景教训 Episodic (${episodic.length})</div>`);
      episodic.slice(0, 6).forEach((e) => {
        sections.push(`
          <div class="memory-item">
            <div>
              <span class="badge badge-warn">${escapeHtml(e.outcome_tag)}</span> <strong>${escapeHtml(e.title)}</strong>
              <div style="margin-top:3px;color:#cbd5e1;">${escapeHtml(e.lesson.slice(0, 110))}</div>
            </div>
          </div>`);
      });
    }
    if (procedural.length) {
      sections.push(`<div class="mem-section-label">程序规则 Procedural (${procedural.length})</div>`);
      procedural.slice(0, 5).forEach((p) => {
        sections.push(`
          <div class="memory-item">
            <div><strong>${escapeHtml(p.rule_key)}</strong><div style="margin-top:3px;color:#cbd5e1;">${escapeHtml(p.rule_text)}</div></div>
          </div>`);
      });
    }
    if (skills.length) {
      sections.push(`<div class="mem-section-label">按需 Skills (${skills.length})</div>`);
      skills.forEach((s) => {
        sections.push(`<div class="memory-item"><div><span class="badge badge-pass">${escapeHtml(s.name)}</span><div style="margin-top:3px;color:#94a3b8;">${escapeHtml(s.description)}</div></div></div>`);
      });
    }

    wrap.innerHTML = sections.length ? sections.join("") : `<div class="hint">暂无记忆，可在上方写入或在对话中让 AI 自动记住。</div>`;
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
  if (box.querySelector(".hint")) box.innerHTML = "";

  const userEl = document.createElement("div");
  userEl.className = "chat-bubble user";
  userEl.textContent = text;
  box.appendChild(userEl);

  const botEl = document.createElement("div");
  botEl.className = "chat-bubble assistant";
  botEl.innerHTML = `
    <div class="live-route mono" style="margin-bottom:6px;color:#60a5fa;">连接流式引擎中...</div>
    <details class="reasoning-box hidden"><summary>🧠 深度思考链（实时流式）</summary><div class="reasoning-body"></div></details>
    <div class="live-tools"></div>
    <div class="live-widgets"></div>
    <div class="live-content"></div>
  `;
  box.appendChild(botEl);
  box.scrollTop = box.scrollHeight;

  const routeEl = botEl.querySelector(".live-route");
  const rBox = botEl.querySelector(".reasoning-box");
  const rBody = botEl.querySelector(".reasoning-body");
  const toolsEl = botEl.querySelector(".live-tools");
  const widgetsEl = botEl.querySelector(".live-widgets");
  const contentEl = botEl.querySelector(".live-content");

  $("btn-send-chat").disabled = true;
  try {
    const resp = await fetch(`/api/chat/sessions/${encodeURIComponent(sid)}/stream`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message: text,
        use_deepseek: $("chat-use-deepseek").checked,
        route_mode: $("chat-route-mode").value,
      }),
    });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    const handleSseBlock = (block) => {
      let evName = "message";
      let dataStr = "";
      block.split("\n").forEach((line) => {
        if (line.startsWith("event:")) evName = line.slice(6).trim();
        else if (line.startsWith("data:")) dataStr += line.slice(5).trim();
      });
      if (!dataStr) return;
      const payload = JSON.parse(dataStr);

      if (evName === "route_selected") {
        routeEl.textContent = `⚡ 路由: ${payload.model} · ${payload.reason}`;
      } else if (evName === "memory_recalled") {
        routeEl.textContent += ` · 召回 ${payload.count} 条三层记忆`;
      } else if (evName === "reasoning_delta") {
        rBox.classList.remove("hidden");
        rBox.open = true;
        rBody.textContent += payload.delta;
        rBody.scrollTop = rBody.scrollHeight;
      } else if (evName === "tool_start") {
        const div = document.createElement("div");
        div.className = "tool-trace-box";
        div.textContent = `🔧 正在调用 ${payload.tool}(${JSON.stringify(payload.arguments || {})})...`;
        toolsEl.appendChild(div);
      } else if (evName === "tool_end") {
        const div = document.createElement("div");
        div.className = "tool-trace-box";
        div.textContent = `✓ ${payload.tool} [${payload.latency_ms}ms] Hooks:[${(payload.hook_tags || []).join(",")}]`;
        toolsEl.appendChild(div);
      } else if (evName === "ui_widget") {
        const wDiv = document.createElement("div");
        wDiv.innerHTML = renderGenUiWidgetHtml(payload);
        widgetsEl.appendChild(wDiv);
        bindGenUiButtons(wDiv);
      } else if (evName === "harness_guard") {
        const div = document.createElement("div");
        div.className = "tool-trace-box";
        div.style.color = "#fbbf24";
        div.textContent = `🛡️ Harness [${payload.type}]: ${payload.reason}`;
        toolsEl.appendChild(div);
      } else if (evName === "verifier_check") {
        const div = document.createElement("div");
        div.className = "tool-trace-box";
        div.style.color = payload.passed ? "#34d399" : "#fbbf24";
        div.textContent = payload.passed
          ? `🛡️ RuntimeVerifier 零幻觉校验通过 (retries=${payload.retry})`
          : `🛡️ RuntimeVerifier 检出问题：${(payload.issues || []).join("；")}`;
        toolsEl.appendChild(div);
      } else if (evName === "harness_summary") {
        routeEl.textContent += ` · 费用 $${Number(payload.estimated_cost_usd || 0).toFixed(5)} · Tape ${payload.run_id}`;
      } else if (evName === "token_delta") {
        contentEl.textContent += payload.delta;
      } else if (evName === "error") {
        contentEl.textContent += `\n[错误] ${payload.error}`;
      }
      box.scrollTop = box.scrollHeight;
    };

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parts = buffer.split("\n\n");
      buffer = parts.pop() || "";
      parts.forEach(handleSseBlock);
    }

    await loadChatSessions();
    await loadMemories();
    loadHealth();
  } catch (err) {
    contentEl.textContent = `发送失败：${err.message}`;
  } finally {
    $("btn-send-chat").disabled = false;
  }
}

/* ---------- 历史与观测日志 Tab（含 Harness 黑匣子监控） ---------- */
async function loadHarnessPanel() {
  try {
    const res = await apiFetch("/api/harness/runs?limit=20");
    const s = res.stats || {};
    $("harness-kpi-grid").innerHTML = `
      <div class="kpi"><div class="kpi-label">黑匣子录屏总数 / 零幻觉率</div><div class="kpi-val">${s.total_runs || 0} 次 · ${fmtPct(s.grounded_pass_rate ?? 1)}</div></div>
      <div class="kpi"><div class="kpi-label">累计估算费用 / 平均 Cache 命中</div><div class="kpi-val">$${Number(s.total_cost_usd || 0).toFixed(4)} · ${fmtPct(s.avg_cache_hit_rate || 0)}</div></div>
      <div class="kpi"><div class="kpi-label">死循环拦截 / 权限网关拦截</div><div class="kpi-val">${s.total_doom_loops || 0} / ${s.total_permission_blocks || 0}</div></div>
      <div class="kpi"><div class="kpi-label">Verifier 自动纠偏 / 平均耗时</div><div class="kpi-val">${s.total_verifier_retries || 0} 次 · ${s.avg_elapsed_ms || 0}ms</div></div>
    `;

    const hBody = $("harness-runs-tbody");
    hBody.innerHTML =
      (res.runs || [])
        .map(
          (r) => `
          <tr>
            <td class="mono">${escapeHtml(r.run_id)}</td>
            <td style="max-width:220px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${escapeHtml(r.user_message)}">${escapeHtml(r.user_message)}</td>
            <td class="mono">${escapeHtml(r.model)}<br><span class="badge ${r.status === "ok" || r.status === "verifier_corrected" ? "badge-pass" : "badge-warn"}">${escapeHtml(r.status)}</span></td>
            <td class="mono">${r.steps_used} 步 / ${r.tool_calls_count} 工具</td>
            <td>${r.grounded_ok ? `<span class="badge badge-pass">零幻觉 ✓</span>` : `<span class="badge badge-reject">需核查</span>`} <span class="mono">纠偏 ${r.verifier_retries}</span></td>
            <td class="mono">${r.doom_loop_triggers} / ${r.permission_blocks}</td>
            <td class="mono">$${Number(r.estimated_cost_usd || 0).toFixed(5)}<br>${r.elapsed_ms}ms</td>
            <td>
              <div class="row-actions">
                <button type="button" class="btn btn-secondary btn-replay-l0" data-rid="${escapeHtml(r.run_id)}">L0回放校验</button>
                <button type="button" class="btn btn-secondary btn-view-tape" data-rid="${escapeHtml(r.run_id)}">黑匣子</button>
              </div>
            </td>
          </tr>`
        )
        .join("") || `<tr><td colspan="8" class="hint">暂无黑匣子录屏记录。在「AI 对话助手」中提问一次即可自动录制 Trajectory Tape。</td></tr>`;

    hBody.querySelectorAll(".btn-replay-l0").forEach((b) => {
      b.addEventListener("click", async () => {
        try {
          const rep = await apiFetch(`/api/harness/runs/${encodeURIComponent(b.dataset.rid)}/replay`, {
            method: "POST",
            body: JSON.stringify({ tier: "L0_READ_ONLY" }),
          });
          alert(
            `离线确定性回放完成（零 Token 消耗）\nRun: ${rep.run_id}\n策略: ${rep.replay_policy_tier}\n` +
              `回放工具数: ${rep.replayed_tool_count}\n策略拦截数: ${rep.policy_violations.length}\n` +
              `Verifier 零幻觉: ${rep.verifier_passed ? "PASS" : "FAIL"}\n` +
              (rep.policy_violations.length ? `拦截详情：${rep.policy_violations.join("；")}` : "全部步骤符合 L0 只读合规策略。")
          );
        } catch (err) {
          alert(`回放失败：${err.message}`);
        }
      });
    });

    hBody.querySelectorAll(".btn-view-tape").forEach((b) => {
      b.addEventListener("click", async () => {
        const rec = await apiFetch(`/api/harness/runs/${encodeURIComponent(b.dataset.rid)}`);
        $("modal-title").textContent = `Harness 黑匣子轨迹 · ${rec.run_id}`;
        $("modal-body").innerHTML = `<pre style="white-space:pre-wrap;font-size:12px;background:#090e1a;padding:12px;border-radius:8px;">${escapeHtml(JSON.stringify(rec, null, 2))}</pre>`;
        $("detail-modal").classList.remove("hidden");
      });
    });
  } catch (err) {
    console.error("Failed loading harness panel:", err);
  }
}

async function loadHistoryPanel() {
  loadHarnessPanel();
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
        (tr) => {
          const hit = Number(tr.cache_hit_tokens || 0);
          const pt = Number(tr.prompt_tokens || 0);
          const hitPct = pt > 0 ? `${Math.round((hit / pt) * 100)}%` : "-";
          return `
        <tr>
          <td>#${tr.id}</td>
          <td class="mono">${escapeHtml(tr.trace_type)}</td>
          <td class="mono">${escapeHtml(tr.model)} (${escapeHtml(tr.prompt_version)})</td>
          <td class="mono">${tr.prompt_tokens} / ${tr.completion_tokens}</td>
          <td class="mono">${hit > 0 ? `${hit} (${hitPct})` : hitPct}</td>
          <td class="mono">${tr.latency_ms}ms</td>
          <td>${tr.error ? `<span class="badge badge-reject">ERR</span>` : `<span class="badge badge-pass">OK</span>`}</td>
        </tr>`;
        }
      )
      .join("") || `<tr><td colspan="7" class="hint">暂无 LLM Trace 记录</td></tr>`;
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

  $("batch-seed-select").addEventListener("change", (e) => {
    $("batch-seed-address").value = e.target.value || "";
  });

  $("batch-seed-address").addEventListener("input", () => {
    const val = $("batch-seed-address").value.trim().toLowerCase();
    const sel = $("batch-seed-select");
    if (sel && !Array.from(sel.options).some((o) => o.value.toLowerCase() === val)) {
      sel.value = "";
    }
  });

  $("batch-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const source = $("batch-source").value;
    const similarSeed = ($("batch-seed-address").value || $("batch-seed-select").value || "").trim();
    const payload = {
      user_goal: $("user-goal").value.trim(),
      source,
      similar_to_address: similarSeed,
      candidate_limit: Number($("batch-limit").value || 10),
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
      renderSeedProfileCard(null);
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
  $("btn-refresh-harness").addEventListener("click", loadHarnessPanel);
  $("btn-run-harness-bench").addEventListener("click", async () => {
    const box = $("harness-bench-box");
    box.classList.remove("hidden");
    box.innerHTML = `<span class="hint">正在对全部黑匣子轨迹运行零 Token 多策略离线压测矩阵...</span>`;
    try {
      const bench = await apiFetch("/api/harness/benchmark", {
        method: "POST",
        body: JSON.stringify({ limit: 20 }),
      });
      const mx = bench.matrix || {};
      box.innerHTML = `
        <h4>📊 Harness 离线多策略基准压测结果（样本数：${bench.sample_count} 条黑匣子轨迹）</h4>
        <div class="kpi-grid" style="margin-bottom:0;grid-template-columns:repeat(3,1fr);">
          <div class="kpi"><div class="kpi-label">L2 标准策略通过率</div><div class="kpi-val pos">${fmtPct(mx.L2_STANDARD_POLICY?.pass_rate ?? 1)} (${mx.L2_STANDARD_POLICY?.passed || 0}/${mx.L2_STANDARD_POLICY?.total || 0})</div></div>
          <div class="kpi"><div class="kpi-label">L0 严格只读沙箱合规率</div><div class="kpi-val">${fmtPct(mx.L0_STRICT_READONLY?.pass_rate ?? 1)} (${mx.L0_STRICT_READONLY?.passed || 0}/${mx.L0_STRICT_READONLY?.total || 0})</div></div>
          <div class="kpi"><div class="kpi-label">Runtime 零幻觉率</div><div class="kpi-val pos">${fmtPct(mx.RUNTIME_GROUNDEDNESS?.pass_rate ?? 1)} (${mx.RUNTIME_GROUNDEDNESS?.passed || 0}/${mx.RUNTIME_GROUNDEDNESS?.total || 0})</div></div>
        </div>
      `;
    } catch (err) {
      box.innerHTML = `<span class="neg">压测失败：${escapeHtml(err.message)}</span>`;
    }
  });
  $("modal-close-btn").addEventListener("click", closeTraderModal);
  $("modal-close-backdrop").addEventListener("click", closeTraderModal);

  /* --- 智能模拟跟单事件 --- */
  $("btn-single-enroll").addEventListener("click", () => {
    if (state.activeSingleReport) openEnrollModalFromReport(state.activeSingleReport);
  });
  $("btn-single-find-similar").addEventListener("click", () => {
    if (state.activeSingleReport) {
      jumpToSimilarSearch(
        state.activeSingleReport.address,
        state.activeSingleReport.display_name || state.activeSingleReport.address.slice(0, 12)
      );
    }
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
    const submitBtn = $("cm-submit-btn");
    const origBtnText = submitBtn.textContent;
    try {
      submitBtn.disabled = true;
      submitBtn.textContent = mode === "edit" ? "正在保存参数..." : "正在加入模拟跟单...";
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
        // 实时地址的首次成交同步在后台异步运行，3 秒后自动刷新一次列表展示最新镜像订单
        setTimeout(() => {
          if (document.querySelector("#tab-copy.active")) {
            loadCopyPortfolio();
          }
        }, 3000);
      }
    } catch (err) {
      alert(`保存失败：${err.message}`);
    } finally {
      submitBtn.disabled = false;
      submitBtn.textContent = origBtnText;
    }
  });

  $("btn-refresh-copy").addEventListener("click", () => {
    loadCopyPortfolio();
    loadHealth();
  });

  document.querySelectorAll(".sort-btn[data-copy-sort]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const field = btn.dataset.copySort;
      if (state.copySort.field === field) {
        state.copySort.dir = state.copySort.dir === "desc" ? "asc" : "desc";
      } else {
        state.copySort.field = field;
        // 状态默认活跃在前（asc），金额/净值/盈亏/回撤默认从高到低（desc）
        state.copySort.dir = field === "status" ? "asc" : "desc";
      }
      renderCopySubscriptionsTable();
    });
  });

  $("btn-detail-sync").addEventListener("click", async () => {
    if (!state.selectedCopySubId) return;
    try {
      $("btn-detail-sync").disabled = true;
      const scenario = $("copy-demo-scenario") ? $("copy-demo-scenario").value : "normal";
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

  $("btn-detail-promote").addEventListener("click", () => {
    const sub = state.copySubscriptions.find((x) => x.sub_id === state.selectedCopySubId);
    if (sub) openPromoteLiveModal(sub);
  });

  /* --- 真实跟单（Live Copy-Trading）与一键同比例同步事件 --- */
  $("promote-modal-close").addEventListener("click", closePromoteLiveModal);
  $("promote-modal-backdrop").addEventListener("click", closePromoteLiveModal);
  $("pm-budget").addEventListener("input", renderPromotePreview);
  $("pm-daily-ratio").addEventListener("input", renderPromotePreview);

  $("promote-live-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const paperSubId = $("pm-paper-sub-id").value;
    const budget = Number($("pm-budget").value);
    if (!paperSubId || !Number.isFinite(budget) || budget < 10) {
      alert("必须设置合法的最大使用金额额度（至少 $10 USD）才能同步到真实跟单。");
      return;
    }
    const dailyRatio = Math.max(0.1, Math.min(1.0, Number($("pm-daily-ratio").value || 50) / 100));
    const execMode = $("pm-exec-mode").value;
    if (execMode === "live_clob") {
      const ok = confirm(`确认开启真实链上下单（live_clob）？\n累计最大使用金额将被硬限制在 ${fmtUsd(budget)} 以内。`);
      if (!ok) return;
    }
    const btn = $("pm-submit-btn");
    const origTxt = btn.textContent;
    try {
      btn.disabled = true;
      btn.textContent = "正在同比例同步至真实跟单...";
      const created = await apiFetch("/api/live/promote", {
        method: "POST",
        body: JSON.stringify({
          paper_sub_id: paperSubId,
          max_usage_budget_usd: budget,
          daily_cap_ratio: dailyRatio,
          execution_mode: execMode,
          auto_apply_ai: $("pm-auto-apply").checked,
        }),
      });
      closePromoteLiveModal();
      state.selectedLiveSubId = created.live_sub_id;
      switchTab("live");
      loadHealth();
      setTimeout(() => {
        if (document.querySelector("#tab-live.active")) {
          loadLivePortfolio();
        }
      }, 3000);
    } catch (err) {
      alert(`同步到真实跟单失败：${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = origTxt;
    }
  });

  $("btn-refresh-live").addEventListener("click", () => {
    loadLivePortfolio();
    loadHealth();
  });

  $("btn-refresh-live-account").addEventListener("click", async () => {
    const btn = $("btn-refresh-live-account");
    const orig = btn.textContent;
    try {
      btn.disabled = true;
      btn.textContent = "刷新中...";
      const snap = await apiFetch("/api/live/account/refresh", {
        method: "POST",
        body: JSON.stringify({}),
      });
      renderLiveAccountSnapshot(snap);
    } catch (err) {
      alert(`刷新账号余额失败：${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  });

  $("btn-live-kill-switch").addEventListener("click", async () => {
    if (!confirm("🚨 确认触发全局一键紧急止停？\n将立即暂停全部活跃的真实跟单订阅，停止后续下单！")) return;
    try {
      const res = await apiFetch("/api/live/emergency-stop", {
        method: "POST",
        body: JSON.stringify({ reason: "用户在界面触发全局一键紧急止停（Kill Switch）" }),
      });
      alert(`全局紧急止停已执行：共暂停 ${res.paused_count} 个活跃真实跟单。`);
      await loadLivePortfolio();
      loadHealth();
    } catch (err) {
      alert(`紧急止停失败：${err.message}`);
    }
  });

  $("btn-live-detail-sync").addEventListener("click", async () => {
    if (!state.selectedLiveSubId) return;
    const btn = $("btn-live-detail-sync");
    try {
      btn.disabled = true;
      btn.textContent = "正在同步...";
      await apiFetch(`/api/live/subscriptions/${encodeURIComponent(state.selectedLiveSubId)}/sync`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      await loadLivePortfolio();
    } catch (err) {
      alert(`实盘同步失败：${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "立即同步信号";
    }
  });

  $("btn-live-detail-review").addEventListener("click", () => {
    if (state.selectedLiveSubId) triggerLiveAiReview(state.selectedLiveSubId, $("btn-live-detail-review"));
  });

  $("btn-live-detail-edit").addEventListener("click", () => {
    const sub = state.liveSubscriptions.find((x) => x.live_sub_id === state.selectedLiveSubId);
    if (sub) openLiveEditModal(sub);
  });

  $("btn-live-detail-start").addEventListener("click", () => {
    if (state.selectedLiveSubId) setLiveStatus(state.selectedLiveSubId, "active");
  });
  $("btn-live-detail-pause").addEventListener("click", () => {
    if (state.selectedLiveSubId) setLiveStatus(state.selectedLiveSubId, "paused");
  });
  $("btn-live-detail-stop").addEventListener("click", () => {
    if (state.selectedLiveSubId) setLiveStatus(state.selectedLiveSubId, "stopped");
  });

  $("live-edit-close").addEventListener("click", closeLiveEditModal);
  $("live-edit-backdrop").addEventListener("click", closeLiveEditModal);

  $("live-edit-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const liveSubId = $("le-sub-id").value;
    const btn = $("le-submit-btn");
    const orig = btn.textContent;
    try {
      btn.disabled = true;
      btn.textContent = "正在保存...";
      await apiFetch(`/api/live/subscriptions/${encodeURIComponent(liveSubId)}/params`, {
        method: "POST",
        body: JSON.stringify({
          max_usage_budget_usd: Number($("le-budget").value),
          daily_spend_cap_usd: Number($("le-daily-cap").value),
          execution_mode: $("le-exec-mode").value,
          max_position_pct: Number($("le-max-pos").value),
          max_delay_seconds: Number($("le-delay").value),
          max_slippage_cents: Number($("le-slippage").value),
          stop_loss_pct: Number($("le-sl").value),
          max_drawdown_stop_pct: Number($("le-dd").value),
          review_interval_hours: Number($("le-interval").value),
          avoid_categories: $("le-avoid").value.split(",").map((s) => s.trim()).filter(Boolean),
          auto_apply_ai: $("le-auto-apply").checked,
        }),
      });
      closeLiveEditModal();
      await loadLivePortfolio();
      loadHealth();
    } catch (err) {
      alert(`保存实盘参数失败：${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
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
