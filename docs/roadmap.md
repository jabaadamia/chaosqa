# Build Roadmap 

## Milestone 1 — Foundation & Bundled Target (Sat Nov 21 – Sun Nov 22) ✅
- Initialize `pyproject.toml` (`uv`), `.env.example`, `.gitignore`, `Dockerfile`, `docker-compose.yml` (app + local Postgres 16), and `justfile` (`dev`, `up`, `down`, `clean`, `logs`, `test`, `reset-target`, `deploy`).
- Verify exact OpenRouter model slug for Gemini 3.8 Flash (`google/gemini-3.8-flash`) and lock it in `.env.example` and `config.py`.
- Build full-stack `demo_target/` ("Tbilisi Brew & Gear" — FastAPI + SQLite + modular Vanilla JS) with the 4 bugs, `/health`, `POST /reset`, and passing baseline `pytest` suite.
- Implement `db.py` (Postgres pool + `runs`/`findings` tables + `langgraph-checkpoint-postgres` setup), `llm.py` (`httpx` OpenRouter client + explicit `usage.cost` tracker), and minimal `main.py` (`/health` + managed `demo_target` subprocess on port 8081 + `/tmp/demo_target_repo` git init).
- **Gate:** `docker compose up` starts cleanly with Postgres 16 + Chromium; `pytest demo_target/tests` and Tier 1 unit tests pass.

## Milestone 2 — Mode 1: Black-Box Explorer & Reproducer (Mon Nov 23 – Tue Nov 24)
- Implement `browser/driver.py` (`playwright.async_api` Chromium, `aria_snapshot()` capped at 4,000 chars, console/`pageerror`/HTTP capture, resilient role/label fallback, live screenshot bytes).
- Implement `browser/runner.py` (subprocess runner for standalone `playwright.sync_api` `pytest` scripts with `TARGET_URL` env injection, 30s timeout, assertion-vs-syntax classification, and automatic `POST /reset` when targeting bundled `demo_target`).
- Build `explorer` and `reproducer` LangGraph nodes (lightweight checkpoint state without base64 images, finding deduplication, `action="done"` early stop, generous `max_tokens` for Gemini 3.8 Flash reasoning headroom).
- Add REST & buffered-replay SSE streaming endpoints (`POST /api/runs`, `GET /api/runs`, `GET /api/runs/{id}`, `GET /api/runs/{id}/stream`, `POST /api/runs/{id}/stop`).
- Add Tier 1 (`test_aria_truncation.py`, `test_repro_runner.py`), Tier 2 (`test_graph_blackbox.py`), and Tier 3 (`eval_benchmark.py` for `EVAL-01`–`EVAL-03`) tests.
- **Gate:** ChaosQA finds and deterministically reproduces (`REPRO_VERIFIED [RED]`) Bugs A, B, and C on `demo_target` (`EVAL-01` to `EVAL-03` pass at `< $0.10`/run).

## Milestone 3 — Mode 2: White-Box Fixer, Verifier & HITL Gate (Wed Nov 25)
- Implement `fixer` node (file discovery across `.py` and `.js`, search-and-replace edits, `git worktree` creation, unified diff capture).
- Implement `verifier` node (boot patched worktree on ephemeral port with isolated `DEMO_TARGET_DB_PATH`, re-run Playwright repro script via `TARGET_URL` to GREEN, run `demo_target/tests`, clean teardown).
- Wire `human_gate` node using LangGraph `interrupt()` and `POST /api/runs/{id}/decision` resume endpoint (persists approved diff in Postgres, cleans up worktree).
- Add Tier 1 (`test_worktree_patcher.py`), Tier 2 (`test_graph_whitebox_hitl.py`), and Tier 3 (`EVAL-04` & `EVAL-05`) tests.
- **Gate:** End-to-end White-Box runs (`EVAL-04` & `EVAL-05`) go RED → GREEN and pause/resume cleanly via API.

## Milestone 4 — Split-Screen Dashboard UI & Cloud Run Deploy (Thu Nov 26)
- Build `backend/app/static/` (plain HTML + Tailwind CDN + Vanilla JS served by FastAPI):
  - Launch bar (preset toggle, URL/goal inputs, Run + Stop buttons, live cost/step badge, past-runs drawer).
  - Left pane: live browser frame stream (`EventSource` with replay) + LangGraph node/action trace.
  - Right pane: finding status badges, copyable Playwright repro script, unified diff viewer, Approve/Reject HITL buttons.
- Provision Neon Free Postgres (`PROD_DATABASE_URL`) and execute Cloud Run deployment (`just deploy`) to verify Chromium, Neon SSL, worktree subprocess boot, and SSE streaming in production.
- **Gate:** Full demo flow works end-to-end from the browser (locally and on Cloud Run) with zero terminal intervention.

## Milestone 5 — Eval Freeze & Rehearsal (Fri Nov 27)
- Run full Tier 3 benchmark (`EVAL-01` to `EVAL-06`) against the deployed Cloud Run URL and verify latency (<90s) and cost (<= $0.15/run).
- Record a 90-second backup video of the live run in case of demo-day Wi-Fi outage.
- **Cut-Line Rule:** Freeze core features by Friday 18:00. Only bug fixes and prompt polish after that.

## Demo Day (Sat Nov 28)
- Run 2 full rehearsals of the 6-minute live flow (Act 1: White-Box RED→GREEN + HITL on bundled target; Act 2: Black-Box on a live audience/public URL).
- Verify both the Cloud Run URL and local `docker compose up` fallback are warm 30 minutes before the call.

---

## Below the Line (Only If Ahead of Schedule on Fri Nov 27)
1. **Live Target Patch Apply & Restart:** On clicking Approve Patch, apply the diff to `/tmp/demo_target_repo` and restart port 8081 so the live app immediately reflects the fix.
2. **Local Django + Vite/React Smoke Test:** Run ChaosQA locally in Mode 1 (Black-Box) against your local Django + React e-commerce app (`http://localhost:5173`) to capture a real unseen bug.
3. **Downloadable Trace Bundle:** Zip screenshot + Playwright test + console logs into a single `.zip` download button.
4. **Multi-Bug Loop:** Allow White-Box mode to continue hunting for a second bug after the first patch is approved.
