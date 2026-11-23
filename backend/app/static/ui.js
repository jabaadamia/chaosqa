// Shared rendering helpers: escaping, status semantics, formatting.

export function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** Finding status -> badge label + semantic tone. */
export const FINDING_STATUS = {
  investigating: { label: "INVESTIGATING", tone: "amber", running: true },
  discarded: { label: "DISCARDED", tone: "neutral" },
  repro_verified: { label: "REPRO_VERIFIED · RED", tone: "red" },
  patching: { label: "PATCHING", tone: "amber", running: true },
  fix_verified: { label: "FIX_VERIFIED · GREEN", tone: "green" },
  approved: { label: "APPROVED", tone: "green" },
  rejected: { label: "REJECTED", tone: "neutral" },
};

/** Run status -> badge label + tone. */
export const RUN_STATUS = {
  idle: { label: "IDLE", tone: "neutral" },
  starting: { label: "STARTING", tone: "amber", running: true },
  running: { label: "RUNNING", tone: "amber", running: true },
  awaiting_approval: { label: "AWAITING APPROVAL", tone: "amber" },
  completed: { label: "COMPLETED", tone: "green" },
  failed: { label: "FAILED", tone: "red" },
  cancelled: { label: "CANCELLED", tone: "neutral" },
};

export function badgeHtml(meta, extraClass = "") {
  const tone = meta?.tone || "neutral";
  const running = meta?.running ? " badge-running" : "";
  return `<span class="badge badge-${tone}${running} ${extraClass}">${escapeHtml(meta?.label || "UNKNOWN")}</span>`;
}

export function findingBadge(status) {
  return badgeHtml(FINDING_STATUS[status] || { label: String(status || "unknown").toUpperCase(), tone: "neutral" });
}

export function runBadgeMeta(status) {
  return RUN_STATUS[status] || { label: String(status || "unknown").toUpperCase(), tone: "neutral" };
}

export function applyBadge(el, meta) {
  el.className = `badge badge-${meta.tone}${meta.running ? " badge-running" : ""}`;
  el.textContent = meta.label;
}

export function formatUsd(value) {
  const n = Number(value);
  return `$${(Number.isFinite(n) ? n : 0).toFixed(4)}`;
}

export function formatTokens(value) {
  const n = Number(value) || 0;
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(Math.round(n));
}

export function formatDuration(seconds) {
  const s = Math.max(0, Math.round(Number(seconds) || 0));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  const rem = s % 60;
  if (m < 60) return rem ? `${m}m ${rem}s` : `${m}m`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

export function formatTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
}

export function formatRelative(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const diff = (Date.now() - d.getTime()) / 1000;
  if (diff < 60) return "just now";
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  return d.toLocaleDateString([], { month: "short", day: "numeric" }) + " " +
    d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
}

export function shortUrl(url) {
  try {
    const u = new URL(url);
    return `${u.host}${u.pathname === "/" ? "" : u.pathname}`;
  } catch {
    return String(url || "");
  }
}

export const CHEVRON = `<svg class="chev w-3 h-3" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 4l4 4-4 4"/></svg>`;

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  }
}

export function downloadText(filename, text, mime = "text/x-python") {
  const blob = new Blob([text], { type: `${mime};charset=utf-8` });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
