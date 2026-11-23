// Thin fetch wrappers for the ChaosQA REST + SSE contract (docs/spec.md §6).

async function request(path, options = {}) {
  const res = await fetch(path, {
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  });
  const text = await res.text();
  let data = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { detail: text };
    }
  }
  if (!res.ok) {
    const detail = data && data.detail;
    const message =
      typeof detail === "string"
        ? detail
        : Array.isArray(detail)
          ? detail.map((d) => d.msg || JSON.stringify(d)).join("; ")
          : `Request failed (${res.status})`;
    const err = new Error(message);
    err.status = res.status;
    err.body = data;
    throw err;
  }
  return data;
}

/** /health returns 503 with a JSON body when degraded — surface the body either way. */
export async function getHealth() {
  const res = await fetch("/health", { cache: "no-store" });
  const body = await res.json().catch(() => null);
  if (!body) throw new Error(`Health check failed (${res.status})`);
  return body;
}

export function createRun(payload) {
  return request("/api/runs", { method: "POST", body: JSON.stringify(payload) });
}

export function listRuns(limit = 50) {
  return request(`/api/runs?limit=${limit}`);
}

export function getAnalytics(days = 14) {
  return request(`/api/analytics?days=${days}`);
}

export function getRun(runId) {
  return request(`/api/runs/${encodeURIComponent(runId)}`);
}

export function stopRun(runId) {
  return request(`/api/runs/${encodeURIComponent(runId)}/stop`, { method: "POST" });
}

export function submitDecision(runId, findingId, decision) {
  return request(`/api/runs/${encodeURIComponent(runId)}/decision`, {
    method: "POST",
    body: JSON.stringify({ finding_id: findingId, decision }),
  });
}

export function findingScreenshotUrl(runId, findingId) {
  return `/api/runs/${encodeURIComponent(runId)}/findings/${encodeURIComponent(findingId)}/screenshot`;
}

export const STREAM_EVENT_TYPES = ["step", "screenshot", "finding", "interrupt", "done", "error"];

/**
 * Open the run's SSE stream. Each event's data is JSON `{ seq, type, payload, timestamp }`.
 * The server replays buffered events from seq 0, so callers must de-duplicate by seq.
 */
export function openRunStream(runId, onEvent, onError) {
  const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/stream`);
  for (const type of STREAM_EVENT_TYPES) {
    es.addEventListener(type, (evt) => {
      let parsed;
      try {
        parsed = JSON.parse(evt.data);
      } catch {
        return;
      }
      onEvent({
        seq: typeof parsed.seq === "number" ? parsed.seq : null,
        type: parsed.type || type,
        payload: parsed.payload || {},
        timestamp: parsed.timestamp || null,
      });
    });
  }
  es.onerror = (evt) => onError && onError(evt, es);
  return es;
}
