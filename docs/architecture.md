# System Architecture — ChaosQA

## 1. High-Level Topology (Single Container, Zero Nested Docker)
```text
┌─────────────────────────────────────────────────────────────────────────┐
│  Azure Container Apps (2 vCPU, 4 GiB, min-replicas=0, max-replicas=1)   │
│  OR Local Docker Compose                                                │
│                                                                         │
│  ┌──────────────────────────┐     ┌──────────────────────────────────┐  │
│  │ FastAPI + Static UI      │────▶│ LangGraph 1.2 StateGraph         │  │
│  │ (Public HTTPS -> :8080)  │◀────│ + AsyncPostgresSaver checkpointer│  │
│  │  - /, /analytics         │     └──────────┬─────────────┬─────────┘  │
│  │  - /api/runs & SSE       │                │             │            │
│  │  - demo_target (127.0.0.1│                ▼             ▼            │
│  │    :8081, loopback-only) │     ┌─────────────────┐ ┌──────────────┐  │
│  └──────────────────────────┘     │ Playwright      │ │ git worktree │  │
│                                   │ Chromium Driver │ │ + Subprocess │  │
│                                   │ (smart ARIA +   │ │ (Port 809x)  │  │
│                                   │  layout checks) │ │              │  │
│                                   └─────────────────┘ └──────────────┘  │
└──────────────────────────────────────────────┬──────────────────────────┘
                                               │
                         ┌─────────────────────┴─────────────────────┐
                         ▼                                           ▼
            Azure AI Foundry (httpx)                       PostgreSQL 16 (Neon / Local)
            GPT-6 Luna (gpt-6-luna)                        - LangGraph checkpoints
            ($0.10 in / $0.50 out per 1M)                  - runs & findings tables
```

## 2. LangGraph State Schema (`backend/app/agent/state.py`)
```python
class ActionRecord(TypedDict):
    step: int
    action: str          # click | dblclick | fill | press | select | scroll | resize | navigate | done
    target: str          # role locator, label, viewport preset, or URL
    value: str | None
    url_after: str
    error: str | None    # summarized locator or execution error fed back to explorer
    console_errors: list[str]
    http_errors: list[dict]  # {"status": int, "method": str, "url": str, "body_snippet": str}
    thought: NotRequired[str]
    expected_outcome: NotRequired[str]
    observed_diff: NotRequired[str]

class Finding(TypedDict):
    id: str
    title: str
    severity: str        # high | medium | low
    category: str        # http_500 | console_error | logic_bug | ui_crash
    summary: str
    evidence: dict       # console_errors, http_errors, screenshot_path (never raw base64 in state)
    repro_script: str | None
    repro_output: str | None
    status: str          # investigating | discarded | repro_verified | patching | fix_verified | approved | rejected
    patch_diff: str | None
    verify_output: str | None

class AgentState(TypedDict):
    run_id: str
    mode: Literal["blackbox", "whitebox"]
    target_url: str
    repo_path: str | None
    goal: str
    stop_on_first_bug: bool
    step_count: int
    max_steps: int
    total_input_tokens: int
    total_output_tokens: int
    total_cost_usd: float
    max_cost_usd: float
    visited_urls: list[str]
    action_history: list[ActionRecord]
    baseline_error_signatures: NotRequired[list[str]]
    suspected_bug: dict | None
    findings: list[Finding]
    active_finding_id: str | None
    repro_attempts: int
    repro_feedback: str | None
    patch_attempts: int
    patch_feedback: str | None
    worktree_path: str | None
    human_decision: Literal["approve", "reject"] | None
    error: str | None
```

