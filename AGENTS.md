# AGENTS.md — ChaosQA Build Instructions

## Project Summary
ChaosQA is a two-mode autonomous QA and self-healing agent:
- **Mode 1 (Black-Box, URL only):** Drives a real headless Chromium browser via Playwright accessibility snapshots (`aria_snapshot()`), viewport resizing, and deterministic DOM layout geometry checks; hunts for functional/UI/layout/console/HTTP bugs; writes a standalone Playwright reproduction script; and executes it from a clean browser state to verify **RED**.
- **Mode 2 (White-Box, URL + Git Repo):** Extends Mode 1 for **1 verified bug per run**—diagnoses root cause from captured tracebacks/network logs, applies a minimal patch inside an isolated `git worktree`, launches the patched app on an ephemeral port, verifies **RED -> GREEN** (both new repro test and existing `pytest` suite), and pauses at a LangGraph `interrupt()` gate for human diff approval.

## Locked Stack (Verified Nov 2026)
- **Language / Runtime:** Python 3.12+ (managed with `uv`)
- **Web Backend:** `fastapi==0.165.0`, `uvicorn`, `sse-starlette` (Server-Sent Events for live UI streaming with Envoy-safe keepalive/no-buffering headers)
- **Agent Orchestration:** `langgraph==1.2.24`, `langgraph-checkpoint-postgres==3.2.1`
- **Browser Automation:** `playwright==1.65.2` (Chromium only)
- **Database:** PostgreSQL 16 via `psycopg[binary]` (Psycopg 3) — local Docker Postgres 16 for dev, Neon Free Tier (direct SSL connection) for Azure Container Apps (optional Azure Postgres Flexible Server recipe in `justfile`)
- **LLM Client:** Plain `httpx` (`LLMClient` in `backend/app/llm.py`) calling Azure AI Foundry (`AZURE_OPENAI_BASE_URL` auto-normalized to `/openai/v1/chat/completions`)
  - **Locked Model (all nodes):** GPT-6 Luna (`gpt-6-luna`, `$0.10` input / `$0.50` output per 1M tokens, `reasoning_effort="low"`, `max_completion_tokens`) via `AZURE_OPENAI_MODEL` env var, with automatic retry on `429`/`5xx`/timeouts and explicit token-to-USD tracking.
- **Frontend UI:** Single-page dashboard (Live Console + Analytics) in plain HTML + Tailwind CDN + modular Vanilla JS served directly by FastAPI (`StaticFiles` / `FileResponse`). Zero frontend build step, zero React/HTMX.
- **Container & Deployment:** Single Docker image based on `mcr.microsoft.com/playwright/python:v1.65.2-noble`. Deployed to **Azure Container Apps** (`2 vCPU / 4 GiB`, `min-replicas=0`, `max-replicas=1`) via `just deploy-azure` (Azure Container Registry + local `docker buildx` fallback; no Terraform).

## Hard Rules (Never Violate)
1. **No Docker-in-Docker:** White-Box patching MUST use `git worktree` + local Python subprocess on an ephemeral port. Never invoke `docker` from inside the agent.
2. **No Raw HTML in LLM Prompts:** Always send Playwright's `page.locator("body").aria_snapshot()` (smart-budgeted to 4,000 chars max) plus console/network/layout error summaries. Only capture screenshots on suspected bugs or for live UI streaming—never attach screenshots on every LLM step.
3. **Hard Budget Guardrails in Code:** Enforce `MAX_EXPLORE_STEPS = 12`, `MAX_REPRO_ATTEMPTS = 2`, `MAX_PATCH_ATTEMPTS = 2`, and `MAX_RUN_COST_USD = 0.30` in LangGraph state, plus public-deployment guardrails `MAX_ACTIVE_RUNS = 1` and `MAX_DAILY_COST_USD = 2.00` (HTTP 429) in FastAPI. Abort gracefully if any cap is hit.
4. **Deterministic Verification Only:** A bug is NEVER marked `REPRO_VERIFIED` unless the generated Playwright script exits non-zero (fails on a bug assertion, not syntax/locator errors) on the target from a clean browser context. A patch is NEVER marked `FIX_VERIFIED` unless the exact same script exits zero (passes) AND existing tests pass.
5. **Single-Bug White-Box Scope:** In MVP, White-Box mode patches the first `REPRO_VERIFIED` bug end-to-end and terminates after the human gate. Do not implement multi-bug batch patching.
6. **Human Gate Behavior (MVP):** Approving a patch saves the approved diff in Postgres, marks the finding `APPROVED`, and cleans up the temporary worktree. Do NOT restart the live demo target server in MVP.
7. **Postgres Checkpointer Requirements:** Initialize `AsyncPostgresSaver` / `PostgresSaver` with `autocommit=True`, `row_factory=dict_row`, and `LANGGRAPH_STRICT_MSGPACK=true`.
8. **Zero Unverified Secrets/Dependencies:** Read all keys from `.env` via `pydantic-settings`. Do not add paid third-party services or external SaaS dependencies.

