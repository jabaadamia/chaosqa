# ChaosQA

<img width="1440" height="819" alt="image" src="https://github.com/user-attachments/assets/2ade6a2b-b1d0-41d1-a0b7-273fc6e09322" />


Autonomous QA and self-healing agent with deterministic Playwright verification.

Point ChaosQA at any web app URL (and optionally its Git repository):
- **Mode 1 (Black-Box):** Drives headless Chromium via Playwright accessibility snapshots (`aria_snapshot()`), responsive viewport resizing (`mobile` / `tablet` / `desktop`), and deterministic DOM layout geometry checks; hunts for functional, UI/layout, console, and HTTP bugs; and proves each bug with a standalone Playwright reproduction test (**RED**).
- **Mode 2 (White-Box):** Diagnoses root cause for the first verified bug, applies a minimal patch inside an isolated `git worktree`, launches the patched app on an ephemeral port, verifies **RED → GREEN** (both the new repro test and the existing `pytest` suite), and pauses at a LangGraph `interrupt()` gate for human diff approval and `.patch` export.

## Stack
- **Backend:** Python 3.12+, FastAPI (`0.165.0`), Uvicorn, `sse-starlette` (`uv` for dependency management)
- **Orchestration & Persistence:** LangGraph (`1.2.24`) + PostgreSQL 16 (`psycopg[binary]`, `langgraph-checkpoint-postgres==3.2.1`) — local Docker Postgres for dev, Neon Free Tier for cloud deployment
- **Browser Automation:** Playwright (`1.65.2`, Chromium only)
- **LLM:** Plain `httpx` (`LLMClient`) calling Azure AI Foundry (`gpt-6-luna`, `$0.10` input / `$0.50` output per 1M tokens, `reasoning_effort="low"`) with hard per-run (`MAX_EXPLORE_STEPS=12`, `MAX_RUN_COST_USD=0.30`) and operational (`MAX_ACTIVE_RUNS=1`, `MAX_DAILY_COST_USD=2.00`) guardrails
- **Frontend UI:** Single-page split-screen dashboard (Live Console + Analytics) in plain HTML + Tailwind CDN + modular Vanilla JS served directly by FastAPI (zero frontend build step)
- **Bundled Demo Target:** `demo_target/` — *"Tbilisi Brew & Gear"* (FastAPI + SQLite + Tailwind CDN / Vanilla JS storefront with 4 planted cross-layer bugs and a passing happy-path `pytest` suite)
- **Container & Cloud:** Single Docker image (`mcr.microsoft.com/playwright/python:v1.65.2-noble`) deployed to **Azure Container Apps** (`2 vCPU / 4 GiB`, scale-to-zero) via Azure Container Registry

## Evaluation & Verification
- **Offline CI Suite (`just test`, `$0`):** **60/60 passing** (7 `demo_target` baseline tests + 53 backend Tier 1/2 unit, driver, runner, worktree, dashboard, and mocked LangGraph HITL tests), enforced on every push/PR via `.github/workflows/ci.yml`.
- **Live Agent Benchmark (`just eval`, Azure `gpt-6-luna`):** **6/6 passing** (`EVAL-01`–`03` Black-Box bug repros, `EVAL-04`–`05` White-Box `RED → Patch → GREEN + Pytest GREEN` HITL flows, `EVAL-06` external TodoMVC zero-false-positive check), averaging `< $0.02` and `< 45s` per White-Box run.

## Quickstart (Local)

1. Copy the environment template and fill in your Azure AI Foundry credentials:
   ```bash
   cp .env.example .env
   ```
2. Install dependencies and Playwright Chromium:
   ```bash
   uv sync --python 3.12
   uv run playwright install chromium
   ```
3. Run the offline test suites (`$0`, no live LLM calls):
   ```bash
   just test
   ```
4. Boot the full stack (ChaosQA + bundled `demo_target` + Postgres 16) with Docker Compose:
   ```bash
   just up
   ```
   - ChaosQA Dashboard: `http://127.0.0.1:8080`
   - ChaosQA Health: `http://127.0.0.1:8080/health`
   - Bundled Demo Target (local): `http://127.0.0.1:8081` *(loopback-only inside cloud container)*

## Useful Commands (`justfile`)
- `just dev` — start local Docker Postgres and run ChaosQA locally with auto-reload
- `just up` / `just down` / `just clean` — build/run, stop, or wipe the Docker Compose stack
- `just test` — run `demo_target/tests` and `backend/tests -m "not live_eval"` (`$0`)
- `just eval` — run opt-in Tier 3 live LLM benchmark (`EVAL-01`–`06`; optional filter e.g. `just eval EVAL-04`)
- `just reset-target` — reset the live `demo_target` SQLite database
- `just provision-azure-db` — optional helper to provision an Azure PostgreSQL 16 Flexible Server
- `just deploy-azure` — build `linux/amd64` image into ACR (with local `docker buildx` fallback) and deploy to Azure Container Apps
- `just destroy-azure` — delete the ChaosQA Azure resource group cleanly (leaves AI Foundry untouched)

## Production Scaling Path (Post-MVP)
- **Arbitrary GitHub Repos (White-Box V2):** Swap the local `git worktree` runner behind the Fixer/Verifier boundary for an ephemeral isolated sandbox (GitHub Actions runner or E2B/Modal microVM) reading a repo `devcontainer.json` / `start_cmd` / `test_cmd`, and open a GitHub PR on Human Approval instead of exporting a local `.patch`.
- **Durable Evidence Screenshots:** Move bug evidence JPEGs from container-ephemeral `/tmp/chaosqa_artifacts` to PostgreSQL or Azure Blob Storage so historical Analytics screenshots survive scale-to-zero restarts.
- **Multi-Bug Batching & Auth:** Loop White-Box patching across multiple verified findings per run and add optional token/OIDC auth for multi-tenant team deployments.

## Documentation
- [AGENTS.md](AGENTS.md) — locked stack, hard rules, and working protocol
- [docs/spec.md](docs/spec.md) — product specification, dashboard UX, and API contract
- [docs/architecture.md](docs/architecture.md) — system topology and LangGraph state/graph design
- [docs/roadmap.md](docs/roadmap.md) — milestone progress and post-MVP roadmap
- [docs/eval-plan.md](docs/eval-plan.md) — Tier 1/2/3 testing and live benchmark plan
- [docs/decisions.md](docs/decisions.md) — architecture decision records (ADRs)