## 3. Graph Topology & Conditional Edges (`backend/app/agent/graph.py`)
1. **`explorer` node (`nodes/explorer.py`):**
   - On Step 0, loads `target_url`, captures an initial viewport screenshot, records any initial page-load error signatures into `baseline_error_signatures` (separating `page load` vs. `interaction` triggers), and checks for immediate severe load defects.
   - On each step, composes a smart-budgeted accessibility snapshot (`compose_smart_aria_snapshot`, max 4,000 chars + visible interactive control summary) along with current URL, viewport size, deterministic layout anomalies (`_collect_layout_anomalies`: horizontal overflow > 8px, off-screen clipped controls, overlapping interactive buttons), same-site console/HTTP errors, and summaries of already-verified `findings` (deduplication).
   - Calls GPT-6 Luna (`LLMClient`, `max_completion_tokens=2048`, `reasoning_effort="low"`) returning JSON: `{ thought, expected_outcome, action, role, name, value, suspect_bug? }`, where `action` is one of `click | dblclick | fill | press | select | scroll | resize | navigate | done`.
   - Executes the action in Playwright (`playwright.async_api`) with resilient locator fallback (`textbox` ↔ `spinbutton`/`searchbox` → `get_by_label(name)`), computes a deterministic `observed_diff` (ARIA delta, URL transition, same-site network status, layout anomaly diff), records `ActionRecord`, and emits SSE `screenshot` + `step` events.
   - **Routing after `explorer`:**
     - If `suspected_bug` is flagged OR severe unverified error detected (first-party HTTP 5xx, uncaught `pageerror`, or layout overflow defect) → route to `reproducer`.
     - If `step_count >= max_steps` or `total_cost_usd >= max_cost_usd` or LLM returns `action="done"` → `END`.
     - Else → loop back to `explorer`.

2. **`reproducer` node (`nodes/reproducer.py`):**
   - Distills `action_history`, `suspected_bug` evidence, and any `repro_feedback` into a standalone `pytest` + **`playwright.sync_api`** script reading `BASE_URL = os.environ.get("TARGET_URL", "<target_url>")`, launching Chromium with `--disable-dev-shm-usage`, and setting `page.set_default_timeout(8000)`.
   - Runs a 1ms static linter (`_validate_repro_script`) before subprocess execution to catch common flaky/broken patterns (e.g., asserting `resp.ok` on intentionally invalid inputs, invalid CSS ARIA tags like `.locator("definition")`).
   - Script MUST assert the *expected* healthy behavior (e.g., `assert not console_errors`, `assert response.status < 500`, `assert total >= 0`, or mobile `scrollWidth <= innerWidth + 8`), so that when the bug exists, the test **FAILS (RED)**.
   - If `target_url` targets the managed `demo_target` (`127.0.0.1:8081`), automatically calls `POST /reset` right before running the script so server-side SQLite state is clean (without hardcoding `/reset` into the generated script).
   - Executes script via subprocess (`pytest <tmp_test.py> --tb=short`) with `TARGET_URL=<target_url>` and a 45s timeout (`runner.py`).
   - **Verification:**
     - Exit code != 0 AND failure is a bug assertion failure (not a syntax/import/locator error) → mark `REPRO_VERIFIED`, persist finding + evidence screenshot path to Postgres, reset `repro_attempts` / `repro_feedback` (and clear `active_finding_id` in Black-Box runs so subsequent findings get distinct IDs).
     - If syntax/import/locator error OR `passed_no_bug` and `repro_attempts < MAX_REPRO_ATTEMPTS` → store feedback in `repro_feedback` and retry `reproducer`.
     - Otherwise → mark `DISCARDED` and return to `explorer` (if steps remain).
   - **Routing after `reproducer`:**
     - If `REPRO_VERIFIED` and `mode == "whitebox"` → route to `fixer` (single-bug White-Box path).
     - Else if `REPRO_VERIFIED` and `stop_on_first_bug` → `END`.
     - Else if `step_count < max_steps` and `total_cost_usd < max_cost_usd` → return to `explorer`.
     - Else → `END`.

3. **`fixer` node (`nodes/fixer.py`, White-Box only):**
   - Discovers relevant backend (`.py`) and frontend (`.js`) source files from `repo_path` using traceback/route hints + regex search, plus any `patch_feedback`.
   - Prompts GPT-6 Luna (`max_completion_tokens=4096`) for targeted search-and-replace edit blocks (including full-stack frontend UI error recovery when backend starts returning HTTP 4xx, and clean-worktree search anchors on retries).
   - Creates a clean `git worktree` under `/tmp/chaosqa_wt_<run_id>` from `repo_path` (`agent/worktree.py`), applies edits, and captures `git diff`. If edits fail to apply and `patch_attempts < MAX_PATCH_ATTEMPTS`, records `patch_feedback` and retries.
   - Routes to `verifier`.

