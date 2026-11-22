# System Architecture — ChaosQA

## 1. High-Level Topology (Single Container, Zero Nested Docker)
```text
┌──────────────────────────────────────────────────────────────────────┐
│  Cloud Run (--max-instances=1, 2 vCPU, 4 GiB, --no-cpu-throttling)   │
│  OR Local Docker Compose                                             │
│                                                                      │
│  ┌───────────────────────┐     ┌──────────────────────────────────┐  │
│  │ FastAPI + Static UI   │────▶│ LangGraph 1.2 StateGraph         │  │
│  │ (Port 8080)           │◀────│ + AsyncPostgresSaver checkpointer│  │
│  │  - / (HTML/TW/JS)     │     └──────────┬─────────────┬─────────┘  │
│  │  - /api/runs & SSE    │                │             │            │
│  │  - demo_target (8081) │                ▼             ▼            │
│  └───────────────────────┘     ┌─────────────────┐ ┌──────────────┐  │
│                                │ Playwright      │ │ git worktree │  │
│                                │ Chromium Driver │ │ + Subprocess │  │
│                                │ (aria_snapshot) │ │ (Port 809x)  │  │
│                                └─────────────────┘ └──────────────┘  │
└──────────────────────────────────────────────┬───────────────────────┘
                                               │
                         ┌─────────────────────┴─────────────────────┐
                         ▼                                           ▼
              OpenRouter API (httpx)                       PostgreSQL (Neon / Local)
              Gemini 3.8 Flash (locked)                    - LangGraph checkpoints
                                                           - runs & findings tables
```

## 2. LangGraph State Schema (`backend/app/agent/state.py`)
```python
class ActionRecord(TypedDict):
    step: int
    action: str          # click | fill | press | select | navigate | done
    target: str          # role locator, label, or URL
    value: str | None
    url_after: str
    error: str | None    # locator or execution error fed back to explorer
    console_errors: list[str]
    http_errors: list[dict]  # {"status": int, "url": str, "body_snippet": str}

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
1. **`explorer` node:**
   - Captures `aria_snapshot()` (max 4,000 chars) + current URL + recent console/HTTP errors + summaries of any already-verified `findings` (deduplication).
   - Calls Gemini 3.8 Flash (`max_tokens >= 2048` to give reasoning headroom) with JSON output: `{ thought, action, role, name, value, suspect_bug? }`, where `action` is one of `click | fill | press | select | navigate | done`.
   - Executes action in Playwright (`playwright.async_api`) with resilient locator fallback (`textbox` ↔ `spinbutton`/`searchbox` → `get_by_label(name)` before failing), records `ActionRecord`, and emits SSE screenshot + step events.
   - **Routing after `explorer`:**
     - If `suspected_bug` is flagged OR severe unverified error detected (HTTP 5xx or uncaught `pageerror`) → route to `reproducer`.
     - If `step_count >= max_steps` or `total_cost_usd >= max_cost_usd` or LLM returns `action="done"` → `END`.
     - Else → loop back to `explorer`.

2. **`reproducer` node:**
   - Takes `action_history`, `suspected_bug` evidence, and any `repro_feedback` from prior failed attempts, and prompts LLM (`max_tokens >= 4096`) to emit a standalone `pytest` + **`playwright.sync_api`** script using role/label locators and reading `BASE_URL = os.environ.get("TARGET_URL", "<target_url>")`.
   - Script MUST assert the *expected* healthy behavior (e.g., `assert not console_errors`, `assert response.status < 500`, `assert total >= 0`), so that when the bug exists, the test **FAILS (RED)**.
   - If `target_url` targets the managed `demo_target` (`127.0.0.1:8081`), automatically calls `POST /reset` right before running the script so server-side SQLite state is clean (without hardcoding `/reset` into the generated script).
   - Executes script via subprocess (`pytest <tmp_test.py> --tb=short`) with `TARGET_URL=<target_url>` and a 30s timeout.
   - **Verification:**
     - Exit code != 0 AND failure is a bug assertion failure (not a syntax/import/locator error) → mark `REPRO_VERIFIED`, persist finding + evidence screenshot to Postgres, reset `repro_attempts` / `repro_feedback`.
     - If syntax/import/locator error and `repro_attempts < MAX_REPRO_ATTEMPTS` → store stderr in `repro_feedback` and retry `reproducer`.
     - Otherwise → mark `DISCARDED` and return to `explorer` (if steps remain).
   - **Routing after `reproducer`:**
     - If `REPRO_VERIFIED` and `mode == "whitebox"` → route to `fixer` (single-bug White-Box path).
     - Else if `REPRO_VERIFIED` and `stop_on_first_bug` → `END`.
     - Else if `step_count < max_steps` and `total_cost_usd < max_cost_usd` → return to `explorer` (which sees the verified finding summary to avoid duplicates and may emit `action="done"` if the goal is satisfied).
     - Else → `END`.

3. **`fixer` node (White-Box only):**
   - Reads `repo_path` structure (top-level tree + backend `.py` and frontend `.js` route/file grep matching failing endpoint or console stack trace) plus any `patch_feedback`.
   - Prompts Gemini 3.8 Flash (`max_tokens >= 4096`) for targeted search-and-replace edit blocks (converted to a clean unified git diff after applying, avoiding malformed diff hunks).
   - Creates a clean `git worktree` under `/tmp/chaosqa_wt_<run_id>` from `repo_path`.
   - Applies edits in the worktree and captures `git diff`. If edits fail to apply and `patch_attempts < MAX_PATCH_ATTEMPTS`, records `patch_feedback` and retries.
   - Routes to `verifier`.

4. **`verifier` node (White-Box only):**
   - Boots the patched app from `worktree_path` on a dynamically allocated free localhost port (`127.0.0.1:<port>`) with an isolated SQLite DB (`DEMO_TARGET_DB_PATH=/tmp/chaosqa_wt_<run_id>.db`), waits for `/health` (timeout 10s).
   - Runs the exact generated Playwright repro script pointed at `http://127.0.0.1:<port>` (via `TARGET_URL` env var).
   - Runs the target repo's existing `pytest` suite inside `worktree_path`.
   - Tears down the subprocess and temporary DB cleanly in a `finally` block.
   - **Routing after `verifier`:**
     - If repro test passes (**GREEN**) AND existing tests pass → mark `FIX_VERIFIED` and route to `human_gate`.
     - Else if `patch_attempts < MAX_PATCH_ATTEMPTS` → store test failure output in `patch_feedback` and route back to `fixer`.
     - Else → clean up worktree, keep finding as `REPRO_VERIFIED`, route to `END`.

