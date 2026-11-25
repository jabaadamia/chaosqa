from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
import pytest

from backend.app.agent.events import RunEventBus
from backend.app.agent.graph import run_blackbox_agent
from backend.app.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_TARGET_DIR = REPO_ROOT / "demo_target"

pytestmark = pytest.mark.live_eval


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def live_demo_target(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, int]:
    port = _free_port()
    db_path = tmp_path_factory.mktemp("live_eval_demo") / "demo.db"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(DEMO_TARGET_DIR),
        env={
            **os.environ,
            "DEMO_TARGET_DB_PATH": str(db_path),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 15.0
        ready = False
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"{base_url}/health", timeout=1.0).status_code == 200:
                    ready = True
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
        assert ready, "demo_target failed to start for Tier 3 eval benchmark"
        yield base_url, port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _live_settings(demo_port: int) -> Settings:
    settings = Settings(
        demo_target_port=demo_port,
        manage_demo_target=False,
    )
    if not settings.azure_openai_api_key or not settings.azure_openai_base_url:
        pytest.skip("AZURE_OPENAI_API_KEY and AZURE_OPENAI_BASE_URL are required for Tier 3 live_eval tests")
    return settings


async def test_eval_01_blackbox_bug_a_promo_code_500(live_demo_target: tuple[str, int]) -> None:
    """EVAL-01: Black-Box finds Bug A (HTTP 500 promo crash), REPRO_VERIFIED [RED], cost < $0.10."""
    base_url, port = live_demo_target
    settings = _live_settings(port)
    events = RunEventBus()

    result = await run_blackbox_agent(
        run_id="eval_01_bug_a",
        thread_id="thread_eval_01",
        target_url=base_url,
        settings=settings,
        events=events,
        mode="blackbox",
        goal="Test promo codes at checkout",
        stop_on_first_bug=True,
    )

    verified = [f for f in result["findings"] if f["status"] == "repro_verified"]
    print(
        f"\n[EVAL-01] steps={result['step_count']} cost=${result['total_cost_usd']:.5f} "
        f"verified={len(verified)} titles={[f['title'] for f in verified]}"
    )
    assert verified, f"Expected REPRO_VERIFIED finding for Bug A, got: {result['findings']}"
    assert verified[0]["category"] == "http_500"
    assert result["total_cost_usd"] < 0.10, f"Cost ${result['total_cost_usd']:.4f} exceeded $0.10"


async def test_eval_02_blackbox_bug_b_empty_cart_checkout(live_demo_target: tuple[str, int]) -> None:
    """EVAL-02: Black-Box finds Bug B (JS console TypeError on empty cart), REPRO_VERIFIED [RED], cost < $0.10."""
    base_url, port = live_demo_target
    settings = _live_settings(port)
    events = RunEventBus()

    result = await run_blackbox_agent(
        run_id="eval_02_bug_b",
        thread_id="thread_eval_02",
        target_url=base_url,
        settings=settings,
        events=events,
        mode="blackbox",
        goal="Try checking out with an empty cart.",
        stop_on_first_bug=True,
    )

    verified = [f for f in result["findings"] if f["status"] == "repro_verified"]
    print(
        f"\n[EVAL-02] steps={result['step_count']} cost=${result['total_cost_usd']:.5f} "
        f"verified={len(verified)} titles={[f['title'] for f in verified]}"
    )
    assert verified, f"Expected REPRO_VERIFIED finding for Bug B, got: {result['findings']}"
    assert verified[0]["category"] == "console_error"
    assert result["total_cost_usd"] < 0.10, f"Cost ${result['total_cost_usd']:.4f} exceeded $0.10"


async def test_eval_03_blackbox_bug_c_negative_quantity(live_demo_target: tuple[str, int]) -> None:
    """EVAL-03: Black-Box finds Bug C (negative quantity produces negative total), REPRO_VERIFIED [RED], cost < $0.10."""
    base_url, port = live_demo_target
    settings = _live_settings(port)
    events = RunEventBus()

    result = await run_blackbox_agent(
        run_id="eval_03_bug_c",
        thread_id="thread_eval_03",
        target_url=base_url,
        settings=settings,
        events=events,
        mode="blackbox",
        goal="Test edge-case item quantities in cart",
        stop_on_first_bug=True,
    )

    verified = [f for f in result["findings"] if f["status"] == "repro_verified"]
    print(
        f"\n[EVAL-03] steps={result['step_count']} cost=${result['total_cost_usd']:.5f} "
        f"verified={len(verified)} titles={[f['title'] for f in verified]}"
    )
    assert verified, f"Expected REPRO_VERIFIED finding for Bug C, got: {result['findings']}"
    assert result["total_cost_usd"] < 0.10, f"Cost ${result['total_cost_usd']:.4f} exceeded $0.10"


