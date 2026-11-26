from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any, Literal
import uuid

from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel, Field, field_validator
from sse_starlette.sse import EventSourceResponse

from backend.app.agent.events import RunEventBus
from backend.app.agent.graph import resume_agent_decision, run_agent
from backend.app.agent.worktree import remove_worktree
from backend.app.browser.runner import is_managed_demo_target
from backend.app.config import Settings, get_settings
from backend.app.db import DatabaseManager
from backend.app.llm import LLMClient

logger = logging.getLogger("chaosqa")

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLED_DEMO_TARGET_DIR = REPO_ROOT / "demo_target"
DASHBOARD_STATIC_DIR = Path(__file__).resolve().parent / "static"


class RevalidatingStaticFiles(StaticFiles):
    """Serve static assets with Cache-Control: no-cache so browsers always revalidate ETag."""

    async def get_response(self, path: str, scope: Any) -> Any:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


class CreateRunRequest(BaseModel):
    target_url: str = Field(..., min_length=1)
    goal: str = Field(default="")
    mode: Literal["blackbox", "whitebox"] = Field(default="blackbox")
    repo_path: str | None = Field(default=None)
    stop_on_first_bug: bool = Field(default=False)

    @field_validator("target_url")
    @classmethod
    def validate_target_url(cls, v: str) -> str:
        url = v.strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            raise ValueError("target_url must start with http:// or https://")
        return url


class DecisionRequest(BaseModel):
    finding_id: str = Field(..., min_length=1)
    decision: Literal["approve", "reject"]


def _serialize_row(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in row.items():
        if isinstance(val, datetime):
            out[key] = val.isoformat()
        else:
            out[key] = val
    return out


def init_demo_target_repo(
    source_dir: Path = BUNDLED_DEMO_TARGET_DIR,
    target_repo_dir: Path = Path("/tmp/demo_target_repo"),
) -> Path:
    """Copy demo_target/ into a clean standalone git repo for isolated git worktree patching."""
    git_dir = target_repo_dir / ".git"
    if git_dir.exists():
        return target_repo_dir

    if target_repo_dir.exists():
        shutil.rmtree(target_repo_dir)

    shutil.copytree(
        source_dir,
        target_repo_dir,
        ignore=shutil.ignore_patterns(
            "__pycache__",
            ".pytest_cache",
            "*.pyc",
            "*.pyo",
            "*.db",
            "*.db-shm",
            "*.db-wal",
        ),
    )

    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "ChaosQA",
        "GIT_AUTHOR_EMAIL": "chaosqa@local",
        "GIT_COMMITTER_NAME": "ChaosQA",
        "GIT_COMMITTER_EMAIL": "chaosqa@local",
    }
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=target_repo_dir,
        check=True,
        capture_output=True,
        text=True,
        env=git_env,
    )
    subprocess.run(
        ["git", "config", "user.name", "ChaosQA"],
        cwd=target_repo_dir,
        check=True,
        capture_output=True,
        text=True,
        env=git_env,
    )
    subprocess.run(
        ["git", "config", "user.email", "chaosqa@local"],
        cwd=target_repo_dir,
        check=True,
        capture_output=True,
        text=True,
        env=git_env,
    )
    subprocess.run(
        ["git", "add", "."],
        cwd=target_repo_dir,
        check=True,
        capture_output=True,
        text=True,
        env=git_env,
    )
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=target_repo_dir,
        check=True,
        capture_output=True,
        text=True,
        env=git_env,
    )
    return target_repo_dir


def start_demo_target_subprocess(
    repo_dir: Path,
    host: str,
    port: int,
    db_path: Path = Path("/tmp/demo_target_live.db"),
) -> subprocess.Popen[bytes]:
    """Launch the bundled demo_target storefront as an isolated background subprocess."""
    env = {
        **os.environ,
        "DEMO_TARGET_DB_PATH": str(db_path),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app:app",
            "--host",
            host,
            "--port",
            str(port),
        ],
        cwd=str(repo_dir),
        env=env,
    )


async def wait_for_demo_target(port: int, timeout_seconds: float = 15.0) -> bool:
    url = f"http://127.0.0.1:{port}/health"
    deadline = time.monotonic() + timeout_seconds
    async with httpx.AsyncClient(timeout=2.0) as client:
        while time.monotonic() < deadline:
            try:
                res = await client.get(url)
                if res.status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.25)
    return False


