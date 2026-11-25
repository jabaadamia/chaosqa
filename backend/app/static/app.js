// ChaosQA dashboard controller: command bar, SSE stream, trace, findings, HITL gate, analytics view.
import { createAnalyticsController } from "./analytics.js";
import {
  createRun,
  findingScreenshotUrl,
  getHealth,
  getRun,
  openRunStream,
  stopRun,
  submitDecision,
} from "./api.js";
import { isVerified, renderFindingCard } from "./findings.js";
import {
  CHEVRON,
  applyBadge,
  copyText,
  downloadText,
  escapeHtml,
  formatTime,
  formatUsd,
  runBadgeMeta,
} from "./ui.js";

const STAGES = ["explorer", "reproducer", "fixer", "verifier", "human_gate"];
const WHITEBOX_ONLY = new Set(["fixer", "verifier", "human_gate"]);
const TERMINAL = new Set(["completed", "failed", "cancelled"]);
const DEFAULT_MAX_STEPS = 12;

const $ = (id) => document.getElementById(id);
const els = {
  workspaceView: $("workspace-view"),
  analyticsLivePill: $("analytics-live-pill"),
  form: $("run-form"),
  healthDot: $("health-dot"),
  healthModel: $("health-model"),
  brandHomeLinks: document.querySelectorAll("[data-brand-home]"),
  presetBtns: document.querySelectorAll("[data-preset]"),
  presetHint: $("preset-hint"),
  runIdLabel: $("run-id-label"),
  url: $("target-url"),
  goal: $("goal-input"),
  goalChips: $("goal-chips"),
  customGoalChips: $("custom-goal-chips"),
  runBtn: $("run-btn"),
  stopBtn: $("stop-btn"),
  telemetry: $("telemetry"),
  runStatus: $("run-status"),
  historyBtn: $("history-btn"),
  browserUrl: $("browser-url"),
  browserFrame: $("browser-frame"),
  browserEmpty: $("browser-empty"),
  liveIndicator: $("live-indicator"),
  liveLabel: $("live-label"),
  frameStep: $("frame-step"),
  pipeline: $("pipeline"),
  traceList: $("trace-list"),
  traceEmpty: $("trace-empty"),
  traceCount: $("trace-count"),
  findingsList: $("findings-list"),
  findingsEmpty: $("findings-empty"),
  findingsSummary: $("findings-summary"),
  gateBar: $("gate-bar"),
  gateTitle: $("gate-title"),
  gateError: $("gate-error"),
  approveBtn: $("approve-btn"),
  rejectBtn: $("reject-btn"),
  toast: $("toast"),
};

const state = {
  preset: "demo",
  health: null,
  runId: null,
  mode: "whitebox",
  status: "idle",
  step: 0,
  maxSteps: DEFAULT_MAX_STEPS,
  cost: 0,
  es: null,
  streamTerminal: false,
  seenSeqs: new Set(),
  traceCount: 0,
  findings: new Map(),
  sectionOverrides: new Map(),
  stagesReached: new Set(),
  activeStage: null,
  interrupt: null,
  deciding: false,
  historyRuns: [],
};

// ───────────────────────── Toast ─────────────────────────
let toastTimer = null;
function toast(message, tone = "neutral") {
  els.toast.textContent = message;
  els.toast.style.borderColor = tone === "error" ? "#6E2326" : tone === "success" ? "#1E4D2B" : "";
  els.toast.style.color = tone === "error" ? "#F85149" : tone === "success" ? "#3FB950" : "";
  els.toast.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => els.toast.classList.add("hidden"), 3200);
}

// ───────────────────────── Health ─────────────────────────
async function pollHealth() {
  try {
    const h = await getHealth();
    state.health = h;
    const ok = h.status === "ok";
    els.healthDot.style.background = ok ? "#3FB950" : "#D29922";
    els.healthModel.textContent = h.llm_model || "unknown model";
    const title = ok
      ? `Backend healthy · Postgres ${h.postgres} · demo_target ${h.demo_target}`
      : `Degraded · Postgres ${h.postgres} · demo_target ${h.demo_target}`;
    els.healthDot.title = title;
    els.healthModel.title = `${h.llm_provider || "llm"} · ${h.llm_model || "unknown"}`;
    if (state.preset === "demo" && !state.runId && h.demo_target_url) {
      els.url.value = h.demo_target_url;
    }
  } catch {
    els.healthDot.style.background = "#F85149";
    els.healthModel.textContent = "backend unreachable";
  }
}

