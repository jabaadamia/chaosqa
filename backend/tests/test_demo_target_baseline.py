from __future__ import annotations

import asyncio
from pathlib import Path
import socket
import subprocess
import sys
import time

import httpx
from playwright.sync_api import sync_playwright
import pytest

from backend.app.main import (
    BUNDLED_DEMO_TARGET_DIR,
    init_demo_target_repo,
    start_demo_target_subprocess,
    stop_subprocess,
)
from demo_target import app as demo_app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_demo_target_pytest_suite_passes() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "demo_target/tests", "-q"],
        cwd=str(BUNDLED_DEMO_TARGET_DIR.parent),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"demo_target/tests failed:\n{result.stdout}\n{result.stderr}"


def test_init_demo_target_repo_is_clean_git_repo(tmp_path: Path) -> None:
    repo_dir = tmp_path / "demo_target_repo"
    initialized = init_demo_target_repo(BUNDLED_DEMO_TARGET_DIR, repo_dir)
    assert initialized == repo_dir
    assert (repo_dir / ".git").is_dir()

    status_out = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    assert status_out.stdout.strip() == ""


async def test_bug_a_unknown_or_empty_promo_returns_http_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEMO_TARGET_DB_PATH", str(tmp_path / "bug_a.db"))
    demo_app.reset_database()

    transport = httpx.ASGITransport(app=demo_app.app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://demo.local") as client:
        unknown_res = await client.post("/api/cart/apply-promo", json={"code": "NOTREAL99"})
        assert unknown_res.status_code == 500

        empty_res = await client.post("/api/cart/apply-promo", json={"code": ""})
        assert empty_res.status_code == 500


def test_bug_b_empty_cart_checkout_triggers_js_typeerror(tmp_path: Path) -> None:
    repo_dir = init_demo_target_repo(BUNDLED_DEMO_TARGET_DIR, tmp_path / "repo")
    port = _find_free_port()
    proc = start_demo_target_subprocess(
        repo_dir,
        host="127.0.0.1",
        port=port,
        db_path=tmp_path / "bug_b.db",
    )
    try:
        deadline = time.monotonic() + 15.0
        healthy = False
        while time.monotonic() < deadline:
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1.0).status_code == 200:
                    healthy = True
                    break
            except httpx.HTTPError:
                time.sleep(0.2)
        assert healthy, "demo_target failed to start for Bug B Playwright check"

        page_errors: list[str] = []
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.on("pageerror", lambda err: page_errors.append(f"{err.name}: {err.message}"))
            page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            page.get_by_role("button", name="Checkout").wait_for(state="visible")
            page.get_by_role("button", name="Checkout").click()
            page.wait_for_timeout(300)
            browser.close()

        assert any(
            "TypeError" in err and "Cannot read properties of undefined" in err
            for err in page_errors
        ), f"Expected JS TypeError on empty cart Checkout click, got: {page_errors}"
    finally:
        stop_subprocess(proc)


async def test_bug_c_negative_quantity_produces_negative_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEMO_TARGET_DB_PATH", str(tmp_path / "bug_c.db"))
    demo_app.reset_database()

    transport = httpx.ASGITransport(app=demo_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://demo.local") as client:
        await client.post("/api/cart/items", json={"product_id": 1, "quantity": 1})
        res = await client.patch("/api/cart/items/1", json={"quantity": -2})
        assert res.status_code == 200
        cart = res.json()
        assert cart["items"][0]["quantity"] == -2
        assert cart["subtotal_gel"] == -56.0
        assert cart["total_gel"] < 0


async def test_bug_d_double_submit_order_creates_duplicates_and_corrupts_stock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEMO_TARGET_DB_PATH", str(tmp_path / "bug_d.db"))
    demo_app.reset_database()

    transport = httpx.ASGITransport(app=demo_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://demo.local") as client:
        # Product 5 ("Mtkvari Hand Grinder") starts with stock = 4
        await client.post("/api/cart/items", json={"product_id": 5, "quantity": 4})

        res1, res2 = await asyncio.gather(
            client.post("/api/orders", json={"customer_name": "Nino"}),
            client.post("/api/orders", json={"customer_name": "Nino"}),
        )
        assert res1.status_code == 201
        assert res2.status_code == 201

        orders = (await client.get("/api/orders")).json()["orders"]
        assert len(orders) == 2

        products = (await client.get("/api/products")).json()["products"]
        grinder = next(p for p in products if p["id"] == 5)
        assert grinder["stock"] == -4
