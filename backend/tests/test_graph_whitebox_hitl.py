from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import Any

import httpx
import pytest

from backend.app.config import Settings
from backend.app.llm import CostTracker, LLMClient, LLMResponse
from backend.app.main import BUNDLED_DEMO_TARGET_DIR, create_app, init_demo_target_repo

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_TARGET_DIR = REPO_ROOT / "demo_target"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ScriptedWhiteBoxLLM(LLMClient):
    """Deterministic $0 LLM mock driving Explorer -> Reproducer -> Fixer (with retry) -> Verifier -> HITL."""

    def __init__(self, settings: Settings, responses: list[str]) -> None:
        super().__init__(
            settings,
            tracker=CostTracker(
                max_cost_usd=settings.max_run_cost_usd,
                input_cost_per_million=settings.llm_input_cost_per_million,
                output_cost_per_million=settings.llm_output_cost_per_million,
            ),
        )
        self._responses = list(responses)

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        self.tracker.check_budget()
        content = self._responses.pop(0) if self._responses else '{"action":"done"}'
        call_cost = self.tracker.record_usage(300, 180, explicit_cost_usd=0.0015)
        return LLMResponse(
            content=content,
            model=model or self.settings.azure_openai_model,
            prompt_tokens=300,
            completion_tokens=180,
            call_cost_usd=call_cost,
            total_cost_usd=self.tracker.total_cost_usd,
            cost_source="estimated",
            raw={},
        )


BUG_A_REPRO_SCRIPT = """```python
import os
from playwright.sync_api import sync_playwright

BASE_URL = os.environ.get("TARGET_URL", "http://127.0.0.1:8081")

def test_repro_unknown_promo_code_500():
    server_errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context()
            page = context.new_page()
            page.on(
                "response",
                lambda r: server_errors.append((r.status, r.url)) if r.status >= 500 else None,
            )
            page.goto(BASE_URL, wait_until="domcontentloaded")
            page.get_by_label("Promo code").fill("INVALIDCODE")
            with page.expect_response(lambda r: "/api/cart/apply-promo" in r.url):
                page.get_by_role("button", name="Apply Promo").click()
            assert not server_errors, f"Unexpected HTTP 5xx server error: {server_errors}"
        finally:
            browser.close()
```"""

BUG_A_VALID_PATCH_JSON = json.dumps(
    {
        "root_cause": "apply_promo performs an unchecked dict lookup promo_map[normalized], raising KeyError (HTTP 500) on unknown or empty codes.",
        "edits": [
            {
                "path": "app.py",
                "search": (
                    '        promo_map = {row["code"]: int(row["discount_percent"]) for row in rows}\n'
                    "        discount_percent = promo_map[normalized]"
                ),
                "replace": (
                    '        promo_map = {row["code"]: int(row["discount_percent"]) for row in rows}\n'
                    "        if not normalized or normalized not in promo_map:\n"
                    "            raise HTTPException(\n"
                    "                status_code=status.HTTP_400_BAD_REQUEST,\n"
                    '                detail="Invalid or unknown promo code",\n'
                    "            )\n"
                    "        discount_percent = promo_map[normalized]"
                ),
            }
        ],
    }
)


def _whitebox_scripted_responses(*, include_bad_patch_retry: bool = False) -> list[str]:
    responses = [
        # Explorer step 1: fill unknown promo code
        json.dumps(
            {
                "thought": "Try an invalid promo code.",
                "action": "fill",
                "role": "textbox",
                "name": "Promo code",
                "value": "INVALIDCODE",
                "suspect_bug": None,
            }
        ),
        # Explorer step 2: submit -> triggers HTTP 500 auto-detection
        json.dumps(
            {
                "thought": "Apply the invalid promo code.",
                "action": "click",
                "role": "button",
                "name": "Apply Promo",
                "value": None,
                "suspect_bug": None,
            }
        ),
        # Reproducer -> RED verified
        BUG_A_REPRO_SCRIPT,
    ]
    if include_bad_patch_retry:
        # Fixer attempt 1: bad search block -> triggers retry with patch_feedback
        responses.append(
            json.dumps(
                {
                    "root_cause": "Bad search block test",
                    "edits": [
                        {
                            "path": "app.py",
                            "search": "NON_EXISTENT_SEARCH_BLOCK",
                            "replace": "pass",
                        }
                    ],
                }
            )
        )
    responses.append(BUG_A_VALID_PATCH_JSON)
    return responses