5. **`human_gate` node:**
   - Calls `decision = interrupt({"finding_id": ..., "diff": ..., "verify_output": ...})`.
   - LangGraph checkpoints state to Postgres and suspends.
   - When UI calls `POST /api/runs/{run_id}/decision`, backend resumes graph with `Command(resume=decision)`.
   - If `"approve"`: persists approved patch record in Postgres, marks finding `APPROVED`, cleans up `worktree_path`, routes to `END`.
   - If `"reject"`: marks finding `REJECTED`, cleans up `worktree_path`, routes to `END`.

## 4. Crucial Implementation & Deployment Details
- **Cloud Run Single-Instance Configuration:** Deploy with `--max-instances=1 --cpu=2 --memory=4Gi --timeout=300 --no-cpu-throttling` so background agent tasks and SSE connections stay pinned to one container instance without CPU throttling between requests, while still scaling to zero when idle.
- **Target Git Repo Isolation:** On container startup, copy `demo_target/` into `/tmp/demo_target_repo` and run `git init && git add . && git commit -m "init"` if not already initialized. This guarantees `git worktree` always works cleanly inside Cloud Run without modifying `/app`.
- **Process Management & SQLite Isolation:** Start the live baseline `demo_target` server as a managed background subprocess on `127.0.0.1:8081` with `DEMO_TARGET_DB_PATH=/tmp/demo_target_live.db`. Patched worktree verifiers always use an isolated `DEMO_TARGET_DB_PATH=/tmp/chaosqa_wt_<run_id>.db` so they never share SQLite state or locks with the live baseline server.
- **Playwright Async/Sync Split:** `backend/app/browser/driver.py` uses `playwright.async_api` inside FastAPI's event loop, while generated repro scripts executed in isolated subprocesses by `runner.py` use `playwright.sync_api` (simpler generated tests with no `pytest-asyncio` boilerplate).
- **Lightweight Checkpoints & Evidence Storage:** Never store raw base64 screenshots inside `AgentState` (which is serialized on every LangGraph checkpoint). Stream screenshots over SSE for live UI updates and persist bug-evidence screenshots outside `AgentState` (in the `findings` table / `/tmp` artifact path).
- **SSE Event Buffering & Replay:** Buffer each active run's SSE events in memory (ordered list + subscriber notification) so clients connecting to `GET /api/runs/{run_id}/stream` after `POST /api/runs` replay any missed early events from index 0 before streaming live updates.
- **LLM Cost Accounting & Reasoning Headroom:** Every `httpx` call to OpenRouter requests `"usage": {"include": true}` and records OpenRouter's explicit `usage.cost` (USD) alongside `usage.prompt_tokens` and `usage.completion_tokens`, falling back to Gemini 3.8 Flash token rates (`$0.825` / `$4.125` per 1M) only if `usage.cost` is omitted, and aborts cleanly if `total_cost_usd >= max_cost_usd`. Use generous `max_tokens` (`2048+` for Explorer, `4096+` for Reproducer/Fixer) and resilient JSON parsing so Gemini 3.8 Flash internal reasoning tokens never truncate structured output.
- **Database Schema:** Store LangGraph checkpoints via `langgraph-checkpoint-postgres` (`AsyncPostgresSaver.setup()`), plus two lightweight app tables (`runs`, `findings`) for fast UI listing and reload resilience.
