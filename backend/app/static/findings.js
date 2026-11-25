// Finding card rendering (status, evidence, repro script, logs, diff).
import { renderDiff, parseUnifiedDiff, diffStats } from "./diff.js";
import { CHEVRON, escapeHtml, findingBadge, FINDING_STATUS } from "./ui.js";

const VERIFIED_STATUSES = new Set(["repro_verified", "patching", "fix_verified", "approved", "rejected"]);

export function isVerified(finding) {
  return VERIFIED_STATUSES.has(finding.status);
}

/** Default open state for collapsible sections (user toggles override via `overrides`). */
function isOpen(overrides, finding, section) {
  const key = `${finding.id}:${section}`;
  if (overrides.has(key)) return overrides.get(key);
  if (section === "script") return finding.status === "repro_verified" || finding.status === "fix_verified";
  if (section === "diff") return finding.status === "fix_verified" || finding.status === "approved";
  return false;
}

function evidenceHtml(finding) {
  const ev = finding.evidence && typeof finding.evidence === "object" ? finding.evidence : {};
  const consoleErrors = Array.isArray(ev.console_errors) ? ev.console_errors : [];
  const httpErrors = Array.isArray(ev.http_errors) ? ev.http_errors : [];
  if (!consoleErrors.length && !httpErrors.length && !ev.screenshot_path) return "";

  const http = httpErrors
    .slice(0, 4)
    .map(
      (e) => `
      <li class="flex items-start gap-2">
        <span class="badge ${Number(e.status) >= 500 ? "badge-red" : "badge-amber"}">${escapeHtml(e.status)}</span>
        <span class="font-mono text-[11.5px] text-ink-muted break-all">${escapeHtml(e.method ? `${e.method} ` : "")}${escapeHtml(e.url || "")}</span>
      </li>`
    )
    .join("");
  const cons = consoleErrors
    .slice(0, 4)
    .map(
      (msg) => `
      <li class="flex items-start gap-2">
        <span class="badge badge-red">JS</span>
        <span class="font-mono text-[11.5px] text-ink-muted break-all">${escapeHtml(msg)}</span>
      </li>`
    )
    .join("");
  const shot = ev.screenshot_path
    ? `<button type="button" class="btn-xs mt-2" data-action="show-shot" data-finding-id="${escapeHtml(finding.id)}">
         <svg viewBox="0 0 16 16" class="w-3 h-3" fill="none" stroke="currentColor" stroke-width="1.5" aria-hidden="true"><rect x="2" y="3.5" width="12" height="9" rx="1.5"/><circle cx="8" cy="8" r="2"/></svg>
         Show evidence in viewport
       </button>`
    : "";
  return `
    <div class="mt-3">
      ${http || cons ? `<ul class="space-y-1.5">${http}${cons}</ul>` : ""}
      ${shot}
    </div>`;
}

function scriptSection(finding, overrides) {
  if (!finding.repro_script) return "";
  const lines = finding.repro_script.split("\n").length;
  return `
    <details class="collapsible" data-section="script" data-finding-id="${escapeHtml(finding.id)}" ${isOpen(overrides, finding, "script") ? "open" : ""}>
      <summary class="section-head">
        <span class="flex items-center gap-2">${CHEVRON}<span class="section-label">Playwright repro</span><span class="font-mono text-[11px] text-ink-faint">test_repro.py · ${lines} lines</span></span>
        <span class="flex items-center gap-1.5">
          <button type="button" class="btn-xs" data-action="copy-script" data-finding-id="${escapeHtml(finding.id)}">Copy</button>
          <button type="button" class="btn-xs" data-action="download-script" data-finding-id="${escapeHtml(finding.id)}">Download .py</button>
        </span>
      </summary>
      <pre class="code-block scroll-thin">${escapeHtml(finding.repro_script)}</pre>
    </details>`;
}

function logsSection(finding, overrides) {
  if (!finding.repro_output && !finding.verify_output) return "";
  const red = finding.repro_output
    ? `<div class="px-3 pt-2 pb-1 flex items-center gap-2 border-t border-line"><span class="badge badge-red">RED</span><span class="text-[11.5px] text-ink-faint">Repro against original target</span></div>
       <pre class="code-block scroll-thin" style="max-height:220px">${escapeHtml(finding.repro_output)}</pre>`
    : "";
  const green = finding.verify_output
    ? `<div class="px-3 pt-2 pb-1 flex items-center gap-2 border-t border-line"><span class="badge badge-green">GREEN</span><span class="text-[11.5px] text-ink-faint">Repro + existing pytest suite in worktree</span></div>
       <pre class="code-block scroll-thin" style="max-height:220px">${escapeHtml(finding.verify_output)}</pre>`
    : "";
  return `
    <details class="collapsible" data-section="logs" data-finding-id="${escapeHtml(finding.id)}" ${isOpen(overrides, finding, "logs") ? "open" : ""}>
      <summary class="section-head">
        <span class="flex items-center gap-2">${CHEVRON}<span class="section-label">Verification logs</span></span>
        <span class="flex items-center gap-1.5">
          ${finding.repro_output ? '<span class="badge badge-outline">RED</span>' : ""}
          ${finding.verify_output ? '<span class="badge badge-outline">GREEN</span>' : ""}
        </span>
      </summary>
      ${red}${green}
    </details>`;
}