@pytest.fixture(scope="module")
def whitebox_demo_env(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, int, Path]:
    base_tmp = tmp_path_factory.mktemp("whitebox_demo")
    repo_dir = init_demo_target_repo(BUNDLED_DEMO_TARGET_DIR, base_tmp / "repo")
    port = _free_port()
    db_path = base_tmp / "demo.db"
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
        cwd=str(repo_dir),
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
        assert ready, "demo_target failed to start for test_graph_whitebox_hitl"
        yield base_url, port, repo_dir
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


async def _postgres_available(database_url: str) -> bool:
    try:
        import psycopg

        async with await psycopg.AsyncConnection.connect(
            database_url, connect_timeout=2
        ) as conn:
            await conn.execute("SELECT 1")
        return True
    except Exception:
        return False


async def test_whitebox_hitl_approve_end_to_end_with_postgres(
    whitebox_demo_env: tuple[str, int, Path],
) -> None:
    """Mocked LLM drives Explorer -> Reproducer (RED) -> Fixer (retry -> GREEN) -> interrupt() -> Approve."""
    base_url, port, repo_dir = whitebox_demo_env
    db_url = os.environ.get(
        "DATABASE_URL", "postgresql://chaosqa:chaosqa@localhost:5432/chaosqa"
    )
    if not await _postgres_available(db_url):
        pytest.skip(f"Postgres not reachable at {db_url}; start Docker Postgres to run HITL test")

    httpx.post(f"{base_url}/reset", timeout=5.0).raise_for_status()
    settings = Settings(
        database_url=db_url,
        azure_openai_api_key="test-key",
        azure_openai_base_url="https://test-foundry.services.ai.azure.com/openai/v1",
        demo_target_port=port,
        demo_target_repo_path=str(repo_dir),
        manage_demo_target=False,
    )

    app = create_app(
        settings,
        llm_factory=lambda cfg: ScriptedWhiteBoxLLM(
            cfg, _whitebox_scripted_responses(include_bad_patch_retry=True)
        ),
    )

    async with app.router.lifespan_context(app):
        run_id: str | None = None
        thread_id: str | None = None
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                create_res = await client.post(
                    "/api/runs",
                    json={
                        "target_url": base_url,
                        "repo_path": str(repo_dir),
                        "goal": "Test promo codes at checkout",
                        "mode": "whitebox",
                    },
                )
                assert create_res.status_code == 201
                run_id = create_res.json()["run_id"]
                thread_id = create_res.json()["thread_id"]

                # Wait until run pauses at human_gate interrupt()
                detail: dict[str, Any] = {}
                for _ in range(160):
                    detail = (await client.get(f"/api/runs/{run_id}")).json()
                    if detail["status"] != "running":
                        break
                    await asyncio.sleep(0.25)

                assert detail["status"] == "awaiting_approval", detail
                assert len(detail["findings"]) == 1
                finding = detail["findings"][0]
                finding_id = finding["id"]
                assert finding["status"] == "fix_verified"
                assert "Invalid or unknown promo code" in (finding["patch_diff"] or "")
                assert "GREEN" in (finding["verify_output"] or "")

                wt_path = Path(f"/tmp/chaosqa_wt_{run_id}")
                assert wt_path.exists(), "Worktree should remain until human decision"

                # Resume via POST /api/runs/{id}/decision with approve
                decision_res = await client.post(
                    f"/api/runs/{run_id}/decision",
                    json={"finding_id": finding_id, "decision": "approve"},
                )
                assert decision_res.status_code == 200, decision_res.text
                body = decision_res.json()
                assert body["finding_status"] == "approved"
                assert body["run_status"] == "completed"

                # Verify DB persistence & worktree cleanup
                final_detail = (await client.get(f"/api/runs/{run_id}")).json()
                assert final_detail["status"] == "completed"
                assert final_detail["findings"][0]["status"] == "approved"
                assert final_detail["findings"][0]["patch_diff"]
                assert not wt_path.exists(), "Worktree must be cleaned up after approval"

                # Verify SSE buffer recorded interrupt -> finding(approved) -> done
                sse_events = [ev async for ev in app.state.events.subscribe(run_id)]
                sse_types = [ev["type"] for ev in sse_events]
                assert "interrupt" in sse_types
                assert sse_types[-1] == "done"
        finally:
            if run_id and app.state.db.pool is not None:
                async with app.state.db.pool.connection() as conn:
                    await conn.execute("DELETE FROM runs WHERE id = %s", (run_id,))
                    if thread_id:
                        await conn.execute("DELETE FROM checkpoints WHERE thread_id = %s", (thread_id,))
                        await conn.execute("DELETE FROM checkpoint_blobs WHERE thread_id = %s", (thread_id,))
                        await conn.execute("DELETE FROM checkpoint_writes WHERE thread_id = %s", (thread_id,))