4. **`verifier` node (`nodes/verifier.py`, White-Box only):**
   - Boots the patched app from `worktree_path` on a dynamically allocated free localhost port (`127.0.0.1:<port>`) with an isolated SQLite DB (`DEMO_TARGET_DB_PATH=/tmp/chaosqa_wt_<run_id>.db`), waits for `/health`.
   - Runs the exact generated Playwright repro script pointed at `http://127.0.0.1:<port>` (via `TARGET_URL` env var).
   - Runs the target repo's existing `pytest` suite inside `worktree_path`.
   - Tears down the subprocess and temporary DB cleanly in a `finally` block.
   - **Routing after `verifier`:**
     - If repro test passes (**GREEN**) AND existing tests pass → mark `FIX_VERIFIED` and route to `human_gate`.
     - Else if `patch_attempts < MAX_PATCH_ATTEMPTS` → store test failure output in `patch_feedback` and route back to `fixer`.
     - Else → clean up worktree, keep finding as `REPRO_VERIFIED`, route to `END`.

5. **`human_gate` node (`nodes/human_gate.py`):**
   - Calls `decision = interrupt({"finding_id": ..., "diff": ..., "verify_output": ...})`.
   - LangGraph checkpoints state to Postgres and suspends.
   - When UI calls `POST /api/runs/{run_id}/decision`, backend resumes graph with `Command(resume=decision)`.
   - If `"approve"`: persists approved patch record in Postgres, marks finding `APPROVED`, cleans up `worktree_path`, routes to `END`.
   - If `"reject"`: marks finding `REJECTED`, cleans up `worktree_path`, routes to `END`.

## 4. Crucial Implementation & Deployment Details
- **Azure Container Apps Single-Replica Configuration:** Deployed with `--cpu 2.0 --memory 4.0Gi --min-replicas 0 --max-replicas 1 --target-port 8080 --ingress external` so background agent tasks and in-memory SSE buffers stay pinned to one replica while scaling to zero when idle.
- **Envoy-Safe SSE Streaming & Replay:** `RunEventBus` (`agent/events.py`) buffers each active run's events in memory so late subscribers replay from index 0; `EventSourceResponse` sends `ping=15` and `Cache-Control: no-cache`, `X-Accel-Buffering: no` headers to prevent Azure Container Apps ingress buffering or idle disconnects.
- **Target Git Repo Isolation:** On container startup, copies `demo_target/` into `/tmp/demo_target_repo` and initializes a standalone git repository (`git init && git add . && git commit`) so `git worktree` operates cleanly without touching `/app`.
- **Process Management & SQLite Isolation:** Starts the live baseline `demo_target` server on `127.0.0.1:8081` (loopback-only, not publicly exposed) with `DEMO_TARGET_DB_PATH=/tmp/demo_target_live.db`. Patched worktree verifiers always use an isolated `DEMO_TARGET_DB_PATH=/tmp/chaosqa_wt_<run_id>.db`.
- **Playwright Async/Sync Split:** `backend/app/browser/driver.py` uses `playwright.async_api` inside FastAPI's event loop, while generated repro scripts executed in isolated subprocesses by `runner.py` use `playwright.sync_api` (eliminating `pytest-asyncio` boilerplate).
- **Lightweight Checkpoints & Ephemeral Evidence Storage:** Never stores raw base64 screenshots inside `AgentState`. Live frames stream over SSE (`quality=60`); bug evidence screenshots save as JPEG (`quality=75`) under `/tmp/chaosqa_artifacts/<run_id>/` and only their path string is stored in `findings.evidence`. *(Note: `/tmp` is ephemeral across container restarts/scale-to-zero; V2 moves evidence screenshots to Postgres or Azure Blob Storage.)*
- **LLM Client, Retries & Guardrails:** `LLMClient` (`backend/app/llm.py`) normalizes Azure AI Foundry URLs (e.g., `/openai/v1/responses` → `/openai/v1/chat/completions`), sends `max_completion_tokens` + `reasoning_effort="low"`, retries transient `429`/`5xx`/`httpx.TimeoutException`/`httpx.TransportError` up to 3x with exponential backoff, tracks exact USD spend from token counts (`$0.10` / `$0.50` per 1M), and enforces both per-run (`MAX_RUN_COST_USD=0.30`) and public-deployment (`MAX_ACTIVE_RUNS=1`, `MAX_DAILY_COST_USD=2.00`) caps.
- **Database Schema (`backend/app/db.py`):** Uses `langgraph-checkpoint-postgres` (`AsyncPostgresSaver` with `autocommit=True`, `row_factory=dict_row`, `LANGGRAPH_STRICT_MSGPACK=true`) plus two lightweight app tables (`runs` and `findings`) for fast Dashboard/Analytics queries and reload resilience.
