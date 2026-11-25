# Product Specification — ChaosQA

## 1. One-Sentence Pitch
Point ChaosQA at any web app URL (and optionally its Git repo): it drives a real browser to find functional, console, HTTP, and responsive layout bugs, proves each bug with a deterministic Playwright reproduction test (RED), and in White-Box mode patches the code in an isolated worktree until the test flips GREEN for human approval.

## 2. Target Users & Core Workflow
- **Users:** Solo developers, small startup teams without dedicated QA, and AI-assisted builders shipping rapid iterations.
- **Triggering:** Interactive single-page Web Dashboard served by FastAPI (Live Console + Analytics), backed by a clean REST & SSE API (`POST /api/runs`) designed to plug into CI/CD staging deploys.

## 3. Modes of Operation

### Mode 1: Black-Box Audit (URL Only)
- **Inputs:** `target_url` (required), `goal` (optional plain-English focus, defaults to general crash/flow/edge-case hunting), `stop_on_first_bug` (optional bool, default `false` for general audits or `true` when stopping after the first verified bug).
- **Behavior:**
  1. Opens `target_url` in headless Chromium (`playwright.async_api`). If `target_url` is the managed bundled `demo_target`, resets it (`POST /reset`) at run start so server state is clean.
  2. Captures initial Step-0 state (including baseline page-load errors separated from later interaction-triggered errors), reads a smart-budgeted accessibility tree (`aria_snapshot()`, max 4,000 chars + visible interactive control summary), and executes up to `MAX_EXPLORE_STEPS` actions (`click`, `dblclick`, `fill`, `press`, `select`, `scroll`, `resize`, `navigate`, `done`) targeting forms, buttons, boundary inputs (empty strings, negative numbers, double-clicks, Unicode/Georgian text), and mobile/tablet/desktop viewports.
  3. Uses a **hypothesis-diff loop**: before each action, the Explorer states an `expected_outcome`; after the action, ChaosQA computes a deterministic `observed_diff` (ARIA delta, URL change, same-site network status, and DOM layout geometry telemetry) and feeds it back.
  4. Monitors first-party browser `console` errors, uncaught `pageerror` exceptions, HTTP 4xx/5xx responses, DOM anomalies (`NaN`, negative totals, broken state), and responsive layout geometry defects (horizontal page overflow > 8px, off-screen clipped controls, overlapping interactive buttons).
  5. When a bug is suspected, generates a standalone `pytest` + `playwright.sync_api` script parameterized via `TARGET_URL` (`os.environ.get("TARGET_URL", ...)`), runs a 1ms static linter to reject common flaky patterns, and executes it in a fresh browser context (resetting `demo_target` beforehand if targeting the bundled app, without hardcoding `/reset` inside the generated script).
  6. Marks finding **REPRO_VERIFIED [RED]** only if the script deterministically fails on a bug assertion (not a syntax/locator error); otherwise retries up to `MAX_REPRO_ATTEMPTS` (including 1x retry if the script passes without reproducing the bug) or marks **DISCARDED**.
  7. Already-verified findings are persisted with distinct finding IDs and passed back to Explorer to prevent duplicates; Explorer may conclude early with `action="done"` once the stated `goal` is satisfied.
- **Deliverable:** Downloadable/copyable Playwright `.py` reproduction test + evidence screenshot + console/network/layout trace.

### Mode 2: White-Box Self-Healing (URL + Git Repo)
- **Inputs:** `target_url`, `repo_path` (defaults to bundled `demo_target/`), `goal` (optional).
- **Scope:** Patches **1 verified bug per run** end-to-end.
- **Behavior:**
  1. Runs Mode 1 against the target app.
  2. On the first `REPRO_VERIFIED [RED]` bug, inspects relevant backend (`.py`) and frontend (`.js`) source files using traceback/route hints + regex search.
  3. Generates a minimal search-and-replace patch (covering full-stack backend validation + frontend UI error recovery where needed) and applies it inside a temporary `git worktree`.
  4. Boots the patched app from the worktree on a free local port with an isolated SQLite DB (`DEMO_TARGET_DB_PATH`), re-runs the exact Playwright repro script via `TARGET_URL`, and runs the repo's existing `pytest` suite.
  5. If both pass (**GREEN**), pauses at a LangGraph `interrupt()` human-in-the-loop gate presenting the unified diff, root cause, `RED → GREEN` proof strip, and verification logs.
  6. Human clicks **Approve Patch** (saves approved diff to Postgres, marks `APPROVED`, cleans up worktree) or **Reject** (marks `REJECTED`, cleans up worktree), and can download the unified `.patch` file at any time.