def stop_subprocess(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def create_app(
    settings: Settings | None = None,
    *,
    llm_factory: Callable[[Settings], LLMClient] | None = None,
) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        if cfg.langgraph_strict_msgpack:
            os.environ["LANGGRAPH_STRICT_MSGPACK"] = "true"

        db = DatabaseManager(cfg)
        events = RunEventBus()
        demo_proc: subprocess.Popen[bytes] | None = None
        repo_path = Path(cfg.demo_target_repo_path)

        try:
            if cfg.manage_demo_target:
                init_demo_target_repo(BUNDLED_DEMO_TARGET_DIR, repo_path)
                demo_proc = start_demo_target_subprocess(
                    repo_path,
                    host=cfg.demo_target_host,
                    port=cfg.demo_target_port,
                )
                ready = await wait_for_demo_target(cfg.demo_target_port)
                if not ready:
                    raise RuntimeError(
                        f"Bundled demo_target failed to respond on port {cfg.demo_target_port}"
                    )

            await db.init()

            application.state.settings = cfg
            application.state.db = db
            application.state.events = events
            application.state.llm_factory = llm_factory
            application.state.demo_target_process = demo_proc
            application.state.demo_target_repo_path = repo_path
            yield
        finally:
            await events.cancel_all()
            stop_subprocess(demo_proc)
            await db.close()

    application = FastAPI(
        title="ChaosQA",
        description="Autonomous QA and self-healing agent backend.",
        version="0.2.0",
        lifespan=lifespan,
    )

    def _get_db() -> DatabaseManager:
        db: DatabaseManager | None = getattr(application.state, "db", None)
        if db is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Database is not initialized",
            )
        return db

    def _get_events() -> RunEventBus:
        events: RunEventBus | None = getattr(application.state, "events", None)
        if events is None:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Event bus is not initialized",
            )
        return events

    @application.get("/health")
    async def health() -> JSONResponse:
        db: DatabaseManager | None = getattr(application.state, "db", None)
        repo_path: Path = getattr(
            application.state,
            "demo_target_repo_path",
            Path(cfg.demo_target_repo_path),
        )

        postgres_ok = False
        if db is not None:
            try:
                postgres_ok = await db.ping()
            except Exception as exc:
                logger.warning("Postgres health check failed: %s", exc)

        demo_target_ok = False
        if cfg.manage_demo_target:
            try:
                async with httpx.AsyncClient(timeout=2.0) as client:
                    res = await client.get(f"http://127.0.0.1:{cfg.demo_target_port}/health")
                    demo_target_ok = res.status_code == 200
            except httpx.HTTPError:
                demo_target_ok = False
        else:
            demo_target_ok = True

        repo_initialized = (repo_path / ".git").exists()
        healthy = postgres_ok and demo_target_ok and (
            repo_initialized if cfg.manage_demo_target else True
        )

        demo_public_host = (
            "127.0.0.1" if cfg.demo_target_host in ("0.0.0.0", "::", "") else cfg.demo_target_host
        )
        body: dict[str, Any] = {
            "status": "ok" if healthy else "degraded",
            "postgres": "ok" if postgres_ok else "error",
            "demo_target": "ok" if demo_target_ok else "error",
            "demo_target_url": f"http://{demo_public_host}:{cfg.demo_target_port}",
            "demo_target_repo_initialized": repo_initialized,
            "llm_provider": cfg.resolved_llm_provider(),
            "llm_model": cfg.resolved_llm_model(),
            "max_active_runs": cfg.max_active_runs,
            "max_daily_cost_usd": cfg.max_daily_cost_usd,
            "strict_msgpack": os.environ.get("LANGGRAPH_STRICT_MSGPACK", "").lower() == "true",
        }
        code = status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE
        return JSONResponse(status_code=code, content=body)

    @application.post("/api/runs", status_code=status.HTTP_201_CREATED)
    async def create_run(req: CreateRunRequest) -> dict[str, Any]:
        db = _get_db()
        events = _get_events()

        if cfg.max_active_runs > 0 and events.active_task_count() >= cfg.max_active_runs:
            unit = "run" if cfg.max_active_runs == 1 else "runs"
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Another QA run is already in progress (limit: {cfg.max_active_runs} active {unit}). "
                    "Wait for it to finish or stop it before starting a new run."
                ),
            )

        is_demo = is_managed_demo_target(req.target_url, cfg.demo_target_port)
        if is_demo and events.has_active_exclusive("demo_target"):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    "Another Demo Storefront run is already in progress. "
                    "Wait ~30s for it to finish, or test a custom Black-Box URL in parallel."
                ),
            )

        if cfg.max_daily_cost_usd > 0:
            daily_spend = await db.get_daily_spend_usd()
            if daily_spend >= cfg.max_daily_cost_usd:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=(
                        f"Daily LLM spend cap reached (${daily_spend:.2f} / ${cfg.max_daily_cost_usd:.2f}). "
                        "Reset or raise MAX_DAILY_COST_USD to continue."
                    ),
                )

        run_id = f"run_{uuid.uuid4().hex[:12]}"
        thread_id = f"thread_{run_id}"
        repo_path = req.repo_path
        if req.mode == "whitebox" and not repo_path:
            repo_path = cfg.demo_target_repo_path

        await db.create_run(
            run_id=run_id,
            thread_id=thread_id,
            mode=req.mode,
            target_url=req.target_url,
            repo_path=repo_path,
            goal=req.goal,
            status="running",
        )
        events.create_channel(run_id)

        factory: Callable[[Settings], LLMClient] | None = getattr(
            application.state, "llm_factory", None
        )
        llm_client = factory(cfg) if factory is not None else None

        async def _runner() -> None:
            try:
                await run_agent(
                    run_id=run_id,
                    thread_id=thread_id,
                    target_url=req.target_url,
                    settings=cfg,
                    events=events,
                    db=db,
                    llm_client=llm_client,
                    mode=req.mode,
                    repo_path=repo_path,
                    goal=req.goal,
                    stop_on_first_bug=req.stop_on_first_bug,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unhandled error in background run %s", run_id)

        task = asyncio.create_task(_runner(), name=f"chaosqa-{run_id}")
        events.register_task(
            run_id,
            task,
            exclusive_key="demo_target" if is_demo else None,
        )

        return {
            "run_id": run_id,
            "thread_id": thread_id,
            "status": "running",
        }

    @application.get("/api/runs")
    async def list_runs(limit: int = 50) -> dict[str, Any]:
        db = _get_db()
        rows = await db.list_runs(limit=max(1, min(limit, 200)))
        return {"runs": [_serialize_row(r) for r in rows]}

    @application.get("/api/analytics")
    async def get_analytics(days: int = 14) -> dict[str, Any]:
        db = _get_db()
        data = await db.get_analytics(days=days)
        data["recent_runs"] = [_serialize_row(r) for r in data["recent_runs"]]
        return data

    @application.get("/api/runs/{run_id}")
    async def get_run(run_id: str) -> dict[str, Any]:
        db = _get_db()
        run = await db.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
        findings = await db.list_findings(run_id)
        action_history = await db.get_run_trace(run["thread_id"])
        result = _serialize_row(run)
        result["findings"] = [_serialize_row(f) for f in findings]
        result["action_history"] = action_history
        return result

    @application.post("/api/runs/{run_id}/stop")
    async def stop_run(run_id: str) -> dict[str, Any]:
        db = _get_db()
        events = _get_events()
        run = await db.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")

        cancelled = await events.cancel(run_id)
        if cancelled or run["status"] == "awaiting_approval":
            wt_path = Path(f"/tmp/chaosqa_wt_{run_id}")
            if wt_path.exists():
                remove_worktree(
                    Path(run.get("repo_path") or cfg.demo_target_repo_path),
                    wt_path,
                )
            await db.update_run(run_id, status="cancelled", error="Run cancelled by user")
            await events.emit(run_id, "done", {"run_id": run_id, "status": "cancelled"})
            await events.close(run_id)
            return {"run_id": run_id, "status": "cancelled", "cancelled": True}

        return {"run_id": run_id, "status": run["status"], "cancelled": False}

    @application.post("/api/runs/{run_id}/decision")
    async def decide_run(run_id: str, req: DecisionRequest) -> dict[str, Any]:
        db = _get_db()
        events = _get_events()
        run = await db.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
        if run["status"] != "awaiting_approval":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Run is not awaiting approval (current status: {run['status']})",
            )

        findings = await db.list_findings(run_id)
        matching = [f for f in findings if f["id"] == req.finding_id]
        if not matching:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Finding {req.finding_id} not found for run {run_id}",
            )

        final_state = await resume_agent_decision(
            run_id=run_id,
            thread_id=run["thread_id"],
            decision=req.decision,
            settings=cfg,
            events=events,
            db=db,
        )
        updated_findings = await db.list_findings(run_id)
        updated_finding = next(
            (f for f in updated_findings if f["id"] == req.finding_id),
            matching[0],
        )
        return {
            "run_id": run_id,
            "finding_id": req.finding_id,
            "decision": req.decision,
            "finding_status": updated_finding["status"],
            "run_status": "failed" if final_state.get("error") else "completed",
        }

    @application.get("/api/runs/{run_id}/findings/{finding_id}/screenshot")
    async def get_finding_screenshot(run_id: str, finding_id: str) -> FileResponse:
        db = _get_db()
        findings = await db.list_findings(run_id)
        finding = next((f for f in findings if f["id"] == finding_id), None)
        if finding is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Finding not found")
        evidence = finding.get("evidence") or {}
        shot_str = evidence.get("screenshot_path") if isinstance(evidence, dict) else None
        if not shot_str:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Screenshot not available")
        artifacts_root = Path("/tmp/chaosqa_artifacts").resolve()
        shot_path = Path(shot_str).resolve()
        try:
            shot_path.relative_to(artifacts_root)
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid screenshot path") from exc
        if not shot_path.is_file():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Screenshot file expired")
        return FileResponse(shot_path, media_type="image/jpeg")

    @application.get("/api/runs/{run_id}/stream")
    async def stream_run(run_id: str, request: Request) -> EventSourceResponse:
        db = _get_db()
        events = _get_events()

        if not events.has_channel(run_id):
            run = await db.get_run(run_id)
            if run is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
            findings = await db.list_findings(run_id)

            async def _historical_gen():
                for idx, finding in enumerate(findings):
                    yield {
                        "event": "finding",
                        "id": str(idx),
                        "data": json.dumps(
                            {
                                "seq": idx,
                                "type": "finding",
                                "payload": _serialize_row(finding),
                            }
                        ),
                    }
                if run["status"] == "awaiting_approval":
                    pending = next(
                        (f for f in reversed(findings) if f["status"] == "fix_verified"),
                        findings[-1] if findings else None,
                    )
                    if pending is not None:
                        yield {
                            "event": "interrupt",
                            "id": str(len(findings)),
                            "data": json.dumps(
                                {
                                    "seq": len(findings),
                                    "type": "interrupt",
                                    "payload": {
                                        "run_id": run_id,
                                        "finding_id": pending["id"],
                                        "title": pending["title"],
                                        "summary": pending["summary"],
                                        "patch_diff": pending.get("patch_diff"),
                                        "verify_output": pending.get("verify_output"),
                                    },
                                }
                            ),
                        }
                        return
                yield {
                    "event": "done",
                    "id": str(len(findings)),
                    "data": json.dumps(
                        {
                            "seq": len(findings),
                            "type": "done",
                            "payload": {
                                "run_id": run_id,
                                "status": run["status"],
                                "step_count": run["step_count"],
                                "total_cost_usd": run["total_cost_usd"],
                                "error": run.get("error"),
                            },
                        }
                    ),
                }

            return EventSourceResponse(
                _historical_gen(),
                ping=15,
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        async def _live_gen():
            async for event in events.subscribe(run_id):
                if await request.is_disconnected():
                    break
                yield {
                    "event": event["type"],
                    "id": str(event["seq"]),
                    "data": json.dumps(event),
                }

        return EventSourceResponse(
            _live_gen(),
            ping=15,
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @application.get("/", include_in_schema=False)
    @application.get("/analytics", include_in_schema=False)
    @application.get("/history", include_in_schema=False)
    async def dashboard() -> FileResponse:
        return FileResponse(
            DASHBOARD_STATIC_DIR / "index.html",
            media_type="text/html",
            headers={"Cache-Control": "no-cache"},
        )

    application.mount(
        "/static",
        RevalidatingStaticFiles(directory=str(DASHBOARD_STATIC_DIR)),
        name="static",
    )

    return application


app = create_app()
