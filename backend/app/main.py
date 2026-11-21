from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import Any

from fastapi import FastAPI, status
from fastapi.responses import JSONResponse
import httpx

from backend.app.config import Settings, get_settings
from backend.app.db import DatabaseManager

logger = logging.getLogger("chaosqa")

REPO_ROOT = Path(__file__).resolve().parents[2]
BUNDLED_DEMO_TARGET_DIR = REPO_ROOT / "demo_target"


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


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or get_settings()

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        if cfg.langgraph_strict_msgpack:
            os.environ["LANGGRAPH_STRICT_MSGPACK"] = "true"

        db = DatabaseManager(cfg)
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
            application.state.demo_target_process = demo_proc
            application.state.demo_target_repo_path = repo_path
            yield
        finally:
            stop_subprocess(demo_proc)
            await db.close()

    application = FastAPI(
        title="ChaosQA",
        description="Autonomous QA and self-healing agent backend.",
        version="0.1.0",
        lifespan=lifespan,
    )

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

        body: dict[str, Any] = {
            "status": "ok" if healthy else "degraded",
            "postgres": "ok" if postgres_ok else "error",
            "demo_target": "ok" if demo_target_ok else "error",
            "demo_target_repo_initialized": repo_initialized,
            "openrouter_model": cfg.openrouter_model,
            "strict_msgpack": os.environ.get("LANGGRAPH_STRICT_MSGPACK", "").lower() == "true",
        }
        code = status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE
        return JSONResponse(status_code=code, content=body)

    return application


app = create_app()
