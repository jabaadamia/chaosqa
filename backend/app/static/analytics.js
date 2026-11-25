// Dedicated Analytics & History view controller.
import { findingScreenshotUrl, getAnalytics, getRun, listRuns } from "./api.js";
import { renderActivityChart, renderBreakdownPanel, renderUsageChart } from "./charts.js";
import { renderFindingCard } from "./findings.js";
import {
  CHEVRON,
  badgeHtml,
  copyText,
  downloadText,
  escapeHtml,
  formatDuration,
  formatRelative,
  formatTokens,
  formatUsd,
  runBadgeMeta,
  shortUrl,
} from "./ui.js";

const STAGES = [
  { id: "explorer", label: "Explorer" },
  { id: "reproducer", label: "Reproducer" },
  { id: "fixer", label: "Fixer" },
  { id: "verifier", label: "Verifier" },
  { id: "human_gate", label: "Human Gate" },
];
const WHITEBOX_ONLY = new Set(["fixer", "verifier", "human_gate"]);

export function createAnalyticsController({ onBackToWorkspace, onOpenRunInWorkspace, onToast }) {
  const $ = (id) => document.getElementById(id);
  const els = {
    view: $("analytics-view"),
    backBtn: $("analytics-back-btn"),
    refreshBtn: $("analytics-refresh-btn"),
    windowBtns: document.querySelectorAll("[data-analytics-days]"),
    metricBtns: document.querySelectorAll("[data-usage-metric]"),
    usageLegend: $("chart-usage-legend"),
    kpiGrid: $("analytics-kpis"),
    usageChart: $("chart-usage"),
    activityChart: $("chart-activity"),
    breakdownPanel: $("chart-breakdown"),
    searchInput: $("history-search"),
    modeSelect: $("history-filter-mode"),
    statusSelect: $("history-filter-status"),
    listCount: $("history-list-count"),
    runList: $("analytics-run-list"),
    detailPane: $("analytics-run-detail"),
  };

  const state = {
    days: 14,
    usageMetric: "tokens",
    analytics: null,
    runs: [],
    selectedRunId: null,
    selectedRunDetail: null,
    sectionOverrides: new Map(),
    search: "",
    modeFilter: "all",
    statusFilter: "all",
    loading: false,
  };

  function renderKpis(summary) {
    const s = summary || {};
    const totalRuns = Number(s.total_runs || 0);
    const wb = Number(s.whitebox_runs || 0);
    const bb = Number(s.blackbox_runs || 0);
    const verified = Number(s.verified_findings || 0);
    const fixed = Number(s.fixed_findings || 0);
    const approved = Number(s.approved_findings || 0);
    const discarded = Number(s.discarded_findings || 0);
    const totalCost = Number(s.total_cost_usd || 0);
    const avgCost = Number(s.avg_cost_usd || 0);
    const inTok = Number(s.total_input_tokens || 0);
    const outTok = Number(s.total_output_tokens || 0);
    const avgDur = Number(s.avg_duration_seconds || 0);
    const avgSteps = Number(s.avg_steps || 0);

    const cards = [
      {
        label: "Total runs",
        value: String(totalRuns),
        sub: `${wb} white-box · ${bb} black-box`,
        accent: "text-ink",
      },
      {
        label: "Verified bugs",
        value: String(verified),
        sub: `${fixed} fixed · ${approved} approved · ${discarded} discarded`,
        accent: verified > 0 ? "text-[#F85149]" : "text-ink",
      },
      {
        label: "Total spend",
        value: formatUsd(totalCost),
        sub: `avg ${formatUsd(avgCost)} / run`,
        accent: "text-ink",
      },
      {
        label: "Token usage",
        value: formatTokens(inTok + outTok),
        sub: `${formatTokens(inTok)} in · ${formatTokens(outTok)} out`,
        accent: "text-ink",
      },
      {
        label: "Avg latency & depth",
        value: formatDuration(avgDur),
        sub: `${avgSteps.toFixed(1)} avg steps / run`,
        accent: "text-ink",
      },
    ];

    els.kpiGrid.innerHTML = cards
      .map(
        (c) => `
        <div class="kpi-card">
          <span class="kpi-label">${escapeHtml(c.label)}</span>
          <span class="kpi-value ${c.accent}">${escapeHtml(c.value)}</span>
          <span class="kpi-sub">${escapeHtml(c.sub)}</span>
        </div>`
      )
      .join("");
  }

  function renderUsageLegend() {
    if (state.usageMetric === "cost") {
      els.usageLegend.innerHTML = `
        <span class="legend-item"><span class="legend-dot" style="background:#3FB950"></span>White-Box</span>
        <span class="legend-item"><span class="legend-dot" style="background:#58A6FF"></span>Black-Box</span>
        <span class="legend-item"><span class="legend-dot" style="background:#F85149"></span>Failed / Bug</span>`;
    } else {
      els.usageLegend.innerHTML = `
        <span class="legend-item"><span class="legend-dot" style="background:#58A6FF"></span>Input</span>
        <span class="legend-item"><span class="legend-dot" style="background:#D29922"></span>Output</span>
        <span class="legend-item"><span class="legend-dot" style="background:#F85149"></span>Bug found</span>`;
    }
  }

  function renderCharts() {
    if (!state.analytics) return;
    renderUsageLegend();
    renderUsageChart(els.usageChart, state.analytics.recent_runs, {
      metric: state.usageMetric,
      selectedRunId: state.selectedRunId,
      onSelectRun: (runId) => selectRun(runId),
    });
    renderActivityChart(els.activityChart, state.analytics.daily);
    renderBreakdownPanel(els.breakdownPanel, state.analytics.summary, state.analytics.breakdowns);
  }

  function filteredRuns() {
    const q = state.search.trim().toLowerCase();
    return state.runs.filter((r) => {
      if (state.modeFilter !== "all" && r.mode !== state.modeFilter) return false;
      if (state.statusFilter !== "all" && r.status !== state.statusFilter) return false;
      if (q) {
        const hay = `${r.id} ${r.target_url || ""} ${r.goal || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }

  function renderRunList() {
    const rows = filteredRuns();
    els.listCount.textContent = `${rows.length} of ${state.runs.length} runs`;
    if (!rows.length) {
      els.runList.innerHTML = `<p class="px-4 py-10 text-center text-[12.5px] text-ink-faint">No matching runs found.</p>`;
      return;
    }

    els.runList.innerHTML = rows
      .map((r) => {
        const verified = Number(r.verified_count || 0);
        const approved = Number(r.approved_count || 0);
        const dur = formatDuration(r.duration_seconds);
        return `
          <button type="button" class="history-row" data-inspect-run="${escapeHtml(r.id)}" data-active="${r.id === state.selectedRunId}">
            <div class="flex items-center gap-1.5 flex-wrap">
              <span class="badge badge-outline">${r.mode === "whitebox" ? "WHITE-BOX" : "BLACK-BOX"}</span>
              ${badgeHtml(runBadgeMeta(r.status))}
              ${verified > 0 ? `<span class="badge badge-red">${verified} BUG${verified === 1 ? "" : "S"}</span>` : ""}
              ${approved > 0 ? `<span class="badge badge-green">APPROVED</span>` : ""}
              <span class="ml-auto font-mono text-[10.5px] text-ink-faint">${escapeHtml(formatRelative(r.created_at))}</span>
            </div>
            <p class="mt-2 font-mono text-[12px] text-ink truncate">${escapeHtml(shortUrl(r.target_url))}</p>
            ${r.goal ? `<p class="mt-0.5 text-[12px] text-ink-muted truncate">${escapeHtml(r.goal)}</p>` : ""}
            <div class="mt-1.5 flex items-center gap-3 font-mono text-[11px] text-ink-faint">
              <span>${escapeHtml(r.id)}</span>
              <span>${r.step_count ?? 0} steps</span>
              <span>${dur}</span>
              <span>${formatTokens((r.total_input_tokens || 0) + (r.total_output_tokens || 0))} tok</span>
              <span class="ml-auto text-ink-muted">${formatUsd(r.total_cost_usd)}</span>
            </div>
          </button>`;
      })
      .join("");
  }

  function inferStages(run) {
    const reached = new Set();
    if ((run.action_history && run.action_history.length > 0) || Number(run.step_count || 0) > 0) {
      reached.add("explorer");
    }
    for (const f of run.findings || []) {
      if (["repro_verified", "discarded", "investigating"].includes(f.status)) {
        reached.add("explorer");
        reached.add("reproducer");
      }
      if (["patching", "fix_verified", "approved", "rejected"].includes(f.status)) {
        ["explorer", "reproducer", "fixer"].forEach((s) => reached.add(s));
      }
      if (["fix_verified", "approved", "rejected"].includes(f.status)) {
        reached.add("verifier");
      }
      if (["approved", "rejected"].includes(f.status)) {
        reached.add("human_gate");
      }
    }
    return STAGES.map((st) => {
      let status = "pending";
      if (run.status === "awaiting_approval" && st.id === "human_gate") status = "paused";
      else if (reached.has(st.id)) status = "done";
      else if (run.mode === "blackbox" && WHITEBOX_ONLY.has(st.id)) status = "skipped";
      return `<li data-status="${status}">${st.label}</li>`;
    }).join("");
  }

  function renderTimeline(history) {
    if (!history || !history.length) {
      return `<p class="text-[12px] text-ink-faint py-2">No persisted action steps recorded for this run.</p>`;
    }
    return history
      .map((rec) => {
        const consoleErrs = rec.console_errors || [];
        const httpErrs = rec.http_errors || [];
        const hasErr = Boolean(rec.error) || consoleErrs.length > 0 || httpErrs.length > 0;
        const httpBadges = httpErrs
          .slice(0, 3)
          .map(
            (e) =>
              `<span class="badge ${Number(e.status) >= 500 ? "badge-red" : "badge-amber"}">${escapeHtml(e.status)}</span>`
          )
          .join("");
        return `
          <details class="trace-row">
            <summary>
              ${CHEVRON}
              <span class="font-mono text-[11px] text-ink-faint w-7 shrink-0">#${String(rec.step ?? 0).padStart(2, "0")}</span>
              <span class="font-mono text-[12px] ${hasErr ? "text-[#F85149]" : "text-ink"} shrink-0">${escapeHtml(rec.action || "—")}</span>
              <span class="text-[12px] text-ink-muted truncate min-w-0 flex-1">${escapeHtml(rec.target || "")}${rec.value ? ` <span class="font-mono text-ink-faint">= "${escapeHtml(rec.value)}"</span>` : ""}</span>
              <span class="flex items-center gap-1 shrink-0">
                ${consoleErrs.length ? `<span class="badge badge-red">JS ×${consoleErrs.length}</span>` : ""}
                ${httpBadges}
                ${rec.error ? '<span class="badge badge-red">ERR</span>' : ""}
              </span>
            </summary>
            <div class="px-3 pb-2.5 pt-1 pl-[42px] space-y-1.5 text-[11.5px] font-mono">
              ${rec.thought ? `<p class="font-sans text-[12px] text-ink-muted leading-snug">${escapeHtml(rec.thought)}</p>` : ""}
              ${rec.expected_outcome ? `<p class="font-sans text-[11.5px] text-ink-faint leading-snug"><span class="font-mono">expected:</span> <span class="text-ink-muted">${escapeHtml(rec.expected_outcome)}</span></p>` : ""}
              ${rec.observed_diff ? `<p class="text-ink-faint break-all">observed: <span class="text-ink-muted">${escapeHtml(rec.observed_diff)}</span></p>` : ""}
              ${rec.url_after ? `<p class="text-ink-faint break-all">url: <span class="text-ink-muted">${escapeHtml(rec.url_after)}</span></p>` : ""}
              ${rec.error ? `<p class="text-[#F85149] break-all">error: ${escapeHtml(rec.error)}</p>` : ""}
              ${consoleErrs.length ? `<pre class="code-block rounded border border-line" style="max-height:110px;white-space:pre-wrap">${escapeHtml(consoleErrs.join("\n"))}</pre>` : ""}
              ${httpErrs.length ? `<pre class="code-block rounded border border-line" style="max-height:110px;white-space:pre-wrap">${escapeHtml(httpErrs.map((e) => `${e.status} ${e.method || ""} ${e.url || ""}${e.body_snippet ? ` — ${e.body_snippet}` : ""}`).join("\n"))}</pre>` : ""}
            </div>
          </details>`;
      })
      .join("");
  }

  function renderRunDetail(run) {
    if (!run) {
      els.detailPane.innerHTML = `
        <div class="h-full flex flex-col items-center justify-center text-center px-6 py-16">
          <p class="text-[13px] text-ink-muted">Select a run to inspect</p>
          <p class="mt-1 text-[12px] text-ink-faint max-w-xs">Click any row on the left — or any bar in the usage chart — to view its step timeline, evidence screenshot, repro test, and unified diff.</p>
        </div>`;
      return;
    }

    const durSec =
      run.created_at && run.updated_at
        ? Math.max(0, (new Date(run.updated_at).getTime() - new Date(run.created_at).getTime()) / 1000)
        : 0;
    const withShot = [...(run.findings || [])].reverse().find((f) => f.evidence && f.evidence.screenshot_path);
    const createdStr = run.created_at
      ? new Date(run.created_at).toLocaleString([], {
          month: "short",
          day: "numeric",
          hour: "2-digit",
          minute: "2-digit",
          second: "2-digit",
          hour12: false,
        })
      : "";

    els.detailPane.innerHTML = `
      <div class="p-4 space-y-4">
        <!-- Run header -->
        <div class="flex items-start justify-between gap-3 flex-wrap pb-3.5 border-b border-line">
          <div class="min-w-0 space-y-1">
            <div class="flex items-center gap-2 flex-wrap">
              <span class="font-mono text-[13px] font-medium text-ink">${escapeHtml(run.id)}</span>
              <span class="badge badge-outline">${run.mode === "whitebox" ? "WHITE-BOX" : "BLACK-BOX"}</span>
              ${badgeHtml(runBadgeMeta(run.status))}
              <span class="font-mono text-[11px] text-ink-faint">${escapeHtml(createdStr)}</span>
            </div>
            <p class="font-mono text-[12px] text-ink-muted break-all">${escapeHtml(run.target_url || "")}</p>
            ${run.goal ? `<p class="text-[12.5px] text-ink">${escapeHtml(run.goal)}</p>` : ""}
          </div>
          <button type="button" id="detail-open-workspace" class="btn-secondary shrink-0">
            Open in Workspace
            <svg viewBox="0 0 16 16" class="w-3 h-3" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 3h7v7M13 3L6 10"/></svg>
          </button>
        </div>

        <!-- Run metrics strip -->
        <div class="grid grid-cols-2 sm:grid-cols-4 gap-2 font-mono">
          <div class="rounded-md border border-line bg-canvas px-3 py-2">
            <span class="block text-[10px] uppercase text-ink-faint">Steps</span>
            <span class="text-[13px] text-ink tabular-nums">${run.step_count ?? 0}</span>
          </div>
          <div class="rounded-md border border-line bg-canvas px-3 py-2">
            <span class="block text-[10px] uppercase text-ink-faint">Duration</span>
            <span class="text-[13px] text-ink tabular-nums">${formatDuration(durSec)}</span>
          </div>
          <div class="rounded-md border border-line bg-canvas px-3 py-2">
            <span class="block text-[10px] uppercase text-ink-faint">Tokens (in / out)</span>
            <span class="text-[12.5px] text-ink tabular-nums">${formatTokens(run.total_input_tokens)} / ${formatTokens(run.total_output_tokens)}</span>
          </div>
          <div class="rounded-md border border-line bg-canvas px-3 py-2">
            <span class="block text-[10px] uppercase text-ink-faint">Cost</span>
            <span class="text-[13px] text-ink tabular-nums">${formatUsd(run.total_cost_usd)}</span>
          </div>
        </div>

        <!-- Stage pipeline -->
        <ol class="pipeline" aria-label="Run stages">${inferStages(run)}</ol>

        ${
          run.error
            ? `<div class="rounded-md border border-[#6E2326] bg-[#251215] px-3 py-2.5 text-[12px] text-[#F85149] font-mono break-words">${escapeHtml(run.error)}</div>`
            : ""
        }

        ${
          withShot
            ? `<div id="detail-shot-wrap" class="rounded-lg border border-line bg-canvas overflow-hidden">
                 <div class="px-3 py-1.5 border-b border-line bg-card flex items-center justify-between">
                   <span class="section-label">Evidence screenshot</span>
                   <span class="font-mono text-[10.5px] text-ink-faint">${escapeHtml(withShot.id)}</span>
                 </div>
                 <img id="detail-shot-img" src="${findingScreenshotUrl(run.id, withShot.id)}" alt="Captured bug evidence" class="w-full max-h-[300px] object-contain object-top bg-canvas" />
               </div>`
            : ""
        }

        <!-- Findings -->
        <div class="space-y-2">
          <div class="flex items-center justify-between">
            <h3 class="pane-title">Findings (${(run.findings || []).length})</h3>
          </div>
          <div id="detail-findings-slot" class="space-y-3"></div>
        </div>

        <!-- Step timeline -->
        <div class="space-y-2 pt-2 border-t border-line">
          <div class="flex items-center justify-between">
            <h3 class="pane-title">Action timeline (${(run.action_history || []).length} steps)</h3>
            <span class="font-mono text-[10.5px] text-ink-faint">Hydrated from Postgres checkpoints</span>
          </div>
          <div class="rounded-lg border border-line bg-canvas/50 p-1.5 space-y-0.5">
            ${renderTimeline(run.action_history || [])}
          </div>
        </div>
      </div>`;

    const shotImg = els.detailPane.querySelector("#detail-shot-img");
    if (shotImg) {
      shotImg.onerror = () => {
        const wrap = els.detailPane.querySelector("#detail-shot-wrap");
        if (wrap) wrap.remove();
      };
    }

    const findingsSlot = els.detailPane.querySelector("#detail-findings-slot");
    const findings = run.findings || [];
    if (!findings.length) {
      findingsSlot.innerHTML = `<p class="text-[12px] text-ink-faint">No bugs were recorded for this run.</p>`;
    } else {
      for (const f of findings) {
        findingsSlot.appendChild(renderFindingCard(f, state.sectionOverrides));
      }
    }

    const openBtn = els.detailPane.querySelector("#detail-open-workspace");
    if (openBtn) {
      openBtn.addEventListener("click", () => onOpenRunInWorkspace && onOpenRunInWorkspace(run.id));
    }
  }

  async function selectRun(runId) {
    if (!runId) return;
    state.selectedRunId = runId;
    renderRunList();
    renderCharts();
    els.detailPane.innerHTML = `<p class="p-6 text-[12.5px] text-ink-faint">Loading run ${escapeHtml(runId)}…</p>`;
    try {
      const detail = await getRun(runId);
      if (state.selectedRunId !== runId) return;
      state.selectedRunDetail = detail;
      renderRunDetail(detail);
    } catch (err) {
      els.detailPane.innerHTML = `<p class="p-6 text-[12.5px] text-[#F85149]">Failed to load run: ${escapeHtml(err.message)}</p>`;
    }
  }

  async function refresh({ preferredRunId = null } = {}) {
    if (state.loading) return;
    state.loading = true;
    els.refreshBtn.disabled = true;
    try {
      const [analytics, runsRes] = await Promise.all([getAnalytics(state.days), listRuns(100)]);
      state.analytics = analytics;
      state.runs = runsRes.runs || [];
      renderKpis(analytics.summary);
      renderCharts();
      renderRunList();

      const nextId =
        preferredRunId ||
        (state.selectedRunId && state.runs.some((r) => r.id === state.selectedRunId)
          ? state.selectedRunId
          : state.runs[0]?.id || null);

      if (nextId) {
        await selectRun(nextId);
      } else {
        state.selectedRunId = null;
        state.selectedRunDetail = null;
        renderRunDetail(null);
      }
    } catch (err) {
      onToast && onToast(`Failed to load analytics: ${err.message}`, "error");
    } finally {
      state.loading = false;
      els.refreshBtn.disabled = false;
    }
  }

  // Wire controls
  els.backBtn.addEventListener("click", () => onBackToWorkspace && onBackToWorkspace());
  els.refreshBtn.addEventListener("click", () => refresh());

  for (const btn of els.windowBtns) {
    btn.addEventListener("click", () => {
      const days = Number(btn.dataset.analyticsDays) || 14;
      if (days === state.days) return;
      state.days = days;
      for (const b of els.windowBtns) b.setAttribute("aria-checked", String(Number(b.dataset.analyticsDays) === days));
      refresh();
    });
  }

  for (const btn of els.metricBtns) {
    btn.addEventListener("click", () => {
      const metric = btn.dataset.usageMetric || "tokens";
      if (metric === state.usageMetric) return;
      state.usageMetric = metric;
      for (const b of els.metricBtns) b.setAttribute("aria-checked", String(b.dataset.usageMetric === metric));
      renderCharts();
    });
  }

  els.searchInput.addEventListener("input", () => {
    state.search = els.searchInput.value;
    renderRunList();
  });
  els.modeSelect.addEventListener("change", () => {
    state.modeFilter = els.modeSelect.value;
    renderRunList();
  });
  els.statusSelect.addEventListener("change", () => {
    state.statusFilter = els.statusSelect.value;
    renderRunList();
  });

  els.runList.addEventListener("click", (e) => {
    const row = e.target.closest("[data-inspect-run]");
    if (!row) return;
    selectRun(row.dataset.inspectRun);
  });

  // Finding card actions inside the detail inspector
  els.detailPane.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-action]");
    if (!btn || !state.selectedRunDetail) return;
    e.preventDefault();
    e.stopPropagation();
    const f = (state.selectedRunDetail.findings || []).find((x) => x.id === btn.dataset.findingId);
    if (!f) return;
    switch (btn.dataset.action) {
      case "copy-script":
        onToast && onToast((await copyText(f.repro_script || "")) ? "Repro script copied." : "Copy failed.");
        break;
      case "download-script":
        downloadText(`chaosqa_repro_${f.id}.py`, f.repro_script || "");
        break;
      case "copy-diff":
        onToast && onToast((await copyText(f.patch_diff || "")) ? "Diff copied." : "Copy failed.");
        break;
      case "download-patch":
        downloadText(`chaosqa_fix_${f.id}.patch`, f.patch_diff || "");
        break;
      case "show-shot": {
        const img = els.detailPane.querySelector("#detail-shot-img");
        if (img) {
          img.src = findingScreenshotUrl(state.selectedRunDetail.id, f.id);
          img.scrollIntoView({ behavior: "smooth", block: "center" });
        }
        break;
      }
      default:
        break;
    }
  });

  return {
    open(preferredRunId = null) {
      els.view.classList.remove("hidden");
      refresh({ preferredRunId });
    },
    close() {
      els.view.classList.add("hidden");
    },
    isOpen() {
      return !els.view.classList.contains("hidden");
    },
    refresh,
  };
}