// ───────────────────────── Preset ─────────────────────────
function demoUrl() {
  return state.health?.demo_target_url || "http://127.0.0.1:8081";
}

function setPreset(preset, { keepUrl = false } = {}) {
  state.preset = preset;
  for (const btn of els.presetBtns) btn.setAttribute("aria-checked", String(btn.dataset.preset === preset));
  const demo = preset === "demo";
  els.goalChips.classList.toggle("hidden", !demo);
  els.goalChips.classList.toggle("flex", demo);
  if (els.customGoalChips) {
    els.customGoalChips.classList.toggle("hidden", demo);
    els.customGoalChips.classList.toggle("flex", !demo);
  }
  els.url.readOnly = demo;
  els.url.classList.toggle("text-ink-muted", demo);
  els.presetHint.textContent = demo
    ? "Bundled storefront · patches 1 verified bug in an isolated git worktree"
    : "Any reachable URL · explore, reproduce and verify RED — no code changes";
  if (!keepUrl) {
    if (demo) {
      els.url.value = demoUrl();
    } else if (els.url.value === demoUrl()) {
      els.url.value = "";
      els.url.focus();
    }
  }
}

// ───────────────────────── Telemetry & controls ─────────────────────────
function renderTelemetry() {
  els.telemetry.textContent = `Step ${state.step}/${state.maxSteps} · ${formatUsd(state.cost)}`;
  applyBadge(els.runStatus, runBadgeMeta(state.status));
  const active = state.status === "running" || state.status === "starting";
  els.stopBtn.disabled = !(active || state.status === "awaiting_approval");
  els.runBtn.disabled = active || state.status === "awaiting_approval";
  els.runIdLabel.classList.toggle("hidden", !state.runId);
  els.runIdLabel.textContent = state.runId ? `· ${state.runId}` : "";

  let live = "idle";
  if (active) live = "live";
  else if (state.status === "awaiting_approval") live = "paused";
  els.liveIndicator.dataset.state = live;
  els.liveLabel.textContent = live.toUpperCase();
  if (els.analyticsLivePill) {
    const showPill = active || state.status === "awaiting_approval";
    els.analyticsLivePill.classList.toggle("hidden", !showPill);
    els.analyticsLivePill.textContent =
      state.status === "awaiting_approval" ? "APPROVAL NEEDED" : `LIVE · STEP ${state.step}/${state.maxSteps}`;
  }
  renderPipeline();
}

function renderPipeline() {
  const running = state.status === "running" || state.status === "starting";
  const paused = state.status === "awaiting_approval";
  for (const li of els.pipeline.querySelectorAll("li")) {
    const stage = li.dataset.stage;
    let status = "pending";
    if (paused && stage === "human_gate") status = "paused";
    else if (running && stage === state.activeStage) status = "active";
    else if (state.stagesReached.has(stage)) status = "done";
    else if (state.mode === "blackbox" && WHITEBOX_ONLY.has(stage)) status = "skipped";
    li.dataset.status = status;
  }
}

// ───────────────────────── Browser frame ─────────────────────────
function showFrame(src, { url, step } = {}) {
  els.browserFrame.onerror = () => {
    els.browserFrame.classList.add("hidden");
    els.browserEmpty.classList.remove("hidden");
  };
  els.browserFrame.src = src;
  els.browserFrame.classList.remove("hidden");
  els.browserEmpty.classList.add("hidden");
  if (url) els.browserUrl.textContent = url;
  els.frameStep.textContent = step !== undefined && step !== null ? `#${String(step).padStart(2, "0")}` : "";
}

function resetFrame() {
  els.browserFrame.removeAttribute("src");
  els.browserFrame.classList.add("hidden");
  els.browserEmpty.classList.remove("hidden");
  els.browserUrl.textContent = "about:blank";
  els.frameStep.textContent = "";
}

