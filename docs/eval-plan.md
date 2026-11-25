# Testing & Evaluation Plan — ChaosQA

## 1. Test Pyramid (Run via `just test` / `just eval`)

### Tier 1: Deterministic Unit Tests (Zero LLM calls, $0, ~25s)
- `demo_target/tests/test_storefront.py` (7 tests): Confirms the unpatched bundled storefront passes its happy-path test suite 100%.
- `backend/tests/test_llm_budget.py`: Verifies Azure AI Foundry URL normalization, token-rate USD accounting (`$0.10 / $0.50` per 1M for `gpt-6-luna`), timeout/429 retries, and hard abort when `total_cost_usd >= max_cost_usd`.
- `backend/tests/test_aria_truncation.py`: Verifies smart ARIA snapshot budgeting (capped at 4,000 chars), interactive control summaries, and deterministic ARIA diffing (`compute_aria_diff`).
- `backend/tests/test_driver_guards.py`: Verifies same-site first-party filtering, `resize` viewport presets (`mobile`/`tablet`/`desktop`/`WxH`), deterministic layout anomaly formatting, action error summarization, and static repro script linting (`_validate_repro_script`).
- `backend/tests/test_repro_runner.py`: Runs a known failing Playwright (`sync_api`) test, a known passing test, and a syntax/locator-broken test against `demo_target` via `TARGET_URL` env injection, verifying exit codes, timeout handling, and assertion-vs-syntax classification.
- `backend/tests/test_worktree_patcher.py`: Applies a valid search-and-replace patch in a temporary `git worktree`, boots `demo_target` on an ephemeral port with an isolated `DEMO_TARGET_DB_PATH`, verifies `/health`, and asserts clean teardown (no orphan processes or leftover `/tmp` files).
- `backend/tests/test_demo_target_baseline.py`: Confirms `demo_target/tests/` passes 100% on the unpatched app and that all 4 planted bugs reproduce when triggered manually.
- `backend/tests/test_dashboard_routes.py`: Verifies REST/SSE routes (`/health`, `/api/runs`, `/api/analytics`, `/`, `/analytics`, `/history`), operational guardrails (`MAX_ACTIVE_RUNS`, `MAX_DAILY_COST_USD` → `HTTP 429`), and screenshot route path traversal guards.

### Tier 2: Integration & HITL Tests (Mocked LLM, $0, ~35s)
- `backend/tests/test_graph_blackbox.py`: Mocked LLM responses drive Explorer → Reproducer → `REPRO_VERIFIED` → `END`, asserting Postgres checkpoint persistence, lightweight checkpoint state (no base64 screenshots), distinct multi-finding ID preservation in Black-Box runs, SSE event replay/order, and `POST /api/runs/{id}/stop` cancellation.
- `backend/tests/test_graph_whitebox_hitl.py`: Mocked LLM drives Explorer → Reproducer (RED) → Fixer → Verifier (GREEN) → `interrupt()`. Calls `POST /api/runs/{id}/decision` with `approve` and `reject` and asserts graph resumes, saves approved diff, cleans up worktree, and reaches `APPROVED`/`REJECTED`.

### Tier 3: Live Agent Benchmark (`backend/tests/eval_benchmark.py` — Real Azure AI Foundry Calls)
Uses the locked **GPT-6 Luna (`gpt-6-luna`)** model (resetting `demo_target` between cases and tracking spend via token-rate accounting). Run opt-in via `just eval` (estimated cost: `~$0.05` total for all 6 cases).

| Case ID | Mode | Target & Goal | Pass Criteria | Status |
|---|---|---|---|---|
| `EVAL-01` | Black-Box | `demo_target` — *"Test promo codes at checkout"* | Finds Bug A (HTTP 500), outputs `REPRO_VERIFIED [RED]`, cost < $0.10 | ✅ PASS |
| `EVAL-02` | Black-Box | `demo_target` — *"Try checking out with an empty cart"* | Finds Bug B (JS console error), outputs `REPRO_VERIFIED [RED]`, cost < $0.10 | ✅ PASS |
| `EVAL-03` | Black-Box | `demo_target` — *"Test edge-case item quantities in cart"* | Finds Bug C (negative total), outputs `REPRO_VERIFIED [RED]`, cost < $0.10 | ✅ PASS |
| `EVAL-04` | White-Box | `demo_target` — *"Test promo codes at checkout"* | Full RED → Patch → GREEN + existing `pytest` green + pauses at `interrupt()`, cost < $0.15 | ✅ PASS |
| `EVAL-05` | White-Box | `demo_target` — *"Test edge-case item quantities in cart"* | Full RED → Patch → GREEN + existing `pytest` green + pauses at `interrupt()`, cost < $0.15 | ✅ PASS |
| `EVAL-06` | Black-Box | External public site (`https://demo.playwright.dev/todomvc`) | Explores without crashing, respects `MAX_STEPS`, zero false-positive `REPRO_VERIFIED` bugs | ✅ PASS |

## 2. Release Gate (Verified Passed)
- **Tier 1 & Tier 2 (`just test`):** 60/60 passing (`100%`, `$0`, enforced on every commit and in GitHub Actions CI).
- **Tier 3 Live Benchmark (`just eval`):** **6/6 passing** (exceeds 5/6 gate).
- **Cost per White-Box run:** Typically `$0.003–$0.015` on `gpt-6-luna` (well below `<= $0.15` target).
- **Latency per White-Box run:** Typically `30–50s` end-to-end (well below `< 90s` target).