function diffSection(finding, overrides) {
  if (!finding.patch_diff) return "";
  const stats = diffStats(parseUnifiedDiff(finding.patch_diff));
  return `
    <details class="collapsible" data-section="diff" data-finding-id="${escapeHtml(finding.id)}" ${isOpen(overrides, finding, "diff") ? "open" : ""}>
      <summary class="section-head">
        <span class="flex items-center gap-2">${CHEVRON}<span class="section-label">Patch diff</span>
          <span class="font-mono text-[11px]"><span class="text-[#3FB950]">+${stats.added}</span> <span class="text-[#F85149]">−${stats.removed}</span> <span class="text-ink-faint">· ${stats.files} file${stats.files === 1 ? "" : "s"}</span></span>
        </span>
        <span class="flex items-center gap-1.5">
          <button type="button" class="btn-xs" data-action="copy-diff" data-finding-id="${escapeHtml(finding.id)}">Copy</button>
          <button type="button" class="btn-xs" data-action="download-patch" data-finding-id="${escapeHtml(finding.id)}">Download .patch</button>
        </span>
      </summary>
      ${renderDiff(finding.patch_diff)}
    </details>`;
}

function proofStripHtml(finding) {
  if (!isVerified(finding)) return "";
  const fixed = finding.status === "fix_verified" || finding.status === "approved";
  const hasPatch = Boolean(finding.patch_diff);
  const stats = hasPatch ? diffStats(parseUnifiedDiff(finding.patch_diff)) : null;
  const verifyOut = String(finding.verify_output || "");
  const pytestGreen = fixed && verifyOut.includes("EXISTING PYTEST SUITE: GREEN");

  const pills = [
    '<span class="inline-flex items-center gap-1 font-mono text-[10.5px] text-[#F85149]"><span class="status-dot" style="width:5px;height:5px;background:#F85149"></span>Repro RED</span>',
  ];
  if (stats) {
    pills.push(
      `<span class="font-mono text-[10.5px] text-ink-muted">Patch <span class="text-[#3FB950]">+${stats.added}</span>/<span class="text-[#F85149]">−${stats.removed}</span></span>`
    );
  }
  if (fixed) {
    pills.push(
      '<span class="inline-flex items-center gap-1 font-mono text-[10.5px] text-[#3FB950]"><span class="status-dot" style="width:5px;height:5px;background:#3FB950"></span>Repro GREEN</span>'
    );
  }
  if (pytestGreen) {
    pills.push(
      '<span class="inline-flex items-center gap-1 font-mono text-[10.5px] text-[#3FB950]"><span class="status-dot" style="width:5px;height:5px;background:#3FB950"></span>Pytest GREEN</span>'
    );
  }

  return `<div class="mt-2.5 flex flex-wrap items-center gap-x-2 gap-y-1 rounded-md border border-line bg-canvas/70 px-2.5 py-1.5">${pills.join('<span class="text-ink-faint text-[10px]">→</span>')}</div>`;
}

export function renderFindingCard(finding, overrides) {
  const tone = (FINDING_STATUS[finding.status] || {}).tone || "neutral";
  const severity = String(finding.severity || "").toLowerCase();
  const sevDot = severity === "high" ? "#F85149" : severity === "medium" ? "#D29922" : "#8B949E";
  const ev = finding.evidence && typeof finding.evidence === "object" ? finding.evidence : {};
  const triggerLabel =
    ev.trigger === "page_load"
      ? "page load"
      : ev.trigger === "interaction"
        ? "interaction"
        : "";
  const article = document.createElement("article");
  article.className = "finding-card";
  article.dataset.tone = tone;
  article.dataset.findingId = finding.id;
  article.innerHTML = `
    <div class="p-3.5">
      <div class="flex items-center gap-1.5 flex-wrap">
        ${findingBadge(finding.status)}
        ${severity ? `<span class="badge badge-outline"><span class="status-dot" style="width:6px;height:6px;background:${sevDot}"></span>${escapeHtml(severity)}</span>` : ""}
        ${finding.category ? `<span class="badge badge-outline">${escapeHtml(finding.category)}</span>` : ""}
        ${triggerLabel ? `<span class="badge badge-outline">${escapeHtml(triggerLabel)}</span>` : ""}
        <span class="ml-auto font-mono text-[10.5px] text-ink-faint">${escapeHtml(finding.id)}</span>
      </div>
      <h3 class="mt-2.5 text-[14px] font-medium leading-snug text-ink">${escapeHtml(finding.title || "Untitled finding")}</h3>
      ${finding.summary ? `<p class="mt-1.5 text-[12.5px] leading-relaxed text-ink-muted">${escapeHtml(finding.summary)}</p>` : ""}
      ${proofStripHtml(finding)}
      ${evidenceHtml(finding)}
    </div>
    ${scriptSection(finding, overrides)}
    ${logsSection(finding, overrides)}
    ${diffSection(finding, overrides)}
  `;
  return article;
}