// ───────────────────────── Trace ─────────────────────────
function httpBadges(httpErrors) {
  return (httpErrors || [])
    .slice(0, 3)
    .map((e) => `<span class="badge ${Number(e.status) >= 500 ? "badge-red" : "badge-amber"}">${escapeHtml(e.status)}</span>`)
    .join("");
}

function kv(label, value, mono = true) {
  if (value === null || value === undefined || value === "") return "";
  return `<div class="grid grid-cols-[72px_1fr] gap-2"><dt class="text-ink-faint">${label}</dt><dd class="${mono ? "font-mono text-[11.5px]" : ""} text-ink-muted break-all">${escapeHtml(value)}</dd></div>`;
}

function clearHydratedTrace() {
  const hydrated = els.traceList.querySelectorAll('.trace-row[data-hydrated="true"]');
  if (!hydrated.length) return;
  hydrated.forEach((n) => n.remove());
  state.traceCount = els.traceList.querySelectorAll(".trace-row").length;
  els.traceCount.textContent = `${state.traceCount} event${state.traceCount === 1 ? "" : "s"}`;
}

function appendTraceRow(evt, { hydrated = false } = {}) {
  if (!hydrated) clearHydratedTrace();
  const p = evt.payload || {};
  const isError = evt.type === "error";
  const consoleErrors = p.console_errors || [];
  const httpErrors = p.http_errors || [];
  const row = document.createElement("details");
  row.className = "trace-row";
  if (hydrated) row.dataset.hydrated = "true";
  const stepNum = isError ? "ERR" : `#${String(p.step ?? 0).padStart(2, "0")}`;
  const node = isError ? "system" : p.node || "agent";
  const action = isError ? "error" : p.action || "—";
  const target = isError ? p.message : p.target || "";
  const actionColor = isError || p.error ? "text-[#F85149]" : action === "flag_bug" ? "text-[#D29922]" : "text-ink";

  row.innerHTML = `
    <summary>
      ${CHEVRON}
      <span class="font-mono text-[11px] text-ink-faint w-8 shrink-0">${stepNum}</span>
      <span class="node-tag">${escapeHtml(node)}</span>
      <span class="font-mono text-[12px] ${actionColor} shrink-0">${escapeHtml(action)}</span>
      <span class="text-[12.5px] text-ink-muted truncate min-w-0 flex-1">${escapeHtml(target)}${p.value ? ` <span class="font-mono text-ink-faint">= "${escapeHtml(p.value)}"</span>` : ""}</span>
      <span class="flex items-center gap-1 shrink-0">
        ${consoleErrors.length ? `<span class="badge badge-red">JS ×${consoleErrors.length}</span>` : ""}
        ${httpBadges(httpErrors)}
        ${p.error ? '<span class="badge badge-red">FAILED</span>' : ""}
      </span>
      <span class="font-mono text-[10.5px] text-ink-faint shrink-0 w-14 text-right">${formatTime(evt.timestamp)}</span>
    </summary>
    <div class="px-3 pb-3 pt-1 pl-[52px] space-y-2.5 text-[12px]">
      ${p.thought ? `<p class="text-[12.5px] leading-relaxed text-ink">${escapeHtml(p.thought)}</p>` : ""}
      <dl class="space-y-1">
        ${kv("action", isError ? null : p.action)}
        ${kv("target", isError ? p.message : p.target)}
        ${kv("value", p.value)}
        ${kv("expected", p.expected_outcome, false)}
        ${kv("observed", p.observed_diff)}
        ${kv("url", p.url)}
        ${kv("cost", p.cost_usd !== undefined ? formatUsd(p.cost_usd) : null)}
        ${kv("error", p.error)}
      </dl>
      ${
        consoleErrors.length
          ? `<div><p class="section-label mb-1">Console errors</p><pre class="code-block rounded border border-line" style="max-height:140px;white-space:pre-wrap">${escapeHtml(consoleErrors.join("\n"))}</pre></div>`
          : ""
      }
      ${
        httpErrors.length
          ? `<div><p class="section-label mb-1">HTTP errors</p><ul class="space-y-1">${httpErrors
              .map(
                (e) =>
                  `<li class="flex gap-2 items-start">${httpBadges([e])}<span class="font-mono text-[11.5px] text-ink-muted break-all">${escapeHtml(e.url || "")}${e.body_snippet ? `<span class="block text-ink-faint">${escapeHtml(e.body_snippet)}</span>` : ""}</span></li>`
              )
              .join("")}</ul></div>`
          : ""
      }
    </div>`;

  const nearBottom =
    els.traceList.scrollHeight - els.traceList.scrollTop - els.traceList.clientHeight < 60;
  els.traceEmpty.classList.add("hidden");
  els.traceList.appendChild(row);
  state.traceCount += 1;
  els.traceCount.textContent = `${state.traceCount} event${state.traceCount === 1 ? "" : "s"}`;
  if (nearBottom) els.traceList.scrollTop = els.traceList.scrollHeight;
}

