# ChaosQA

Autonomous QA and self-healing agent with deterministic Playwright verification.

Point ChaosQA at any web app URL (and optionally its Git repository):
- **Mode 1 (Black-Box):** Drives headless Chromium via Playwright accessibility snapshots (`aria_snapshot()`), hunts for functional/UI/console/HTTP bugs, and proves each bug with a standalone Playwright reproduction test (**RED**).
- **Mode 2 (White-Box):** Diagnoses root cause for a verified bug, applies a minimal patch inside an isolated `git worktree`, verifies **RED → GREEN** (new repro test + existing `pytest` suite) on an ephemeral port, and pauses at a LangGraph `interrupt()` gate for human diff approval.

## Stack
- **Backend:** Python 3.12+, FastAPI, Uvicorn, `sse-starlette` (`uv` for dependency management)
- **Orchestration & Persistence:** LangGraph 1.2 + PostgreSQL (`psycopg[binary]`, `langgraph-checkpoint-postgres`)
- **Browser Automation:** Playwright (Chromium)
- **LLM:** Plain `httpx` calling OpenRouter (`google/gemini-3.8-flash`) with hard step and USD budget caps
- **Bundled Demo Target:** `demo_target/` — *"Tbilisi Brew & Gear"* (FastAPI + SQLite + Tailwind CDN / Vanilla JS storefront with 4 planted bugs and a passing happy-path `pytest` suite)

## Quickstart (Local)

1. Copy environment template and fill in your keys:
   ```bash
   cp .env.example .env
   ```
2. Install dependencies and Playwright Chromium:
   ```bash
   uv sync --python 3.12
   uv run playwright install chromium
   ```
3. Run the test suites:
   ```bash
   just test
   ```
4. Boot the full stack (ChaosQA + bundled `demo_target` + Postgres 16) with Docker Compose:
   ```bash
   docker compose up --build
   ```
   - ChaosQA health: `http://127.0.0.1:8080/health`
   - Bundled demo target: `http://127.0.0.1:8081`

## Useful Commands (`justfile`)
- `just dev` — start local Docker Postgres and run ChaosQA with auto-reload
- `just test` — run `demo_target/tests` and `backend/tests`
- `just reset-target` — reset the live `demo_target` SQLite database
- `just deploy` — single-command deploy to Google Cloud Run

## Documentation
- [AGENTS.md](AGENTS.md) — locked stack, hard rules, and working protocol
- [docs/spec.md](docs/spec.md) — product specification and API contract
- [docs/architecture.md](docs/architecture.md) — system topology and LangGraph state/graph design
- [docs/roadmap.md](docs/roadmap.md) — milestone-by-milestone build plan
- [docs/eval-plan.md](docs/eval-plan.md) — Tier 1/2/3 testing and evaluation plan
- [docs/decisions.md](docs/decisions.md) — architecture decision records (ADRs)
