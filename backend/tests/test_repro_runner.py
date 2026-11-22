from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from backend.app.browser.runner import (
    classify_pytest_result,
    is_managed_demo_target,
    run_repro_script,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_TARGET_DIR = REPO_ROOT / "demo_target"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def demo_target_url(tmp_path_factory: pytest.TempPathFactory) -> str:
    port = _free_port()
    db_path = tmp_path_factory.mktemp("runner_demo") / "demo.db"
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
            **dict(__import__("os").environ),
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
        assert ready, "demo_target failed to start for test_repro_runner"
        yield base_url
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_is_managed_demo_target_matching() -> None:
    assert is_managed_demo_target("http://127.0.0.1:8081") is True
    assert is_managed_demo_target("http://localhost:8081/checkout") is True
    assert is_managed_demo_target("http://127.0.0.1:8080") is False
    assert is_managed_demo_target("https://example.com") is False


def test_classify_pytest_result_variants() -> None:
    assert classify_pytest_result(0, "1 passed in 1.2s") == "passed_no_bug"
    assert classify_pytest_result(1, "E       AssertionError: Unexpected 500") == "repro_verified"
    assert classify_pytest_result(1, "E       assert not [(500, '/api/cart/apply-promo')]") == "repro_verified"
    assert classify_pytest_result(2, "ERROR collecting test_repro.py\nSyntaxError: invalid syntax") == "script_error"
    assert (
        classify_pytest_result(1, "playwright._impl._errors.TimeoutError: Locator.click: Timeout 30000ms exceeded")
        == "script_error"
    )
    assert classify_pytest_result(1, "Error: strict mode violation: get_by_role('button') resolved to 5 elements") == "script_error"


async def test_runner_verifies_known_failing_playwright_repro_via_target_url(
    demo_target_url: str,
) -> None:
    failing_script = """
import os
from playwright.sync_api import sync_playwright

BASE_URL = os.environ.get("TARGET_URL", "http://invalid-default.local")

def test_repro_bug_b_empty_cart_checkout():
    page_errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context()
            page = context.new_page()
            page.on("pageerror", lambda err: page_errors.append(f"{err.name}: {err.message}"))
            page.goto(BASE_URL, wait_until="networkidle")
            page.get_by_role("button", name="Checkout").click()
            page.wait_for_timeout(200)
            assert not page_errors, f"Uncaught page errors: {page_errors}"
        finally:
            browser.close()
"""
    outcome = await run_repro_script(
        failing_script,
        demo_target_url,
        timeout_seconds=25.0,
        reset_if_demo_target=False,
    )
    assert outcome.classification == "repro_verified", outcome.combined_output
    assert outcome.exit_code != 0
    assert "TypeError" in outcome.combined_output


async def test_runner_detects_passing_playwright_test_as_no_bug(demo_target_url: str) -> None:
    passing_script = """
import os
from playwright.sync_api import sync_playwright

BASE_URL = os.environ.get("TARGET_URL", "http://invalid-default.local")

def test_homepage_loads_cleanly():
    page_errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.goto(BASE_URL, wait_until="networkidle")
            assert "Tbilisi Brew" in page.title()
            assert not page_errors
        finally:
            browser.close()
"""
    outcome = await run_repro_script(
        passing_script,
        demo_target_url,
        timeout_seconds=25.0,
        reset_if_demo_target=False,
    )
    assert outcome.classification == "passed_no_bug", outcome.combined_output
    assert outcome.exit_code == 0


async def test_runner_classifies_syntax_error_as_script_error(demo_target_url: str) -> None:
    broken_script = "def test_broken(:\n    assert False\n"
    outcome = await run_repro_script(
        broken_script,
        demo_target_url,
        timeout_seconds=15.0,
        reset_if_demo_target=False,
    )
    assert outcome.classification == "script_error"
    assert outcome.exit_code != 0


async def test_runner_enforces_timeout(demo_target_url: str) -> None:
    slow_script = """
import time
def test_too_slow():
    time.sleep(5)
    assert True
"""
    outcome = await run_repro_script(
        slow_script,
        demo_target_url,
        timeout_seconds=1.0,
        reset_if_demo_target=False,
    )
    assert outcome.classification == "timeout"
    assert outcome.exit_code == -1
