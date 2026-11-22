// Unified diff parser + renderer (git-style output from the Fixer's worktree).
import { escapeHtml } from "./ui.js";

const HUNK_RE = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$/;

/** Parse a unified diff into typed rows with old/new line numbers. */
export function parseUnifiedDiff(text) {
  const rows = [];
  if (!text) return rows;
  let oldLn = 0;
  let newLn = 0;
  let inHunk = false;

  for (const line of text.replace(/\r\n/g, "\n").split("\n")) {
    if (line.startsWith("diff --git ")) {
      inHunk = false;
      const m = line.match(/^diff --git a\/(.+?) b\/(.+)$/);
      rows.push({ type: "file", text: m ? m[2] : line.slice(11) });
      continue;
    }
    const hunk = line.match(HUNK_RE);
    if (hunk) {
      inHunk = true;
      oldLn = Number(hunk[1]);
      newLn = Number(hunk[3]);
      rows.push({ type: "hunk", text: line });
      continue;
    }
    if (!inHunk) {
      if (line.startsWith("--- ") || line.startsWith("+++ ")) {
        // Fall back to a file header when the diff has no `diff --git` preamble.
        if (line.startsWith("+++ ") && !rows.some((r) => r.type === "file")) {
          rows.push({ type: "file", text: line.slice(4).replace(/^b\//, "") });
        }
        continue;
      }
      if (line.trim()) rows.push({ type: "meta", text: line });
      continue;
    }
    if (line.startsWith("+")) {
      rows.push({ type: "add", oldLn: "", newLn: newLn++, sign: "+", text: line.slice(1) });
    } else if (line.startsWith("-")) {
      rows.push({ type: "del", oldLn: oldLn++, newLn: "", sign: "-", text: line.slice(1) });
    } else if (line.startsWith("\\")) {
      rows.push({ type: "meta", text: line });
    } else if (line === "" ) {
      // Trailing newline at the end of the diff — ignore.
      continue;
    } else {
      rows.push({ type: "ctx", oldLn: oldLn++, newLn: newLn++, sign: " ", text: line.slice(1) });
    }
  }
  return rows;
}

export function diffStats(rows) {
  let added = 0;
  let removed = 0;
  const files = new Set();
  for (const r of rows) {
    if (r.type === "add") added += 1;
    else if (r.type === "del") removed += 1;
    else if (r.type === "file") files.add(r.text);
  }
  return { added, removed, files: files.size };
}

/** Render rows to an HTML string (a scrollable monospace table). */
export function renderDiff(text) {
  const rows = parseUnifiedDiff(text);
  if (!rows.length) {
    return `<div class="diff"><p class="px-3 py-3 text-ink-faint">Empty diff.</p></div>`;
  }
  const body = rows
    .map((r) => {
      if (r.type === "file") {
        return `<tr class="file"><td colspan="4">${escapeHtml(r.text)}</td></tr>`;
      }
      if (r.type === "hunk" || r.type === "meta") {
        return `<tr class="${r.type}"><td class="ln"></td><td class="ln"></td><td colspan="2">${escapeHtml(r.text)}</td></tr>`;
      }
      return `<tr class="${r.type}"><td class="ln">${r.oldLn}</td><td class="ln">${r.newLn}</td><td class="sign">${r.sign}</td><td class="code">${escapeHtml(r.text) || " "}</td></tr>`;
    })
    .join("");
  return `<div class="diff scroll-thin"><table>${body}</table></div>`;
}
