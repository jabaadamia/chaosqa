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
    provider = settings.resolved_llm_provider()
    if provider == "gemini" and not settings.gemini_api_key:
        pytest.skip("GEMINI_API_KEY is required for Tier 3 live_eval tests")
    if provider == "openrouter" and not settings.openrouter_api_key:
        pytest.skip("OPENROUTER_API_KEY (or GEMINI_API_KEY) is required for Tier 3 live_eval tests")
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
