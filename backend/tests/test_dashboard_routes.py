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
        root = await client.get("/")
        assert root.status_code == 200
        assert "text/html" in root.headers["content-type"]
        assert "ChaosQA" in root.text
        assert '/static/app.js' in root.text

        for asset, expected_mime in (
            ("/static/app.js", "javascript"),
            ("/static/api.js", "javascript"),
            ("/static/diff.js", "javascript"),
            ("/static/findings.js", "javascript"),
            ("/static/ui.js", "javascript"),
            ("/static/styles.css", "text/css"),
        ):
            res = await client.get(asset)
            assert res.status_code == 200, f"Expected 200 for {asset}, got {res.status_code}"
            assert expected_mime in res.headers["content-type"], (
                f"Unexpected content-type for {asset}: {res.headers['content-type']}"
            )
            assert len(res.text) > 0