function resetTrace(emptyText) {
  els.traceList.querySelectorAll(".trace-row").forEach((n) => n.remove());
  state.traceCount = 0;
  els.traceCount.textContent = "0 events";
  els.traceEmpty.textContent = emptyText || "Agent steps appear here as the explorer acts on the page.";
  els.traceEmpty.classList.remove("hidden");
}

// ───────────────────────── Findings & gate ─────────────────────────
function upsertFinding(f) {
  if (!f || !f.id) return;
  const prev = state.findings.get(f.id) || {};
  state.findings.set(f.id, { ...prev, ...f });
}

function renderFindings() {
  const list = [...state.findings.values()].reverse();
  els.findingsList.querySelectorAll(".finding-card").forEach((n) => n.remove());
  els.findingsEmpty.classList.toggle("hidden", list.length > 0);
  for (const f of list) els.findingsList.appendChild(renderFindingCard(f, state.sectionOverrides));
  const verified = list.filter(isVerified).length;
  els.findingsSummary.textContent = `${verified} verified · ${list.length} total`;
  renderGate();
}

function pendingGateFinding() {
  if (state.status !== "awaiting_approval") return null;
  if (state.interrupt?.finding_id) {
    return state.findings.get(state.interrupt.finding_id) || { id: state.interrupt.finding_id, title: state.interrupt.title };
  }
  return [...state.findings.values()].reverse().find((f) => f.status === "fix_verified") || null;
}

function renderGate() {
  const f = pendingGateFinding();
  els.gateBar.classList.toggle("hidden", !f);
  if (!f) return;
  els.gateTitle.textContent = f.title || f.id;
  els.approveBtn.disabled = state.deciding;
  els.rejectBtn.disabled = state.deciding;
  els.approveBtn.textContent = state.deciding === "approve" ? "Approving…" : "Approve Patch";
  els.rejectBtn.textContent = state.deciding === "reject" ? "Rejecting…" : "Reject";
}

async function decide(decision) {
  const f = pendingGateFinding();
  if (!f || !state.runId || state.deciding) return;
  state.deciding = decision;
  els.gateError.classList.add("hidden");
  renderGate();
  const runId = state.runId;
  try {
    const res = await submitDecision(runId, f.id, decision);
    if (state.runId !== runId) return;
    upsertFinding({ id: f.id, status: res.finding_status });
    state.status = res.run_status || "completed";
    state.interrupt = null;
    state.stagesReached.add("human_gate");
    toast(decision === "approve" ? "Patch approved and saved." : "Patch rejected; worktree cleaned up.", decision === "approve" ? "success" : "neutral");
    await syncRunFromRest(runId);
  } catch (err) {
    els.gateError.textContent = err.message;
    els.gateError.classList.remove("hidden");
  } finally {
    state.deciding = false;
    renderTelemetry();
    renderFindings();
  }
}

// ───────────────────────── SSE ─────────────────────────
function closeStream() {
  if (state.es) {
    state.es.close();
    state.es = null;
  }
}

function connectStream(runId) {
  closeStream();
  state.streamTerminal = false;
  state.es = openRunStream(
    runId,
    (evt) => {
      if (state.runId !== runId) return;
      handleEvent(evt);
    },
    (_evt, es) => {
      // EventSource auto-reconnects (server replays from seq 0; we dedupe). Stop when nothing more can arrive.
      if (state.runId !== runId) return es.close();
      if (state.streamTerminal || TERMINAL.has(state.status) || state.status === "awaiting_approval") {
        es.close();
        if (state.es === es) state.es = null;
      }
    }
  );
}

