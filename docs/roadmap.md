# Build Roadmap

## Milestone 1 — Foundation & Bundled Target (Sat Nov 21 – Sun Nov 22) ✅
- Initialized `pyproject.toml` (`uv`), `.env.example`, `.gitignore`, `Dockerfile`, `docker-compose.yml` (app + local Postgres 16), `.github/workflows/ci.yml`, and `justfile`.
- Built full-stack `demo_target/` ("Tbilisi Brew & Gear" — FastAPI + SQLite + modular Vanilla JS) with 4 planted cross-layer bugs, `/health`, `POST /reset`, and passing baseline `pytest` suite.
- Implemented `db.py` (Postgres pool + `runs`/`findings` tables + `langgraph-checkpoint-postgres` setup), `llm.py` (`httpx` LLM client + USD tracker), and `main.py` (`/health` + managed `demo_target` subprocess on `127.0.0.1:8081` + `/tmp/demo_target_repo` git init).
- **Gate:** Passed — `just up` boots cleanly with Postgres 16 + Chromium; `just test` green.

## Milestone 2 — Mode 1: Black-Box Explorer & Reproducer (Mon Nov 23 – Tue Nov 24) ✅
- Implemented `browser/driver.py` (`playwright.async_api` Chromium, smart-budgeted `aria_snapshot()` capped at 4,000 chars, first-party console/`pageerror`/HTTP capture, resilient role/label fallback, `scroll` + `resize` presets + deterministic layout geometry checks, live JPEG screenshot bytes).
- Implemented `browser/runner.py` (subprocess runner for standalone `playwright.sync_api` `pytest` scripts with `TARGET_URL` env injection, static pre-flight linter, 45s timeout, assertion-vs-syntax classification, and automatic `POST /reset` when targeting bundled `demo_target`).
- Built `explorer` and `reproducer` LangGraph nodes (hypothesis-diff verification loop, baseline vs. interaction error separation, distinct multi-finding IDs, deduplication, `action="done"` early stop).
- Added REST & Envoy-safe buffered-replay SSE endpoints (`POST /api/runs`, `GET /api/runs`, `GET /api/runs/{id}`, `GET /api/runs/{id}/stream`, `POST /api/runs/{id}/stop`, screenshot serving).
- **Gate:** Passed — `EVAL-01`, `EVAL-02`, `EVAL-03`, and `EVAL-06` all pass on `gpt-6-luna`.

## Milestone 3 — Mode 2: White-Box Fixer, Verifier & HITL Gate (Wed Nov 25) ✅
- Implemented `fixer` node (backend `.py` and frontend `.js` file discovery, search-and-replace edits with full-stack UI error recovery guidance, `git worktree` isolation, unified diff capture).
- Implemented `verifier` node (boots patched worktree on ephemeral port with isolated `DEMO_TARGET_DB_PATH`, re-runs Playwright repro script via `TARGET_URL` to GREEN, runs `demo_target/tests`, clean teardown).
- Wired `human_gate` node using LangGraph `interrupt()` and `POST /api/runs/{id}/decision` resume endpoint (persists approved diff in Postgres, cleans up worktree).
- Standardized LLM provider layer cleanly on Azure AI Foundry (`gpt-6-luna`, `$0.10 / $0.50` per 1M).
- **Gate:** Passed — `EVAL-04` & `EVAL-05` pass `RED → Patch → GREEN + Pytest GREEN` and pause/resume cleanly via API (**6/6 live evals passing**).

## Milestone 4 — Split-Screen Dashboard UI, Analytics & Azure Deploy (Wed Nov 25) ✅
- Built `backend/app/static/` (plain HTML + Tailwind CDN + modular Vanilla JS served by FastAPI):
  - Split-screen **Live Console** (preset toggle, Black-Box quick-goal chips, live browser viewport stream, Execution Trace with `expected`/`observed` diff, Findings with `RED → GREEN` proof strip, copy/download `.py` repro + `.patch` diff, Approve/Reject HITL buttons).
  - **Analytics** view (`/analytics` — run KPIs, SVG spend/run charts, run history table, and Run Inspector).
- Added operational guardrails (`MAX_ACTIVE_RUNS=1`, `MAX_DAILY_COST_USD=2.00`) and Envoy-safe SSE keepalive/no-buffering headers.
- Provisioned **Neon Free Tier PostgreSQL 16** (`PROD_DATABASE_URL`) and deployed to **Azure Container Apps** (`just deploy-azure`):
  - Live URL: `https://chaosqa.delightfulpebble-c6d35f7e.swedencentral.azurecontainerapps.io/`
- **Gate:** Passed — 60/60 offline tests green (`just test`) and live Azure Container Apps deployment verified.

## Milestone 5 — Final Verification & Rehearsal (Thu Nov 26 – Fri Nov 27)
- Seed 2–3 clean showcase runs on the live Azure Container Apps URL (1 White-Box approved run + 1–2 Black-Box runs) so Analytics displays real cloud telemetry.
- Push final commits to `origin/main` and verify green GitHub Actions CI.
- Record a 90-second backup video of the live run in case of demo-day Wi-Fi outage.
- **Cut-Line Rule:** Freeze core features by Friday 18:00. Only bug fixes and prompt polish after that.

## Demo Day (Sat Nov 28)
- Run 2 full rehearsals of the 6-minute live flow (Act 1: White-Box `RED → GREEN` + HITL on bundled target; Act 2: Black-Box on a live public URL including mobile responsive check).
- Warm up the Azure Container Apps URL (`/health`) and keep local `just up` ready as fallback 30 minutes before the presentation.

---

## Post-MVP / V2 Scaling Roadmap
1. **Arbitrary GitHub Repo White-Box (Sandboxed Runners):** Replace the local `git worktree` subprocess runner with an ephemeral isolated sandbox (GitHub Actions runner or E2B/Modal microVM) driven by a repo `devcontainer.json` or `start_cmd`/`test_cmd`, avoiding untrusted RCE while supporting polyglot stacks.
2. **GitHub PR Integration:** On Human Gate approval, open a draft Pull Request directly on GitHub with the verified Playwright regression test and minimal diff.
3. **Durable Screenshot Storage:** Persist finding evidence JPEGs in PostgreSQL or Azure Blob Storage so historical Analytics screenshots survive container scale-to-zero restarts.
4. **Multi-Bug White-Box Loop:** Continue hunting and patching additional verified bugs after the first patch is approved.
5. **Downloadable Trace Bundle:** Export screenshot + Playwright `.py` test + `.patch` + console/HTTP logs as a single `.zip` archive.
