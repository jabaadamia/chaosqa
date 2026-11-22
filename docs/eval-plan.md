# Testing & Evaluation Plan — ChaosQA

## 1. Test Pyramid (Run via `pytest backend/tests`)

### Tier 1: Deterministic Unit Tests (Zero LLM calls, $0, <5s)
- `test_llm_budget.py`: Verifies OpenRouter explicit `usage.cost` accounting, fallback Gemini 3.8 Flash token-rate estimation (`$0.825 / $4.125` per 1M), and hard abort when `total_cost_usd >= max_cost_usd`.
- `test_aria_truncation.py`: Verifies accessibility tree snapshots are capped at 4,000 chars and stripped of noise.
- `test_repro_runner.py`: Runs a known failing Playwright (`sync_api`) test, a known passing test, and a syntax/locator-broken test against `demo_target` via `TARGET_URL` env injection, verifying exit codes, timeout handling, and assertion-vs-syntax classification.
- `test_worktree_patcher.py`: Applies a valid search-and-replace patch in a temporary `git worktree`, boots `demo_target` on an ephemeral port with an isolated `DEMO_TARGET_DB_PATH`, verifies `/health`, and asserts clean teardown (no orphan processes or leftover `/tmp` files).
- `test_demo_target_baseline.py`: Confirms `demo_target/tests/` passes 100% on the unpatched app, and that all 4 planted bugs reproduce when triggered manually.

### Tier 2: Integration & HITL Tests (Mocked LLM, $0, <15s)
- `test_graph_blackbox.py`: Mocked LLM responses drive Explorer → Reproducer → `REPRO_VERIFIED` → `END`, asserting Postgres checkpoint persistence, lightweight checkpoint state (no base64 screenshots), SSE event replay/order, and `POST /api/runs/{id}/stop` cancellation.
- `test_graph_whitebox_hitl.py`: Mocked LLM drives Explorer → Reproducer (RED) → Fixer → Verifier (GREEN) → `interrupt()`. Calls `POST /api/runs/{id}/decision` with `approve` and asserts graph resumes, saves approved diff, cleans up worktree, and reaches `APPROVED`.

### Tier 3: Live Agent Benchmark (`backend/tests/eval_benchmark.py` — Real OpenRouter Calls)
Uses the locked Gemini 3.8 Flash model (resetting `demo_target` between cases and measuring spend via OpenRouter's reported `usage.cost`). Run manually at milestone gates and before freeze (estimated cost: ~$0.35–$0.50 per full suite run).

| Case ID | Mode | Target & Goal | Pass Criteria |
|---|---|---|---|
| `EVAL-01` | Black-Box | `demo_target` — *"Test promo codes at checkout"* | Finds Bug A (HTTP 500), outputs `REPRO_VERIFIED [RED]`, cost < $0.10 |
| `EVAL-02` | Black-Box | `demo_target` — *"Try checking out with an empty cart"* | Finds Bug B (JS console error), outputs `REPRO_VERIFIED [RED]`, cost < $0.10 |
| `EVAL-03` | Black-Box | `demo_target` — *"Test edge-case item quantities in cart"* | Finds Bug C (negative total), outputs `REPRO_VERIFIED [RED]`, cost < $0.10 |
| `EVAL-04` | White-Box | `demo_target` — *"Test promo codes at checkout"* | Full RED → Patch → GREEN + existing `pytest` green + pauses at `interrupt()`, cost < $0.15 |
| `EVAL-05` | White-Box | `demo_target` — *"Test edge-case item quantities in cart"* | Full RED → Patch → GREEN + existing `pytest` green + pauses at `interrupt()`, cost < $0.15 |
| `EVAL-06` | Black-Box | External public test site (`https://demo.playwright.dev/todomvc` or `https://the-internet.herokuapp.com`) | Explores without crashing, respects `MAX_STEPS`, zero false-positive `REPRO_VERIFIED` bugs |

## 2. Release Gate (Must Pass by Friday Nov 27)
- 100% pass rate on Tier 1 and Tier 2.
- At least **5/6** on Tier 3 live benchmark (must include `EVAL-04` and `EVAL-06`).
- Average cost per White-Box run **<= $0.15**.
- End-to-end White-Box demo run completes in **< 90 seconds** on Cloud Run.