function handleEvent(evt) {
  if (evt.seq !== null) {
    const key = `${evt.type}:${evt.seq}`;
    if (state.seenSeqs.has(key)) return;
    state.seenSeqs.add(key);
  }
  const p = evt.payload || {};

  switch (evt.type) {
    case "step": {
      if (typeof p.step === "number") state.step = p.step;
      if (typeof p.max_steps === "number") state.maxSteps = p.max_steps;
      if (typeof p.cost_usd === "number") state.cost = p.cost_usd;
      if (p.node) {
        state.activeStage = p.node;
        state.stagesReached.add(p.node);
      }
      if (!TERMINAL.has(state.status) && state.status !== "awaiting_approval") state.status = "running";
      appendTraceRow(evt);
      renderTelemetry();
      break;
    }
    case "screenshot": {
      if (p.image_b64) showFrame(`data:image/jpeg;base64,${p.image_b64}`, { url: p.url, step: p.step });
      break;
    }
    case "finding": {
      upsertFinding(p);
      renderFindings();
      break;
    }
    case "interrupt": {
      state.interrupt = p;
      state.status = "awaiting_approval";
      state.activeStage = "human_gate";
      state.stagesReached.add("verifier");
      if (p.finding_id) {
        const patch = { id: p.finding_id };
        if (p.patch_diff) patch.patch_diff = p.patch_diff;
        if (p.verify_output) patch.verify_output = p.verify_output;
        if (!state.findings.has(p.finding_id)) Object.assign(patch, { title: p.title, summary: p.summary, status: "fix_verified" });
        upsertFinding(patch);
      }
      renderTelemetry();
      renderFindings();
      break;
    }
    case "error": {
      appendTraceRow(evt);
      toast(p.message || "Agent error", "error");
      break;
    }
    case "done": {
      state.streamTerminal = true;
      state.status = p.status || "completed";
      if (typeof p.step_count === "number") state.step = p.step_count;
      if (typeof p.total_cost_usd === "number") state.cost = p.total_cost_usd;
      if (state.status !== "awaiting_approval") state.interrupt = null;
      closeStream();
      renderTelemetry();
      renderFindings();
      const runId = state.runId;
      syncRunFromRest(runId).catch(() => {});
      if (analytics.isOpen()) analytics.refresh();
      break;
    }
    default:
      break;
  }
}

// ───────────────────────── Run lifecycle ─────────────────────────
function resetRunView({ traceEmptyText } = {}) {
  closeStream();
  state.seenSeqs = new Set();
  state.findings = new Map();
  state.sectionOverrides = new Map();
  state.stagesReached = new Set();
  state.activeStage = null;
  state.interrupt = null;
  state.deciding = false;
  state.step = 0;
  state.maxSteps = DEFAULT_MAX_STEPS;
  state.cost = 0;
  els.gateError.classList.add("hidden");
  resetTrace(traceEmptyText);
  resetFrame();
  renderFindings();
  renderTelemetry();
}

