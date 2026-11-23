// Pure-SVG dark-theme charts for ChaosQA Analytics (zero external chart libs).
import { escapeHtml, formatDuration, formatTokens, formatUsd, shortUrl } from "./ui.js";

const GRID_COLOR = "#1E242E";
const AXIS_COLOR = "#6E7681";

function niceMax(value, minFloor = 1) {
  const v = Number(value) || 0;
  if (v <= 0) return minFloor;
  const exp = Math.floor(Math.log10(v));
  const pow = 10 ** exp;
  const frac = v / pow;
  const nice = frac <= 1 ? 1 : frac <= 2 ? 2 : frac <= 5 ? 5 : 10;
  return nice * pow;
}

function shortDate(isoDate) {
  if (!isoDate) return "";
  const parts = String(isoDate).split("-");
  if (parts.length !== 3) return isoDate;
  const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  return `${months[Number(parts[1]) - 1] || parts[1]} ${Number(parts[2])}`;
}

/**
 * Chart 1: Per-run Usage & Spend (recent 20 runs, toggleable between Cost USD and Input/Output Tokens).
 * Clicking any bar emits onSelectRun(runId).
 */
export function renderUsageChart(container, recentRuns, { metric = "tokens", selectedRunId = null, onSelectRun } = {}) {
  const runs = Array.isArray(recentRuns) ? recentRuns : [];
  if (!runs.length) {
    container.innerHTML = `<div class="chart-empty">No run telemetry recorded yet.</div>`;
    return;
  }

  const W = 560;
  const H = 190;
  const pad = { top: 14, right: 12, bottom: 26, left: 52 };
  const plotW = W - pad.left - pad.right;
  const plotH = H - pad.top - pad.bottom;

  const isCost = metric === "cost";
  const values = runs.map((r) =>
    isCost ? Number(r.cost_usd || 0) : Number(r.input_tokens || 0) + Number(r.output_tokens || 0)
  );
  const rawMax = Math.max(...values, 0);
  const maxY = isCost ? Math.max(niceMax(rawMax, 0.01), 0.005) : Math.max(niceMax(rawMax, 1000), 1000);

  const ticks = 4;
  let gridSvg = "";
  for (let i = 0; i <= ticks; i++) {
    const val = (maxY / ticks) * i;
    const y = pad.top + plotH - (plotH * i) / ticks;
    const label = isCost ? `$${val.toFixed(val < 0.05 ? 3 : 2)}` : formatTokens(val);
    gridSvg += `
      <line x1="${pad.left}" y1="${y.toFixed(1)}" x2="${W - pad.right}" y2="${y.toFixed(1)}" stroke="${GRID_COLOR}" stroke-width="1" />
      <text x="${pad.left - 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" fill="${AXIS_COLOR}" font-size="10" font-family="JetBrains Mono, ui-monospace, monospace">${escapeHtml(label)}</text>
    `;
  }

  const slotW = plotW / Math.max(runs.length, 1);
  const barW = Math.min(22, Math.max(6, slotW * 0.62));

  let barsSvg = "";
  runs.forEach((r, idx) => {
    const cx = pad.left + idx * slotW + slotW / 2;
    const x = cx - barW / 2;
    const isSelected = r.id === selectedRunId;
    const inTok = Number(r.input_tokens || 0);
    const outTok = Number(r.output_tokens || 0);
    const cost = Number(r.cost_usd || 0);

    const tip = [
      `${r.id} (${r.mode === "whitebox" ? "White-Box" : "Black-Box"} · ${r.status})`,
      shortUrl(r.target_url),
      `Cost: ${formatUsd(cost)} · Tokens: ${formatTokens(inTok)} in / ${formatTokens(outTok)} out`,
      `Steps: ${r.step_count} · Duration: ${formatDuration(r.duration_seconds)} · Verified bugs: ${r.verified_count}`,
    ].join("\n");

    let rectHtml = "";
    if (isCost) {
      const h = Math.max(cost > 0 ? 2 : 1, (cost / maxY) * plotH);
      const y = pad.top + plotH - h;
      const fill = r.status === "failed" ? "#F85149" : r.mode === "whitebox" ? "#3FB950" : "#58A6FF";
      rectHtml = `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${barW.toFixed(1)}" height="${h.toFixed(1)}" rx="2" fill="${fill}" fill-opacity="${isSelected ? "1" : "0.78"}" />`;
    } else {
      const total = inTok + outTok;
      const totalH = Math.max(total > 0 ? 2 : 1, (total / maxY) * plotH);
      const inH = total > 0 ? (inTok / total) * totalH : 0;
      const outH = totalH - inH;
      const yOut = pad.top + plotH - totalH;
      const yIn = pad.top + plotH - inH;
      rectHtml = `
        <rect x="${x.toFixed(1)}" y="${yIn.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(0, inH).toFixed(1)}" rx="1.5" fill="#58A6FF" fill-opacity="${isSelected ? "0.95" : "0.72"}" />
        <rect x="${x.toFixed(1)}" y="${yOut.toFixed(1)}" width="${barW.toFixed(1)}" height="${Math.max(0, outH).toFixed(1)}" rx="1.5" fill="#D29922" fill-opacity="${isSelected ? "1" : "0.82"}" />
      `;
    }

    const highlight = isSelected
      ? `<rect x="${(x - 2).toFixed(1)}" y="${pad.top}" width="${(barW + 4).toFixed(1)}" height="${plotH}" rx="3" fill="none" stroke="#F0F3F6" stroke-width="1" stroke-dasharray="2 2" opacity="0.65" />`
      : "";

    const bugDot =
      Number(r.verified_count) > 0
        ? `<circle cx="${cx.toFixed(1)}" cy="${(pad.top + 4).toFixed(1)}" r="2.5" fill="#F85149" />`
        : "";

    const showLabel = runs.length <= 10 || idx === 0 || idx === runs.length - 1 || idx % Math.ceil(runs.length / 6) === 0;
    const xLabel = showLabel
      ? `<text x="${cx.toFixed(1)}" y="${H - 7}" text-anchor="middle" fill="${AXIS_COLOR}" font-size="9.5" font-family="JetBrains Mono, ui-monospace, monospace">#${idx + 1}</text>`
      : "";

    barsSvg += `
      <g class="chart-bar" data-run-id="${escapeHtml(r.id)}" style="cursor:pointer">
        <title>${escapeHtml(tip)}</title>
        <rect x="${(cx - slotW / 2).toFixed(1)}" y="${pad.top}" width="${slotW.toFixed(1)}" height="${plotH}" fill="transparent" />
        ${highlight}
        ${rectHtml}
        ${bugDot}
        ${xLabel}
      </g>`;
  });

  container.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" class="w-full h-[190px] block" role="img" aria-label="Usage across recent runs">
      ${gridSvg}
      ${barsSvg}
    </svg>`;

  if (onSelectRun) {
    container.querySelectorAll("[data-run-id]").forEach((g) => {
      g.addEventListener("click", () => onSelectRun(g.getAttribute("data-run-id")));
    });
  }
}

/**
 * Chart 2: Daily Runs (White-Box vs Black-Box stacked bars) + Verified Bugs indicator.
 */
export function renderActivityChart(container, dailyRows) {
  const days = Array.isArray(dailyRows) ? dailyRows : [];
  if (!days.length) {
    container.innerHTML = `<div class="chart-empty">No daily run activity in selected window.</div>`;
    return;
  }

  const W = 560;
  const H = 190;
  const pad = { top: 14, right: 12, bottom: 26, left: 36 };
  const plotW = W - pad.left - pad.right;
  const plotH = H - pad.top - pad.bottom;

  const maxRuns = Math.max(niceMax(Math.max(...days.map((d) => Number(d.total_runs || 0)), 1), 4), 4);
  const ticks = 4;
  let gridSvg = "";
  for (let i = 0; i <= ticks; i++) {
    const val = (maxRuns / ticks) * i;
    const y = pad.top + plotH - (plotH * i) / ticks;
    gridSvg += `
      <line x1="${pad.left}" y1="${y.toFixed(1)}" x2="${W - pad.right}" y2="${y.toFixed(1)}" stroke="${GRID_COLOR}" stroke-width="1" />
      <text x="${pad.left - 8}" y="${(y + 3.5).toFixed(1)}" text-anchor="end" fill="${AXIS_COLOR}" font-size="10" font-family="JetBrains Mono, ui-monospace, monospace">${Math.round(val)}</text>
    `;
  }

  const slotW = plotW / Math.max(days.length, 1);
  const barW = Math.min(34, Math.max(10, slotW * 0.48));
  const bugPoints = [];

  let barsSvg = "";
  days.forEach((d, idx) => {
    const cx = pad.left + idx * slotW + slotW / 2;
    const wb = Number(d.whitebox_runs || 0);
    const bb = Number(d.blackbox_runs || 0);
    const total = wb + bb;
    const bugs = Number(d.verified_bugs || 0);

    const wbH = (wb / maxRuns) * plotH;
    const bbH = (bb / maxRuns) * plotH;
    const x = cx - barW / 2;
    const yWb = pad.top + plotH - wbH;
    const yBb = yWb - bbH;

    const bugY = pad.top + plotH - (Math.min(bugs, maxRuns) / maxRuns) * plotH;
    bugPoints.push(`${cx.toFixed(1)},${bugY.toFixed(1)}`);

    const tip = `${d.date}\nRuns: ${total} (${wb} White-Box · ${bb} Black-Box)\nVerified bugs: ${bugs}\nSpend: ${formatUsd(d.total_cost_usd)} · Tokens: ${formatTokens(d.total_tokens)}`;

    const showLabel = days.length <= 7 || idx === 0 || idx === days.length - 1 || idx % Math.ceil(days.length / 5) === 0;
    barsSvg += `
      <g>
        <title>${escapeHtml(tip)}</title>
        ${wb > 0 ? `<rect x="${x.toFixed(1)}" y="${yWb.toFixed(1)}" width="${barW.toFixed(1)}" height="${wbH.toFixed(1)}" rx="2" fill="#3FB950" fill-opacity="0.78" />` : ""}
        ${bb > 0 ? `<rect x="${x.toFixed(1)}" y="${yBb.toFixed(1)}" width="${barW.toFixed(1)}" height="${bbH.toFixed(1)}" rx="2" fill="#58A6FF" fill-opacity="0.75" />` : ""}
        <circle cx="${cx.toFixed(1)}" cy="${bugY.toFixed(1)}" r="3.2" fill="#090B0E" stroke="#F85149" stroke-width="1.8" />
        ${showLabel ? `<text x="${cx.toFixed(1)}" y="${H - 7}" text-anchor="middle" fill="${AXIS_COLOR}" font-size="9.5" font-family="JetBrains Mono, ui-monospace, monospace">${escapeHtml(shortDate(d.date))}</text>` : ""}
      </g>`;
  });

  const bugLine =
    bugPoints.length > 1
      ? `<polyline fill="none" stroke="#F85149" stroke-width="1.5" stroke-dasharray="3 2" points="${bugPoints.join(" ")}" />`
      : "";

  container.innerHTML = `
    <svg viewBox="0 0 ${W} ${H}" class="w-full h-[190px] block" role="img" aria-label="Daily runs and verified bugs">
      ${gridSvg}
      ${bugLine}
      ${barsSvg}
    </svg>`;
}

const TONE_COLOR = {
  http_500: "#F85149",
  console_error: "#D29922",
  logic_bug: "#58A6FF",
  ui_crash: "#F85149",
  completed: "#3FB950",
  awaiting_approval: "#D29922",
  running: "#D29922",
  failed: "#F85149",
  cancelled: "#8B949E",
  high: "#F85149",
  medium: "#D29922",
  low: "#8B949E",
};

/**
 * Chart 3: Proportional breakdown bars (Run Status + Verified Bug Categories + Funnel).
 */
export function renderBreakdownPanel(container, summary, breakdowns) {
  const categories = breakdowns?.by_category || [];
  const statuses = breakdowns?.by_status || [];
  const totalRuns = Math.max(Number(summary?.total_runs || 0), 1);
  const totalVerified = Math.max(
    categories.reduce((acc, c) => acc + Number(c.count || 0), 0),
    1
  );

  const barRows = (items, denom, emptyMsg) => {
    if (!items.length) return `<p class="text-[12px] text-ink-faint">${emptyMsg}</p>`;
    return items
      .slice(0, 5)
      .map((item) => {
        const count = Number(item.count || 0);
        const pct = Math.round((count / denom) * 100);
        const color = TONE_COLOR[item.label] || "#8B949E";
        return `
          <div class="space-y-1">
            <div class="flex items-center justify-between text-[11.5px]">
              <span class="font-mono text-ink-muted">${escapeHtml(item.label)}</span>
              <span class="font-mono text-ink tabular-nums">${count} <span class="text-ink-faint">(${pct}%)</span></span>
            </div>
            <div class="h-1.5 rounded-full bg-canvas overflow-hidden">
              <div class="h-full rounded-full" style="width:${Math.max(pct, 3)}%;background:${color}"></div>
            </div>
          </div>`;
      })
      .join("");
  };

  const totalF = Number(summary?.total_findings || 0);
  const verF = Number(summary?.verified_findings || 0);
  const fixF = Number(summary?.fixed_findings || 0);
  const appF = Number(summary?.approved_findings || 0);

  container.innerHTML = `
    <div class="space-y-4">
      <div>
        <p class="section-label mb-2">Bug categories (verified)</p>
        <div class="space-y-2">${barRows(categories, totalVerified, "No verified bugs yet.")}</div>
      </div>
      <div class="pt-3 border-t border-line">
        <p class="section-label mb-2">Run outcomes</p>
        <div class="space-y-2">${barRows(statuses, totalRuns, "No runs yet.")}</div>
      </div>
      <div class="pt-3 border-t border-line">
        <p class="section-label mb-2">Verification funnel</p>
        <div class="grid grid-cols-4 gap-1.5 font-mono text-center">
          <div class="rounded border border-line bg-canvas py-1.5 px-1">
            <span class="block text-[13px] text-ink tabular-nums">${totalF}</span>
            <span class="block text-[9.5px] text-ink-faint">TOTAL</span>
          </div>
          <div class="rounded border border-[#6E2326] bg-[#251215] py-1.5 px-1">
            <span class="block text-[13px] text-[#F85149] tabular-nums">${verF}</span>
            <span class="block text-[9.5px] text-[#F85149]/80">RED</span>
          </div>
          <div class="rounded border border-[#1E4D2B] bg-[#0F2417] py-1.5 px-1">
            <span class="block text-[13px] text-[#3FB950] tabular-nums">${fixF}</span>
            <span class="block text-[9.5px] text-[#3FB950]/80">GREEN</span>
          </div>
          <div class="rounded border border-[#1E4D2B] bg-[#0F2417] py-1.5 px-1">
            <span class="block text-[13px] text-[#3FB950] tabular-nums">${appF}</span>
            <span class="block text-[9.5px] text-[#3FB950]/80">APPROVED</span>
          </div>
        </div>
      </div>
    </div>`;
}
