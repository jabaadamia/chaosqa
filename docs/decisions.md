# Architecture Decision Log (ADRs)

## ADR-001: Two-Mode Architecture (Black-Box + Single-Bug White-Box)
- **Decision:** Support both URL-only Black-Box bug reproduction and URL+Repo White-Box RED→GREEN patching in one LangGraph workflow, scoped to **1 verified bug per White-Box run** in MVP.
- **Rationale:** Black-Box guarantees the agent works on any arbitrary URL judges suggest; single-bug White-Box delivers a crisp 60–90s live demo climax without multi-patch git conflict overhead.

## ADR-002: `git worktree` + Subprocess Instead of Docker-in-Docker
- **Decision:** Run patched code inside a `/tmp` `git worktree` spawned as a local Python subprocess on an ephemeral port.
- **Rationale:** Google Cloud Run does not support Docker-in-Docker. Subprocess + worktree runs identically on Cloud Run and locally with <2s startup time.

## ADR-003: Playwright `aria_snapshot()` Over Raw HTML or Vision-Every-Step
- **Decision:** Feed truncated accessibility trees to the Explorer LLM; capture screenshots only for live UI streaming and bug evidence.
- **Rationale:** Cuts input tokens by ~10x (2k–4k vs 50k+), keeps full runs around $0.08–$0.12, and produces role-based locators (`get_by_role`) that rarely flake.

## ADR-004: Single Locked Model (Gemini 3.8 Flash) via Plain `httpx` to OpenRouter
- **Decision:** Use Gemini 3.8 Flash (`google/gemini-3.8-flash`, `$0.825 / $4.125` per 1M tokens on OpenRouter) across all nodes via plain `httpx` calls to OpenRouter, identical in dev evals and demo, tracking spend from OpenRouter's explicit `usage.cost` field (with token-rate fallback).
- **Rationale:** Stronger coding/JSON reliability than older Flash models at virtually the same per-run cost (~$0.08–$0.12). Locking one model eliminates demo-day prompt/schema regressions caused by swapping models late. Zero SDK bloat and exact USD tracking.

## ADR-005: Plain HTML + Tailwind CDN + Vanilla JS Served by FastAPI
- **Decision:** Build the split-screen dashboard with plain HTML, Tailwind CDN, and modular Vanilla JS (`EventSource` for SSE), served directly by FastAPI.
- **Rationale:** Single-page UI with 4 live SSE channels is cleaner in ~150 lines of Vanilla JS than HTMX SSE swaps or a separate React build pipeline. Keeps container build fast and CORS-free.

## ADR-006: Full-Stack Bundled Target App (`demo_target/`)
- **Decision:** Bundle a full-stack FastAPI + SQLite + modular Vanilla JS storefront with 4 cross-layer bugs and an existing passing `pytest` suite.
- **Rationale:** Non-trivial full-stack target (Python API, SQLite state, client JS) with zero bot-wall risk and <2s worktree boot time on Cloud Run (avoiding 30–60s Vite rebuilds mid-demo).

## ADR-007: Postgres (Local + Neon Free Tier) & Single-Command Cloud Run Deploy
- **Decision:** Use Docker Postgres 16 locally (`DATABASE_URL`) through Milestones 1–3, and provision Neon Free Tier (`PROD_DATABASE_URL`) + deploy to Cloud Run via a single `gcloud run deploy` command in `justfile` (`--max-instances=1 --no-cpu-throttling`) in Milestone 4 before Eval Freeze.
- **Rationale:** Real Postgres gives production-grade LangGraph checkpointing at $0 while keeping local iteration fast without blocking early agent milestones on cloud account setup. Separating `DATABASE_URL` and `PROD_DATABASE_URL` prevents accidental cross-contamination.

## ADR-008: Human Gate Records Approved Patch in Postgres (No Live Restart in MVP)
- **Decision:** Approving a patch at `interrupt()` persists the approved diff in Postgres, updates status to `APPROVED`, and cleans up the worktree.
- **Rationale:** Proves full LangGraph HITL persistence cleanly without adding process-restart race conditions to the MVP. Live target hot-restart is deferred below the line.

## ADR-009: Lightweight Checkpoints, Playwright Async/Sync Split & `TARGET_URL` Repro Contract
- **Decision:** Keep base64 screenshots out of `AgentState` (stream via buffered-replay SSE and persist bug evidence outside checkpoint state); use `playwright.async_api` in `driver.py` and `playwright.sync_api` + `os.environ.get("TARGET_URL", ...)` in generated repro scripts; auto-reset managed `demo_target` before repro runs without hardcoding `/reset` into generated tests.
- **Rationale:** Prevents LangGraph checkpoint bloat, avoids sync-Playwright-in-asyncio crashes, eliminates async boilerplate in LLM-generated tests, and guarantees Milestone 2 repro scripts run unchanged against Milestone 3's ephemeral worktree servers.
