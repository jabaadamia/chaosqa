# Architecture Decision Log (ADRs)

## ADR-001: Two-Mode Architecture (Black-Box + Single-Bug White-Box)
- **Decision:** Support both URL-only Black-Box bug reproduction and URL+Repo White-Box RED→GREEN patching in one LangGraph workflow, scoped to **1 verified bug per White-Box run** in MVP.
- **Rationale:** Black-Box guarantees the agent works on any arbitrary public URL judges suggest; single-bug White-Box delivers a crisp 30–60s live demo climax without multi-patch git conflict overhead.

## ADR-002: `git worktree` + Subprocess Instead of Docker-in-Docker
- **Decision:** Run patched code inside a `/tmp` `git worktree` spawned as a local Python subprocess on an ephemeral port.
- **Rationale:** Serverless container platforms (Azure Container Apps) do not support Docker-in-Docker. Subprocess + `git worktree` runs identically in cloud and locally with `< 2s` startup time.

## ADR-003: Playwright `aria_snapshot()` Over Raw HTML or Vision-Every-Step
- **Decision:** Feed smart-budgeted accessibility trees (`compose_smart_aria_snapshot`, max 4,000 chars) + visible interactive control summaries to the Explorer LLM; capture screenshots only for live UI streaming and bug evidence.
- **Rationale:** Cuts input tokens by ~10x (2k–4k vs 50k+), keeps full runs around `$0.003–$0.015`, and produces role-based locators (`get_by_role`) that rarely flake.

## ADR-004: Single Locked Model (Azure AI Foundry `gpt-6-luna`) via Plain `httpx`
- **Decision:** Use Azure AI Foundry **GPT-6 Luna** (`gpt-6-luna`, `$0.10` input / `$0.50` output per 1M tokens, `reasoning_effort="low"`) across all nodes via a plain `httpx` client (`LLMClient` in `backend/app/llm.py`), removing earlier multi-provider OpenRouter/Gemini branching once `gpt-6-luna` passed 6/6 live evals.
- **Rationale:** Cuts per-run cost by ~10x compared to earlier OpenRouter Flash estimates while maintaining 6/6 benchmark reliability, zero third-party LLM SDK bloat, automatic URL normalization (`/openai/v1/responses` → `/openai/v1/chat/completions`), and automatic retry on transient `429`/`5xx`/timeouts.

## ADR-005: Plain HTML + Tailwind CDN + Vanilla JS Served by FastAPI
- **Decision:** Build the split-screen Live Console and Analytics dashboard with plain HTML, Tailwind CDN, and modular Vanilla JS (`EventSource` for SSE, custom SVG charts), served directly by FastAPI.
- **Rationale:** Keeps the container image fast to build, eliminates Node/bundler build tooling and CORS complexity, and provides clean control over multi-event SSE streaming and diff/proof rendering.

## ADR-006: Full-Stack Bundled Target App (`demo_target/`)
- **Decision:** Bundle a full-stack FastAPI + SQLite + modular Vanilla JS storefront with 4 cross-layer bugs and an existing passing `pytest` suite, bound to loopback (`127.0.0.1:8081`) inside the container.
- **Rationale:** Non-trivial full-stack target (Python API, SQLite state, async `fetch()` client JS) with zero bot-wall risk, `< 2s` worktree boot time in Azure Container Apps, and no publicly exposed buggy storefront endpoint.

## ADR-007: Postgres (Local + Neon Free Tier) & Azure Container Apps Deploy
- **Decision:** Use Docker Postgres 16 locally (`DATABASE_URL`) for dev/CI, Neon Free Tier PostgreSQL 16 (`PROD_DATABASE_URL`, direct SSL connection) for production persistence, and deploy to **Azure Container Apps** (`2 vCPU / 4 GiB`, `min-replicas=0`, `max-replicas=1`) via `just deploy-azure` (ACR cloud build with automatic local `docker buildx` fallback; `provision-azure-db` retained as an optional Azure Postgres recipe).
- **Rationale:** Real Postgres gives production-grade LangGraph checkpointing at `$0`, avoids `swedencentral` Burstable Postgres `RegionalAllocationFailed` capacity limits, and keeps ChaosQA in its own Azure resource group (`chaosqa-rg`) separate from AI Foundry for clean teardown (`just destroy-azure`).

## ADR-008: Human Gate Records Approved Patch in Postgres (No Live Restart in MVP)
- **Decision:** Approving a patch at `interrupt()` persists the approved diff in Postgres, updates status to `APPROVED`, enables `.patch` download, and cleans up the temporary worktree.
- **Rationale:** Proves full LangGraph HITL persistence cleanly without adding live server restart race conditions to the MVP. Live target hot-restart or GitHub PR creation is deferred to V2.

## ADR-009: Lightweight Checkpoints, Playwright Async/Sync Split & `TARGET_URL` Repro Contract
- **Decision:** Keep base64 screenshots out of `AgentState` (stream via buffered-replay SSE and store bug-evidence screenshot paths under `/tmp/chaosqa_artifacts`); use `playwright.async_api` in `driver.py` and `playwright.sync_api` + `os.environ.get("TARGET_URL", ...)` in generated repro scripts; auto-reset managed `demo_target` before repro runs without hardcoding `/reset` into generated tests.
- **Rationale:** Prevents LangGraph checkpoint bloat, avoids sync-Playwright-in-asyncio crashes, eliminates async boilerplate in LLM-generated tests, and guarantees Black-Box repro scripts run unchanged against White-Box ephemeral worktree servers.

## ADR-010: Deterministic Responsive Layout Geometry Checks Over Vision-LLM Critique
- **Decision:** Add a `resize` action (`mobile` 390×844 / `tablet` / `desktop` / `WxH`) paired with deterministic DOM geometry telemetry (`_collect_layout_anomalies`: horizontal overflow > 8px, off-screen clipped controls, overlapping interactive buttons) rather than sending every screenshot to a multimodal LLM.
- **Rationale:** Catches real responsive mobile UI bugs deterministically at near-zero token cost and enables objective, non-flaky Playwright assertions (`scrollWidth <= innerWidth + 8`) that verify RED reliably.

## ADR-011: Public Demo Guardrails Without Login Wall
- **Decision:** Keep the Demo Day dashboard open without user authentication so judges can inspect Analytics and launch runs immediately, while protecting Azure credits via `MAX_ACTIVE_RUNS=1` and `MAX_DAILY_COST_USD=2.00` (enforced with `HTTP 429`) alongside per-run step and cost caps.
- **Rationale:** Eliminates login friction during demos and grading while strictly capping worst-case concurrency and 24-hour spend.
