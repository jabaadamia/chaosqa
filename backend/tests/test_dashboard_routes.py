from __future__ import annotations

import httpx
import pytest

from backend.app.config import Settings
from backend.app.main import create_app


@pytest.mark.asyncio
async def test_dashboard_root_and_static_assets() -> None:
    app = create_app(Settings(manage_demo_target=False))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        for route in ("/", "/analytics", "/history"):
            page = await client.get(route)
            assert page.status_code == 200, f"Expected 200 for {route}"
            assert page.headers.get("cache-control") == "no-cache"
            assert "text/html" in page.headers["content-type"]
            assert "ChaosQA" in page.text
            assert "/static/app.js" in page.text

        for asset, expected_mime in (
            ("/static/app.js", "javascript"),
            ("/static/analytics.js", "javascript"),
            ("/static/charts.js", "javascript"),
            ("/static/api.js", "javascript"),
            ("/static/diff.js", "javascript"),
            ("/static/findings.js", "javascript"),
            ("/static/ui.js", "javascript"),
            ("/static/styles.css", "text/css"),
        ):
            res = await client.get(asset)
            assert res.status_code == 200, f"Expected 200 for {asset}, got {res.status_code}"
            assert res.headers.get("cache-control") == "no-cache"
            assert expected_mime in res.headers["content-type"], (
                f"Unexpected content-type for {asset}: {res.headers['content-type']}"
            )
            assert len(res.text) > 0


@pytest.mark.asyncio
async def test_health_normalizes_wildcard_demo_target_host() -> None:
    app = create_app(
        Settings(
            manage_demo_target=False,
            demo_target_host="0.0.0.0",
            demo_target_port=8081,
        )
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/health")
        # 503 expected because lifespan wasn't started (db=None), but payload must normalize URL
        body = res.json()
        assert body["demo_target_url"] == "http://127.0.0.1:8081"


@pytest.mark.asyncio
async def test_operational_guardrails_block_concurrent_runs_and_daily_cap() -> None:
    import asyncio

    from backend.app.agent.events import RunEventBus

    class _StubDB:
        def __init__(self, spend: float) -> None:
            self.spend = spend

        async def get_daily_spend_usd(self) -> float:
            return self.spend

    # 1. Concurrency cap returns HTTP 429 when an active task is already running
    app = create_app(Settings(manage_demo_target=False, max_active_runs=1, max_daily_cost_usd=5.0))
    events = RunEventBus()
    blocker = asyncio.create_task(asyncio.sleep(30))
    events.register_task("run_existing", blocker)
    app.state.db = _StubDB(spend=0.05)
    app.state.events = events

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            res = await client.post(
                "/api/runs",
                json={"target_url": "http://127.0.0.1:8081", "goal": "Test", "mode": "blackbox"},
            )
            assert res.status_code == 429
            assert "already in progress" in res.json()["detail"].lower()
    finally:
        blocker.cancel()
        try:
            await blocker
        except asyncio.CancelledError:
            pass

    # 2. Daily USD spend cap returns HTTP 429 when daily spend >= max_daily_cost_usd
    app2 = create_app(Settings(manage_demo_target=False, max_active_runs=2, max_daily_cost_usd=1.00))
    app2.state.db = _StubDB(spend=1.25)
    app2.state.events = RunEventBus()

    transport2 = httpx.ASGITransport(app=app2)
    async with httpx.AsyncClient(transport=transport2, base_url="http://test") as client:
        res2 = await client.post(
            "/api/runs",
            json={"target_url": "http://127.0.0.1:8081", "goal": "Test", "mode": "blackbox"},
        )
        assert res2.status_code == 429
        assert "daily llm spend cap" in res2.json()["detail"].lower()

    # 3. With max_active_runs > 1, a second demo_target run is blocked while external URLs are not
    app3 = create_app(Settings(manage_demo_target=False, max_active_runs=3, max_daily_cost_usd=1.00))
    events3 = RunEventBus()
    demo_blocker = asyncio.create_task(asyncio.sleep(30))
    events3.register_task("run_demo_active", demo_blocker, exclusive_key="demo_target")
    app3.state.db = _StubDB(spend=1.25)
    app3.state.events = events3

    try:
        transport3 = httpx.ASGITransport(app=app3)
        async with httpx.AsyncClient(transport=transport3, base_url="http://test") as client:
            res_demo = await client.post(
                "/api/runs",
                json={"target_url": "http://127.0.0.1:8081", "goal": "Test", "mode": "whitebox"},
            )
            assert res_demo.status_code == 429
            assert "demo storefront" in res_demo.json()["detail"].lower()

            # External Black-Box URL bypasses the demo_target lock (reaches daily spend check instead)
            res_ext = await client.post(
                "/api/runs",
                json={"target_url": "https://example.com", "goal": "Audit", "mode": "blackbox"},
            )
            assert res_ext.status_code == 429
            assert "daily llm spend cap" in res_ext.json()["detail"].lower()
    finally:
        demo_blocker.cancel()
        try:
            await demo_blocker
        except asyncio.CancelledError:
            pass