## 4. Bundled Demo Target App (`demo_target/`)
A realistic, full-stack storefront (**"Tbilisi Brew & Gear"** — English & Georgian product names) built with **FastAPI + SQLite + modular Vanilla JS** making real async `fetch()` calls. It includes real SQLite tables (products, cart items, promo codes, stock counts, orders), an existing passing `pytest` suite (`demo_target/tests/`), and **4 subtle, realistic bugs spanning both backend and frontend**:
1. **Bug A (Backend HTTP 500 — Discount Code Crash):** Applying an unknown or empty promo code on `POST /api/cart/apply-promo` raises an unhandled `KeyError` / `ZeroDivisionError` (HTTP 500).
2. **Bug B (Frontend Console Error — Empty Cart Checkout):** Clicking "Checkout" with 0 items triggers an uncaught JS `TypeError: Cannot read properties of undefined` in the client script.
3. **Bug C (Backend/Frontend Boundary Bug — Negative Quantity):** Entering `-2` as item quantity in the cart produces a negative order total instead of rejecting invalid input.
4. **Bug D (Backend/DB State Bug — Double-Submit Race):** Clicking "Place Order" twice rapidly creates duplicate orders or corrupts SQLite stock count.

*Demo Target Reset:* Exposes `POST /reset` (and resets SQLite on startup) so every run starts cleanly. In cloud deployment, `demo_target` binds strictly to `127.0.0.1:8081` inside the container (not exposed publicly).

## 5. Dashboard UX (Split-Screen Live Console + Analytics)
Served directly by FastAPI at `/`, `/analytics`, and `/history` (plain HTML + Tailwind CDN + modular Vanilla JS, zero build step):
- **Top Bar & Launch Controls:**
  - View tabs: `Live Console` | `Analytics`
  - Preset selector: `Demo White-Box` (bundled target + quick bug chips) | `Custom Black-Box` (arbitrary URL + quick-goal chips: `General QA audit`, `Mobile layout & nav`, `Search & forms`)
  - Target URL input + optional Goal input + Run button + Stop button
  - Live cost/step pill: `Step 4/12 · $0.0042`
  - Past-runs selector/drawer hydrated from PostgreSQL (`GET /api/runs`).
- **Left Pane — Live Browser & Execution Trace:**
  - Latest browser screenshot (streamed after each action via SSE `EventSource`).
  - Real-time node timeline (`Explorer` → `Reproducer` → `Fixer` → `Verifier` → `Human Gate`) showing each step's action, `expected` hypothesis, `observed` diff, and console/HTTP errors.
- **Right Pane — Findings & Approval Cards:**
  - Status badges: `INVESTIGATING` | `DISCARDED` | `REPRO_VERIFIED (RED)` | `PATCHING` | `FIX_VERIFIED (GREEN)` | `APPROVED` | `REJECTED`, plus `page load` / `interaction` trigger badge.
  - Compact **Proof Strip** (`Repro RED → Patch +X/−Y → Repro GREEN → Pytest GREEN`).
  - Copy/Download for the standalone Playwright `.py` repro script and unified `.patch` diff.
  - When paused at `interrupt()`: Unified Diff viewer + **Approve Patch** / **Reject** buttons.
- **Analytics View (`/analytics`):**
  - Run KPIs, SVG spend/run usage charts, searchable history table, and Run Inspector (step timeline, evidence screenshot, repro script, diff, and `.patch` download).

## 6. REST & SSE API Contract
- `GET /health` → health check with DB status, bundled target status, model name, and operational caps
- `POST /api/runs` → `{ target_url, goal?, mode: "blackbox"|"whitebox", repo_path?, stop_on_first_bug? }` → returns `{ run_id, thread_id }` (enforces `MAX_ACTIVE_RUNS` and `MAX_DAILY_COST_USD` with `HTTP 429`)
- `GET /api/runs` → list past runs with status, bug count, and USD cost
- `GET /api/analytics` → aggregate run/finding/cost/token analytics for the Analytics view
- `GET /api/runs/{run_id}` → full run details, action history, findings, diffs, and cost breakdown
- `GET /api/runs/{run_id}/stream` → SSE stream (`ping=15`, `X-Accel-Buffering: no`) of `{ type: "step"|"screenshot"|"finding"|"interrupt"|"done"|"error", payload }` (replays buffered events from index 0 for late subscribers so early steps are never dropped)
- `GET /api/runs/{run_id}/findings/{finding_id}/screenshot` → serves the saved JPEG evidence screenshot for a finding
- `POST /api/runs/{run_id}/stop` → cancels an active background run cleanly and updates its status to `cancelled`
- `POST /api/runs/{run_id}/decision` → `{ finding_id, decision: "approve"|"reject" }` → resumes LangGraph `Command(resume=...)`

## 7. Below the Line (Post-MVP Roadmap)
- Ephemeral sandbox runner (GitHub Actions / E2B microVM + `devcontainer.json`) to support arbitrary external GitHub repositories safely without untrusted RCE.
- Durable evidence screenshot storage (PostgreSQL `BYTEA` or Azure Blob Storage) so historical Analytics screenshots survive container scale-to-zero restarts.
- Applying the approved patch to the live `/tmp/demo_target_repo` and hot-restarting port `8081` (or opening a GitHub PR via GitHub API).
- Multi-bug looping in White-Box mode after the first patch is approved.
- Downloadable `.zip` trace bundle (screenshot + Playwright script + logs).