async def test_whitebox_hitl_reject_cleans_up_worktree(
    whitebox_demo_env: tuple[str, int, Path],
) -> None:
    """Rejecting a verified patch at interrupt() marks finding REJECTED and cleans up worktree."""
    base_url, port, repo_dir = whitebox_demo_env
    db_url = os.environ.get(
        "DATABASE_URL", "postgresql://chaosqa:chaosqa@localhost:5432/chaosqa"
    )
    if not await _postgres_available(db_url):
        pytest.skip(f"Postgres not reachable at {db_url}; start Docker Postgres to run HITL test")

    httpx.post(f"{base_url}/reset", timeout=5.0).raise_for_status()
    settings = Settings(
        database_url=db_url,
        azure_openai_api_key="test-key",
        azure_openai_base_url="https://test-foundry.services.ai.azure.com/openai/v1",
        demo_target_port=port,
        demo_target_repo_path=str(repo_dir),
        manage_demo_target=False,
    )

    app = create_app(
        settings,
        llm_factory=lambda cfg: ScriptedWhiteBoxLLM(
            cfg, _whitebox_scripted_responses(include_bad_patch_retry=False)
        ),
    )

    async with app.router.lifespan_context(app):
        run_id: str | None = None
        thread_id: str | None = None
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                create_res = await client.post(
                    "/api/runs",
                    json={
                        "target_url": base_url,
                        "repo_path": str(repo_dir),
                        "goal": "Test promo codes at checkout",
                        "mode": "whitebox",
                    },
                )
                assert create_res.status_code == 201
                run_id = create_res.json()["run_id"]
                thread_id = create_res.json()["thread_id"]

                detail: dict[str, Any] = {}
                for _ in range(160):
                    detail = (await client.get(f"/api/runs/{run_id}")).json()
                    if detail["status"] != "running":
                        break
                    await asyncio.sleep(0.25)

                assert detail["status"] == "awaiting_approval", detail
                finding_id = detail["findings"][0]["id"]
                wt_path = Path(f"/tmp/chaosqa_wt_{run_id}")
                assert wt_path.exists()

                decision_res = await client.post(
                    f"/api/runs/{run_id}/decision",
                    json={"finding_id": finding_id, "decision": "reject"},
                )
                assert decision_res.status_code == 200
                assert decision_res.json()["finding_status"] == "rejected"
                assert decision_res.json()["run_status"] == "completed"
                assert not wt_path.exists()
        finally:
            if run_id and app.state.db.pool is not None:
                async with app.state.db.pool.connection() as conn:
                    await conn.execute("DELETE FROM runs WHERE id = %s", (run_id,))
                    if thread_id:
                        await conn.execute("DELETE FROM checkpoints WHERE thread_id = %s", (thread_id,))
                        await conn.execute("DELETE FROM checkpoint_blobs WHERE thread_id = %s", (thread_id,))
                        await conn.execute("DELETE FROM checkpoint_writes WHERE thread_id = %s", (thread_id,))
