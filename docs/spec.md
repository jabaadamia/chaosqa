# Product Specification — ChaosQA

## 1. One-Sentence Pitch
Point ChaosQA at any web app URL (and optionally its Git repo): it drives a real browser to find bugs, proves each bug with a deterministic Playwright reproduction test (RED), and in White-Box mode patches the code in an isolated worktree until the test flips GREEN for human approval.

## 2. Target Users & Core Workflow
- **Users:** Solo developers, small startup teams without dedicated QA, and AI-assisted builders shipping rapid iterations.
- **Triggering:** Interactive single-page Web Dashboard served by FastAPI, backed by a clean REST API (`POST /api/runs`) designed to plug into CI/CD staging deploys.

## 3. Modes of Operation

### Mode 1: Black-Box Audit (URL Only)
- **Inputs:** `target_url` (required), `goal` (optional plain-English focus, defaults to general crash/flow/edge-case hunting), `stop_on_first_bug` (optional bool, default `false` for general audits or `true` when stopping after the first verified bug).
- **Behavior:**
  1. Opens `target_url` in headless Chromium (`playwright.async_api`). If `target_url` is the managed bundled `demo_target`, resets it (`POST /reset`) at run start so server state is clean.
  2. Reads accessibility tree (`aria_snapshot()`, max 4,000 chars) and executes up to `MAX_EXPLORE_STEPS` actions (`click`, `fill`, `press`, `select`, `navigate`, `done`) targeting forms, buttons, and boundary inputs (empty strings, negative numbers, double-clicks, Unicode/Georgian text).
  3. Monitors browser `console` errors, uncaught `pageerror` exceptions, HTTP 4xx/5xx responses, and obvious DOM anomalies (`NaN`, negative totals, broken state).
  4. When a bug is suspected, generates a standalone `pytest` + `playwright.sync_api` script parameterized via `TARGET_URL` (`os.environ.get("TARGET_URL", ...)`) and runs it in a fresh browser context (resetting `demo_target` beforehand if targeting the bundled app, without hardcoding `/reset` inside the generated script).
  5. Marks finding **REPRO_VERIFIED [RED]** only if the script deterministically fails on a bug assertion (not a syntax/locator error); otherwise retries up to `MAX_REPRO_ATTEMPTS` or marks **DISCARDED**.
  6. Already-verified findings are passed back to Explorer to prevent duplicates; Explorer may conclude early with `action="done"` once the stated `goal` is satisfied.
- **Deliverable:** Downloadable/copyable Playwright `.py` reproduction test + screenshot + console/network trace.

### Mode 2: White-Box Self-Healing (URL + Git Repo)
- **Inputs:** `target_url`, `repo_path` (defaults to bundled `demo_target/`), `goal` (optional).
- **Scope:** Patches **1 verified bug per run** end-to-end.
- **Behavior:**
  1. Runs Mode 1 (with route/OpenAPI awareness from `repo_path`).
  2. On the first `REPRO_VERIFIED [RED]` bug, inspects relevant backend (`.py`) or frontend (`.js`) source files using traceback/route hints + regex search.
  3. Generates a minimal patch and applies it inside a temporary `git worktree`.
  4. Boots the patched app from the worktree on a free local port with an isolated SQLite DB (`DEMO_TARGET_DB_PATH`), re-runs the exact Playwright repro script via `TARGET_URL`, and runs the repo's existing `pytest` suite.
  5. If both pass (**GREEN**), pauses at a LangGraph `interrupt()` human-in-the-loop gate presenting the unified diff, root cause, and RED→GREEN logs.
  6. Human clicks **Approve Patch** (saves approved diff to Postgres, marks `APPROVED`, cleans up worktree) or **Reject** (marks `REJECTED`, cleans up worktree).