## Repository Layout
```text
chaosqa/
├── AGENTS.md
├── README.md
├── .github/workflows/ci.yml     # Zero-cost pytest CI on push/PR
├── docs/
│   ├── spec.md
│   ├── architecture.md
│   ├── eval-plan.md
│   ├── decisions.md
│   └── roadmap.md
├── backend/
│   ├── app/
│   │   ├── main.py              # FastAPI app, REST/SSE routes, operational caps, static UI
│   │   ├── config.py            # Pydantic settings + step/cost/operational limits
│   │   ├── db.py                # Postgres pool + runs/findings persistence + analytics
│   │   ├── llm.py               # Plain httpx Azure AI Foundry client + retry + USD tracker
│   │   ├── browser/
│   │   │   ├── driver.py        # Playwright Chromium driver, smart ARIA, layout checks, errors
│   │   │   └── runner.py        # Subprocess runner for generated Playwright repro scripts
│   │   ├── agent/
│   │   │   ├── state.py         # LangGraph TypedDict state schema
│   │   │   ├── context.py       # Non-serializable per-run runtime context
│   │   │   ├── events.py        # In-memory SSE event bus with replay from index 0
│   │   │   ├── parsing.py       # Resilient JSON / fenced code block extraction
│   │   │   ├── worktree.py      # git worktree isolation + ephemeral server/pytest runner
│   │   │   ├── graph.py         # StateGraph wiring, conditional edges, interrupt() gate
│   │   │   └── nodes/
│   │   │       ├── explorer.py  # Hypothesis-diff adversarial action & responsive layout loop
│   │   │       ├── reproducer.py# Distill trace -> static lint -> standalone repro -> verify RED
│   │   │       ├── fixer.py     # Locate root cause -> search/replace patch -> apply in worktree
│   │   │       ├── verifier.py  # Boot worktree server -> verify RED->GREEN + pytest
│   │   │       └── human_gate.py# LangGraph interrupt() HITL approval/rejection handler
│   │   └── static/              # Plain HTML + Tailwind CDN + modular Vanilla JS UI
│   │       ├── index.html       # Split-screen Live Console + Analytics views
│   │       ├── styles.css       # Solid dark developer-tool styling
│   │       ├── api.js           # REST + SSE client helpers
│   │       ├── app.js           # Live Console controller, trace, preset/goal chips
│   │       ├── analytics.js     # Run History, KPIs, and Run Inspector view
│   │       ├── charts.js        # Zero-dependency SVG spend/run charts
│   │       ├── findings.js      # Finding cards, RED->GREEN proof strip, .patch export
│   │       ├── diff.js          # Unified diff renderer
│   │       └── ui.js            # Shared DOM/formatting utilities
│   └── tests/                   # Tier 1/2 offline tests + opt-in Tier 3 live evals
├── demo_target/                 # Full-stack FastAPI + SQLite + modular Vanilla JS target app
│   ├── app.py                   # Storefront backend API + SQLite DB + 4 subtle real bugs
│   ├── static/                  # Storefront HTML/Tailwind/JS client making async fetch() calls
│   └── tests/                   # Existing passing pytest suite (must stay green after patches)
├── Dockerfile
├── docker-compose.yml
├── justfile
├── pyproject.toml
└── .env.example
```

## Working Protocol for the Coding Agent
- Build strictly in milestone order (`docs/roadmap.md`). Do not jump to Mode 2 (Fixer/Verifier) until Mode 1 (Explorer + Reproducer) passes its eval gate.
- **Test Before Every Commit:** Always run `just test` (which runs `pytest demo_target/tests` and `pytest backend/tests -m "not live_eval"` at `$0` with zero live LLM calls) and confirm 100% pass **before** making any commit. Never run paid live LLM evals (`live_eval`) as part of routine pre-commit checks.
- Keep `demo_target/` copied and initialized as a standalone git repo under `/tmp/demo_target_repo` at runtime so `git worktree` operates cleanly without dirtying the main repo.
- **Collaborative Handoff:** At the end of every task, briefly report key implementation decisions made, explicitly flag any suboptimal decisions or compromises forced by constraints, and list concrete user actions required (e.g., `.env` values, external accounts, deploys) to proceed to the next step.
- **Atomic Commits:** Split work into small, logical, conventional commits (e.g., infra, target app, backend, tests/docs) rather than one massive commit. Do not push to remote unless asked.