async def test_eval_04_whitebox_bug_a_red_to_green_hitl(
    live_demo_target: tuple[str, int],
    tmp_path: Path,
) -> None:
    """EVAL-04: White-Box Bug A full RED -> Patch -> GREEN + pytest green + pauses at interrupt(), cost < $0.15."""
    from langgraph.checkpoint.memory import MemorySaver

    from backend.app.agent.graph import run_agent
    from backend.app.agent.worktree import remove_worktree
    from backend.app.main import BUNDLED_DEMO_TARGET_DIR, init_demo_target_repo

    base_url, port = live_demo_target
    repo_dir = init_demo_target_repo(BUNDLED_DEMO_TARGET_DIR, tmp_path / "repo_eval04")
    settings = _live_settings(port)
    events = RunEventBus()

    class _MemDB:
        checkpointer = MemorySaver()

        async def update_run(self, *args, **kwargs):
            return None

        async def upsert_finding(self, *args, **kwargs):
            return None

    try:
        result = await run_agent(
            run_id="eval_04_wb_bug_a",
            thread_id="thread_eval_04",
            target_url=base_url,
            settings=settings,
            events=events,
            db=_MemDB(),  # type: ignore[arg-type]
            mode="whitebox",
            repo_path=str(repo_dir),
            goal="Test promo codes at checkout",
        )
        fixed = [f for f in result["findings"] if f["status"] == "fix_verified"]
        print(
            f"\n[EVAL-04] steps={result['step_count']} cost=${result['total_cost_usd']:.5f} "
            f"fixed={len(fixed)} interrupt={'__interrupt__' in result}"
        )
        assert fixed, f"Expected FIX_VERIFIED finding for Bug A, got: {result['findings']}"
        assert "__interrupt__" in result
        assert result["total_cost_usd"] < 0.15
    finally:
        remove_worktree(repo_dir, Path("/tmp/chaosqa_wt_eval_04_wb_bug_a"))


async def test_eval_05_whitebox_bug_c_red_to_green_hitl(
    live_demo_target: tuple[str, int],
    tmp_path: Path,
) -> None:
    """EVAL-05: White-Box Bug C full RED -> Patch -> GREEN + pytest green + pauses at interrupt(), cost < $0.15."""
    from langgraph.checkpoint.memory import MemorySaver

    from backend.app.agent.graph import run_agent
    from backend.app.agent.worktree import remove_worktree
    from backend.app.main import BUNDLED_DEMO_TARGET_DIR, init_demo_target_repo

    base_url, port = live_demo_target
    repo_dir = init_demo_target_repo(BUNDLED_DEMO_TARGET_DIR, tmp_path / "repo_eval05")
    settings = _live_settings(port)
    events = RunEventBus()

    class _MemDB:
        checkpointer = MemorySaver()

        async def update_run(self, *args, **kwargs):
            return None

        async def upsert_finding(self, *args, **kwargs):
            return None

    try:
        result = await run_agent(
            run_id="eval_05_wb_bug_c",
            thread_id="thread_eval_05",
            target_url=base_url,
            settings=settings,
            events=events,
            db=_MemDB(),  # type: ignore[arg-type]
            mode="whitebox",
            repo_path=str(repo_dir),
            goal="Test edge-case item quantities in cart",
        )
        fixed = [f for f in result["findings"] if f["status"] == "fix_verified"]
        print(
            f"\n[EVAL-05] steps={result['step_count']} cost=${result['total_cost_usd']:.5f} "
            f"fixed={len(fixed)} interrupt={'__interrupt__' in result}"
        )
        assert fixed, f"Expected FIX_VERIFIED finding for Bug C, got: {result['findings']}"
        assert "__interrupt__" in result
        assert result["total_cost_usd"] < 0.15
    finally:
        remove_worktree(repo_dir, Path("/tmp/chaosqa_wt_eval_05_wb_bug_c"))


async def test_eval_06_blackbox_healthy_external_site_zero_false_positives() -> None:
    """EVAL-06: Black-Box on a healthy public site respects MAX_STEPS with zero false-positive REPRO_VERIFIED bugs."""
    settings = Settings(manage_demo_target=False)
    if not settings.azure_openai_api_key or not settings.azure_openai_base_url:
        pytest.skip("AZURE_OPENAI_API_KEY and AZURE_OPENAI_BASE_URL are required for Tier 3 live_eval tests")

    events = RunEventBus()
    result = await run_blackbox_agent(
        run_id="eval_06_healthy_external",
        thread_id="thread_eval_06",
        target_url="https://demo.playwright.dev/todomvc",
        settings=settings,
        events=events,
        mode="blackbox",
        goal="Add two todo items, mark one completed, filter active and completed items, and verify basic behavior.",
        max_steps=8,
        max_cost_usd=0.10,
        reset_demo_on_start=False,
    )

    verified = [f for f in result["findings"] if f["status"] == "repro_verified"]
    print(
        f"\n[EVAL-06] steps={result['step_count']} cost=${result['total_cost_usd']:.5f} "
        f"verified={len(verified)} titles={[f['title'] for f in verified]}"
    )
    assert result.get("error") is None, f"Unexpected run error: {result.get('error')}"
    assert result["step_count"] <= 8
    assert verified == [], f"Expected zero false-positive findings on healthy TodoMVC, got: {verified}"
    assert result["total_cost_usd"] < 0.10