## 4. Bundled Demo Target App (`demo_target/`)
A realistic, full-stack storefront (**"Tbilisi Brew & Gear"** — English & Georgian product names) built with **FastAPI + SQLite + modular Vanilla JS** making real async `fetch()` calls. It includes real SQLite tables (products, cart items, promo codes, stock counts, orders), an existing passing `pytest` suite (`demo_target/tests/`), and **4 subtle, realistic bugs spanning both backend and frontend**:
1. **Bug A (Backend HTTP 500 — Discount Code Crash):** Applying an unknown or empty promo code on `POST /api/cart/apply-promo` raises an unhandled `KeyError` / `ZeroDivisionError` (HTTP 500).
2. **Bug B (Frontend Console Error — Empty Cart Checkout):** Clicking "Checkout" with 0 items triggers an uncaught JS `TypeError: Cannot read properties of undefined` in the client script.
3. **Bug C (Backend/Frontend Boundary Bug — Negative Quantity):** Entering `-2` as item quantity in the cart produces a negative order total instead of rejecting invalid input.
4. **Bug D (Backend/DB State Bug — Double-Submit Race):** Clicking "Place Order" twice rapidly creates duplicate orders or corrupts SQLite stock count.

*Demo Target Reset:* Expose `POST /reset` (and reset SQLite on startup) so every run starts cleanly.

## 5. Dashboard UX (Split-Screen, Plain HTML + Tailwind CDN + Vanilla JS)
Served directly by FastAPI at `/` with zero build step:
- **Top Launch Bar:**
  - Preset selector: `Bundled Demo App (White-Box)` | `Custom URL (Black-Box)`
  - Target URL input + optional Goal input + Run button + Stop button
  - Live cost/step pill: `Step 4/12 · $0.032`
  - Collapsible drawer/list of past runs loaded from Postgres (`GET /api/runs`).
- **Left Pane — Live Browser & Agent Trace:**
  - Latest browser screenshot (updated after each action via SSE `EventSource`).
  - Real-time node timeline (`Explorer` → `Reproducer` → `Fixer` → `Verifier` → `Human Gate`) with expandable tool calls and console/HTTP logs.
- **Right Pane — Findings & Approval Cards:**
  - Status badges: `INVESTIGATING` | `DISCARDED` | `REPRO_VERIFIED (RED)` | `PATCHING` | `FIX_VERIFIED (GREEN)` | `APPROVED` | `REJECTED`.
  - Code block with Copy/Download for the Playwright repro script.
  - When paused at `interrupt()`: Unified Diff viewer + **Approve Patch** / **Reject** buttons.

## 6. REST & SSE API Contract
- `POST /api/runs` → `{ target_url, goal?, mode: "blackbox"|"whitebox", repo_path?, stop_on_first_bug? }` → returns `{ run_id, thread_id }`
- `GET /api/runs` → list past runs with status, bug count, and USD cost
- `GET /api/runs/{run_id}` → full run details, findings, diffs, and cost breakdown
- `GET /api/runs/{run_id}/stream` → SSE stream of `{ type: "step"|"screenshot"|"finding"|"interrupt"|"done"|"error", payload }` (replays buffered events from index 0 for late subscribers so early steps are never dropped)
- `POST /api/runs/{run_id}/stop` → cancels an active background run cleanly and updates its status to `cancelled`
- `POST /api/runs/{run_id}/decision` → `{ finding_id, decision: "approve"|"reject" }` → resumes LangGraph `Command(resume=...)`

## 7. Below the Line (Stretch Goals — Do NOT Build Until Core Is Done)
- Applying the approved patch to the live `/tmp/demo_target_repo` and hot-restarting the baseline demo server on port `8081`.
- Running ChaosQA locally in Mode 1 (Black-Box) against the author's separate Django + Vite/React e-commerce app as an unseen SPA stress test.
- Multi-bug looping in White-Box mode after the first patch is approved.
- Downloadable `.zip` trace bundle (screenshot + Playwright script + logs).
- GitHub PR creation via `gh` CLI or GitHub API.