/** Pull authoritative run + findings from Postgres (used on load, after done, after decisions). */
async function syncRunFromRest(runId) {
  if (!runId) return null;
  const run = await getRun(runId);
  if (state.runId !== runId) return null;
  state.mode = run.mode || state.mode;
  state.status = run.status || state.status;
  if (typeof run.step_count === "number") state.step = Math.max(state.step, run.step_count);
  if (typeof run.total_cost_usd === "number") state.cost = run.total_cost_usd;
  for (const f of run.findings || []) {
    upsertFinding(f);
    if (f.status === "patching" || f.status === "fix_verified") ["explorer", "reproducer", "fixer"].forEach((s) => state.stagesReached.add(s));
    if (f.status === "fix_verified") state.stagesReached.add("verifier");
    if (f.status === "approved" || f.status === "rejected") STAGES.forEach((s) => state.stagesReached.add(s));
    if (f.status === "repro_verified" || f.status === "discarded") ["explorer", "reproducer"].forEach((s) => state.stagesReached.add(s));
  }
  if (state.status === "awaiting_approval" && !state.interrupt) {
    const pending = [...state.findings.values()].reverse().find((f) => f.status === "fix_verified");
    if (pending) state.interrupt = { finding_id: pending.id, title: pending.title };
  }
  if (state.status !== "awaiting_approval") state.interrupt = null;
  if (state.traceCount === 0) {
    for (const rec of run.action_history || []) {
      state.stagesReached.add("explorer");
      appendTraceRow(
        {
          type: "step",
          payload: {
            node: "explorer",
            step: rec.step,
            thought: rec.thought,
            expected_outcome: rec.expected_outcome,
            observed_diff: rec.observed_diff,
            action: rec.action,
            target: rec.target,
            value: rec.value,
            url: rec.url_after,
            error: rec.error,
            console_errors: rec.console_errors || [],
            http_errors: rec.http_errors || [],
          },
        },
        { hydrated: true }
      );
    }
    if (run.error) {
      appendTraceRow(
        { type: "error", payload: { message: run.error } },
        { hydrated: true }
      );
    }
  }
  renderTelemetry();
  renderFindings();
  return run;
}

async function startRun(event) {
  event.preventDefault();
  const targetUrl = els.url.value.trim();
  if (!/^https?:\/\//i.test(targetUrl)) {
    toast("Target URL must start with http:// or https://", "error");
    els.url.focus();
    return;
  }
  const mode = state.preset === "demo" ? "whitebox" : "blackbox";
  const payload = { target_url: targetUrl, goal: els.goal.value.trim(), mode };

  state.runId = null;
  state.mode = mode;
  state.status = "starting";
  resetRunView();
  state.status = "starting";
  renderTelemetry();
  els.browserUrl.textContent = targetUrl;

  try {
    const res = await createRun(payload);
    state.runId = res.run_id;
    state.status = res.status || "running";
    history.replaceState(null, "", `#run=${encodeURIComponent(res.run_id)}`);
    renderTelemetry();
    connectStream(res.run_id);
  } catch (err) {
    state.status = "idle";
    renderTelemetry();
    toast(`Could not start run: ${err.message}`, "error");
  }
}

async function stopCurrentRun() {
  if (!state.runId) return;
  els.stopBtn.disabled = true;
  try {
    const res = await stopRun(state.runId);
    if (res.cancelled) {
      state.status = "cancelled";
      state.interrupt = null;
      toast("Run cancelled.");
    } else {
      state.status = res.status || state.status;
    }
  } catch (err) {
    toast(`Stop failed: ${err.message}`, "error");
  } finally {
    renderTelemetry();
    renderFindings();
  }
}

async function loadRun(runId) {
  state.runId = runId;
  resetRunView({
    traceEmptyText: "No actions were recorded for this run.",
  });
  history.replaceState(null, "", `#run=${encodeURIComponent(runId)}`);
  try {
    const run = await syncRunFromRest(runId);
    if (!run) return;
    setPreset(run.mode === "whitebox" ? "demo" : "custom", { keepUrl: true });
    els.url.value = run.target_url || "";
    els.goal.value = run.goal || "";
    els.browserUrl.textContent = run.target_url || "about:blank";

    // Screenshot fallback: most recent finding with persisted evidence.
    const withShot = [...state.findings.values()].reverse().find((f) => f.evidence && f.evidence.screenshot_path);
    if (withShot) showFrame(findingScreenshotUrl(runId, withShot.id), { url: run.target_url });

    connectStream(runId);
  } catch (err) {
    toast(`Could not load run: ${err.message}`, "error");
    state.runId = null;
    state.status = "idle";
    renderTelemetry();
  }
}

// ───────────────────────── View navigation (Workspace <-> Analytics) ─────────────────────────
function showWorkspace({ pushUrl = true } = {}) {
  analytics.close();
  els.workspaceView.classList.remove("hidden");
  if (pushUrl && (location.pathname === "/analytics" || location.pathname === "/history")) {
    const hash = state.runId ? `#run=${encodeURIComponent(state.runId)}` : "";
    history.pushState(null, "", `/${hash}`);
  }
}

function resetToCleanDashboard() {
  state.runId = null;
  state.status = "idle";
  state.mode = "whitebox";
  els.goal.value = "";
  setPreset("demo");
  resetRunView();
  showWorkspace({ pushUrl: false });
  if (location.pathname !== "/" || location.hash) {
    history.pushState(null, "", "/");
  }
}

function showAnalytics({ pushUrl = true, preferredRunId = null } = {}) {
  els.workspaceView.classList.add("hidden");
  analytics.open(preferredRunId || state.runId);
  if (pushUrl && location.pathname !== "/analytics") {
    history.pushState(null, "", "/analytics");
  }
}

const analytics = createAnalyticsController({
  onBackToWorkspace: () => showWorkspace(),
  onOpenRunInWorkspace: (runId) => {
    showWorkspace();
    loadRun(runId);
  },
  onToast: toast,
});

// ───────────────────────── Wiring ─────────────────────────
els.form.addEventListener("submit", startRun);
els.stopBtn.addEventListener("click", stopCurrentRun);
els.approveBtn.addEventListener("click", () => decide("approve"));
els.rejectBtn.addEventListener("click", () => decide("reject"));

for (const btn of els.presetBtns) {
  btn.addEventListener("click", () => {
    if (btn.dataset.preset !== state.preset) setPreset(btn.dataset.preset);
  });
}

for (const container of [els.goalChips, els.customGoalChips]) {
  if (!container) continue;
  container.addEventListener("click", (e) => {
    const chip = e.target.closest("[data-goal]");
    if (!chip) return;
    els.goal.value = chip.dataset.goal;
    els.goal.focus();
  });
}

els.historyBtn.addEventListener("click", () => showAnalytics());
els.analyticsLivePill.addEventListener("click", () => showWorkspace());
for (const link of els.brandHomeLinks) {
  link.addEventListener("click", (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
    e.preventDefault();
    resetToCleanDashboard();
  });
}
window.addEventListener("popstate", () => {
  if (location.pathname === "/analytics" || location.pathname === "/history") {
    showAnalytics({ pushUrl: false });
  } else {
    showWorkspace({ pushUrl: false });
  }
});

// Finding card actions (buttons live inside <summary>, so suppress the toggle).
els.findingsList.addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-action]");
  if (!btn) return;
  e.preventDefault();
  e.stopPropagation();
  const f = state.findings.get(btn.dataset.findingId);
  if (!f) return;
  switch (btn.dataset.action) {
    case "copy-script":
      toast((await copyText(f.repro_script || "")) ? "Repro script copied." : "Copy failed.");
      break;
    case "download-script":
      downloadText(`chaosqa_repro_${f.id}.py`, f.repro_script || "");
      break;
    case "copy-diff":
      toast((await copyText(f.patch_diff || "")) ? "Diff copied." : "Copy failed.");
      break;
    case "download-patch":
      downloadText(`chaosqa_fix_${f.id}.patch`, f.patch_diff || "");
      break;
    case "show-shot":
      showFrame(findingScreenshotUrl(state.runId, f.id), { url: els.browserUrl.textContent });
      break;
    default:
      break;
  }
});

// Remember user-toggled collapsible sections across re-renders (record clicks only, not programmatic opens).
els.findingsList.addEventListener("click", (e) => {
  if (e.target.closest("[data-action]")) return;
  const summary = e.target.closest("summary");
  const d = summary && summary.parentElement;
  if (!(d instanceof HTMLDetailsElement) || !d.dataset.section) return;
  state.sectionOverrides.set(`${d.dataset.findingId}:${d.dataset.section}`, !d.open);
});

// ───────────────────────── Boot ─────────────────────────
setPreset("demo");
renderTelemetry();
renderFindings();
pollHealth();
setInterval(pollHealth, 10000);

const hashRun = new URLSearchParams(location.hash.slice(1)).get("run");
if (location.pathname === "/analytics" || location.pathname === "/history" || location.hash === "#analytics") {
  showAnalytics({ pushUrl: false, preferredRunId: hashRun });
} else if (hashRun) {
  loadRun(hashRun);
}
