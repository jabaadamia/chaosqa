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
from langgraph.checkpoint.memory import MemorySaver
import pytest

from backend.app.agent.events import RunEventBus
from backend.app.agent.graph import RunContext, build_blackbox_graph, run_blackbox_agent
from backend.app.agent.state import initial_agent_state
from backend.app.browser.driver import BrowserDriver
from backend.app.config import Settings
from backend.app.llm import CostTracker, LLMClient, LLMResponse
from backend.app.main import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
DEMO_TARGET_DIR = REPO_ROOT / "demo_target"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class ScriptedLLMClient(LLMClient):
    """Deterministic mocked LLM client returning queued scripted responses at $0."""

    def __init__(self, settings: Settings, responses: list[str], delay_seconds: float = 0.0) -> None:
        super().__init__(
            settings,
            tracker=CostTracker(
                max_cost_usd=settings.max_run_cost_usd,
                input_cost_per_million=settings.llm_input_cost_per_million,
                output_cost_per_million=settings.llm_output_cost_per_million,
            ),
        )
        self._responses = list(responses)
        self._delay_seconds = delay_seconds
        self.calls: list[list[dict[str, Any]]] = []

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
        if self._delay_seconds > 0:
            await asyncio.sleep(self._delay_seconds)
        self.calls.append(messages)
        content = self._responses.pop(0) if self._responses else json.dumps(
            {"thought": "Done.", "action": "done", "role": None, "name": None, "value": None, "suspect_bug": None}
        )
        call_cost = self.tracker.record_usage(200, 120, explicit_cost_usd=0.001)
        return LLMResponse(
            content=content,
            model=model or self.settings.azure_openai_model,
            prompt_tokens=200,
            completion_tokens=120,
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
            page.goto(BASE_URL, wait_until="networkidle")
            page.get_by_label("Promo code").fill("INVALIDCODE")
            page.get_by_role("button", name="Apply Promo").click()
            page.wait_for_timeout(400)
            assert not server_errors, f"Unexpected HTTP 5xx server error: {server_errors}"
        finally:
            browser.close()
```"""


@pytest.fixture(scope="module")
def demo_target_server(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, int]:
    port = _free_port()
    db_path = tmp_path_factory.mktemp("graph_demo") / "demo.db"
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
        assert ready, "demo_target failed to start for test_graph_blackbox"
        yield base_url, port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


async def test_blackbox_graph_repro_retry_and_sse_replay(
    demo_target_server: tuple[str, int],
    tmp_path: Path,
) -> None:
    """Mocked LLM drives Explorer -> Reproducer (syntax retry -> RED) -> END with MemorySaver."""
    base_url, port = demo_target_server
    httpx.post(f"{base_url}/reset", timeout=5.0).raise_for_status()

    settings = Settings(
        azure_openai_api_key="test-key",
        azure_openai_base_url="https://test-foundry.services.ai.azure.com/openai/v1",
        demo_target_port=port,
        manage_demo_target=False,
    )
    events = RunEventBus()
    run_id = "run_tier2_mem"
    thread_id = "thread_tier2_mem"
    cancel_event = events.create_channel(run_id)

    scripted_llm = ScriptedLLMClient(
        settings,
        responses=[
            # Explorer step 1: fill unknown promo code
            json.dumps(
                {
                    "thought": "Enter an unknown promo code to test error handling.",
                    "action": "fill",
                    "role": "textbox",
                    "name": "Promo code",
                    "value": "INVALIDCODE",
                    "suspect_bug": None,
                }
            ),
            # Explorer step 2: click Apply Promo -> triggers HTTP 500 auto-detection
            json.dumps(
                {
                    "thought": "Submit the unknown promo code.",
                    "action": "click",
                    "role": "button",
                    "name": "Apply Promo",
                    "value": None,
                    "suspect_bug": None,
                }
            ),
            # Reproducer attempt 1: deliberate syntax error -> triggers retry
            "```python\nimport os\nBASE_URL = os.environ.get('TARGET_URL')\ndef test_broken(:\n    pass\n```",
            # Reproducer attempt 2: valid repro script -> RED verified
            BUG_A_REPRO_SCRIPT,
        ],
    )

    checkpointer = MemorySaver()
    state = initial_agent_state(
        run_id=run_id,
        target_url=base_url,
        mode="blackbox",
        goal="Test promo codes at checkout",
        stop_on_first_bug=True,
    )

    async with BrowserDriver(headless=True) as driver:
        ctx = RunContext(
            run_id=run_id,
            driver=driver,
            llm=scripted_llm,
            db=None,
            events=events,
            settings=settings,
            screenshot_dir=tmp_path / "shots",
            cancel_event=cancel_event,
        )
        graph = build_blackbox_graph(ctx, checkpointer=checkpointer)
        result = await graph.ainvoke(
            state,
            config={"configurable": {"thread_id": thread_id}},
        )

    await events.emit(run_id, "done", {"run_id": run_id, "status": "completed"})
    await events.close(run_id)

    # Assert REPRO_VERIFIED finding
    findings = result["findings"]
    assert len(findings) == 1
    assert findings[0]["status"] == "repro_verified"
    assert findings[0]["category"] == "http_500"
    assert findings[0]["evidence"]["trigger"] == "interaction"
    assert "TARGET_URL" in (findings[0]["repro_script"] or "")
    assert result["action_history"][0].get("observed_diff")

    # Assert lightweight checkpoint state (no base64 screenshots stored inside LangGraph state)
    checkpoint_tuple = checkpointer.get_tuple({"configurable": {"thread_id": thread_id}})
    assert checkpoint_tuple is not None
    serialized_checkpoint = json.dumps(checkpoint_tuple.checkpoint, default=str)
    assert "screenshot_b64" not in serialized_checkpoint
    assert "/9j/" not in serialized_checkpoint  # JPEG base64 header must not be in checkpoint state

    # Assert late subscriber replays all buffered SSE events in order
    replayed = [ev async for ev in events.subscribe(run_id)]
    types = [ev["type"] for ev in replayed]
    assert "screenshot" in types
    assert "step" in types
    assert "finding" in types
    assert types[-1] == "done"
    assert [ev["seq"] for ev in replayed] == list(range(len(replayed)))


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


async def test_blackbox_api_postgres_checkpoints_sse_and_stop(
    demo_target_server: tuple[str, int],
) -> None:
    """Full FastAPI + real Postgres checkpointer + mocked LLM integration test."""
    base_url, port = demo_target_server
    db_url = os.environ.get(
        "DATABASE_URL", "postgresql://chaosqa:chaosqa@localhost:5432/chaosqa"
    )
    if not await _postgres_available(db_url):
        pytest.skip(f"Postgres not reachable at {db_url}; start Docker Postgres to run DB integration test")

    httpx.post(f"{base_url}/reset", timeout=5.0).raise_for_status()

    settings = Settings(
        database_url=db_url,
        azure_openai_api_key="test-key",
        azure_openai_base_url="https://test-foundry.services.ai.azure.com/openai/v1",
        demo_target_port=port,
        manage_demo_target=False,
    )

    call_mode = {"slow": False}

    def llm_factory(cfg: Settings) -> LLMClient:
        if call_mode["slow"]:
            return ScriptedLLMClient(
                cfg,
                responses=[
                    json.dumps(
                        {
                            "thought": "Wait slowly",
                            "action": "click",
                            "role": "button",
                            "name": "Apply Promo",
                            "value": None,
                            "suspect_bug": None,
                        }
                    )
                    for _ in range(10)
                ],
                delay_seconds=1.5,
            )
        return ScriptedLLMClient(
            cfg,
            responses=[
                json.dumps(
                    {
                        "thought": "Fill invalid promo code.",
                        "action": "fill",
                        "role": "textbox",
                        "name": "Promo code",
                        "value": "BADPROMO",
                        "suspect_bug": None,
                    }
                ),
                json.dumps(
                    {
                        "thought": "Apply promo code.",
                        "action": "click",
                        "role": "button",
                        "name": "Apply Promo",
                        "value": None,
                        "suspect_bug": None,
                    }
                ),
                BUG_A_REPRO_SCRIPT,
            ],
        )

    app = create_app(settings, llm_factory=llm_factory)

    async with app.router.lifespan_context(app):
        created_runs: list[tuple[str, str]] = []
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Start a Black-Box run
                create_res = await client.post(
                    "/api/runs",
                    json={
                        "target_url": base_url,
                        "goal": "Test promo codes at checkout",
                        "mode": "blackbox",
                        "stop_on_first_bug": True,
                    },
                )
                assert create_res.status_code == 201
                created = create_res.json()
                run_id = created["run_id"]
                thread_id = created["thread_id"]
                created_runs.append((run_id, thread_id))

                # 2. Wait for background run to finish, then connect LATE to SSE to verify replay
                for _ in range(120):
                    detail = (await client.get(f"/api/runs/{run_id}")).json()
                    if detail["status"] != "running":
                        break
                    await asyncio.sleep(0.25)

                assert detail["status"] == "completed", detail
                assert len(detail["findings"]) == 1
                assert detail["findings"][0]["status"] == "repro_verified"
                assert detail["total_cost_usd"] > 0
                assert len(detail["action_history"]) >= 2
                assert detail["action_history"][0]["action"] == "fill"

                # Verify GET /api/runs lists the run and GET /api/analytics aggregates it
                listed = (await client.get("/api/runs")).json()["runs"]
                assert any(
                    r["id"] == run_id and r["finding_count"] == 1 and r["verified_count"] == 1
                    for r in listed
                )
                analytics_res = await client.get("/api/analytics?days=14")
                assert analytics_res.status_code == 200
                analytics = analytics_res.json()
                assert analytics["summary"]["total_runs"] >= 1
                assert analytics["summary"]["verified_findings"] >= 1
                assert any(r["id"] == run_id for r in analytics["recent_runs"])
                assert len(analytics["daily"]) >= 1
                assert len(analytics["breakdowns"]["by_status"]) >= 1

                # Verify Postgres LangGraph checkpoints were actually persisted for thread_id
                db = app.state.db
                async with db.pool.connection() as conn:
                    cur = await conn.execute(
                        "SELECT COUNT(*) AS cnt FROM checkpoints WHERE thread_id = %s",
                        (thread_id,),
                    )
                    row = await cur.fetchone()
                    assert row is not None and row["cnt"] >= 2

                # Verify late-subscriber SSE replay order via HTTP /api/runs/{run_id}/stream
                sse_events: list[dict[str, Any]] = []
                async with client.stream("GET", f"/api/runs/{run_id}/stream") as sse_res:
                    assert sse_res.status_code == 200
                    async for line in sse_res.aiter_lines():
                        if line.startswith("data:"):
                            sse_events.append(json.loads(line.removeprefix("data:").strip()))
                replayed_types = [ev["type"] for ev in sse_events]
                assert "step" in replayed_types
                assert "finding" in replayed_types
                assert replayed_types[-1] == "done"

                # 3. Verify POST /api/runs/{id}/stop cancels an active run cleanly
                call_mode["slow"] = True
                stop_create = await client.post(
                    "/api/runs",
                    json={"target_url": base_url, "goal": "Slow run", "mode": "blackbox"},
                )
                assert stop_create.status_code == 201
                slow_run_id = stop_create.json()["run_id"]
                created_runs.append((slow_run_id, stop_create.json()["thread_id"]))
                await asyncio.sleep(0.2)

                stop_res = await client.post(f"/api/runs/{slow_run_id}/stop")
                assert stop_res.status_code == 200
                assert stop_res.json()["status"] == "cancelled"

                await asyncio.sleep(0.3)
                stopped_detail = (await client.get(f"/api/runs/{slow_run_id}")).json()
                assert stopped_detail["status"] == "cancelled"
        finally:
            if created_runs and app.state.db.pool is not None:
                async with app.state.db.pool.connection() as conn:
                    for rid, tid in created_runs:
                        await conn.execute("DELETE FROM runs WHERE id = %s", (rid,))
                        await conn.execute("DELETE FROM checkpoints WHERE thread_id = %s", (tid,))
                        await conn.execute("DELETE FROM checkpoint_blobs WHERE thread_id = %s", (tid,))
                        await conn.execute("DELETE FROM checkpoint_writes WHERE thread_id = %s", (tid,))


async def test_reproducer_retries_once_on_passed_no_bug(
    demo_target_server: tuple[str, int],
    tmp_path: Path,
) -> None:
    """When Attempt 1 passes without waiting/reproducing the bug, Reproducer retries once with feedback."""
    base_url, port = demo_target_server
    httpx.post(f"{base_url}/reset", timeout=5.0).raise_for_status()

    settings = Settings(
        azure_openai_api_key="test-key",
        azure_openai_base_url="https://test-foundry.services.ai.azure.com/openai/v1",
        demo_target_port=port,
        manage_demo_target=False,
    )
    events = RunEventBus()
    run_id = "run_repro_retry_passed"
    thread_id = "thread_repro_retry_passed"
    cancel_event = events.create_channel(run_id)

    too_fast_passing_script = """```python
import os
from playwright.sync_api import sync_playwright

BASE_URL = os.environ.get("TARGET_URL", "http://127.0.0.1:8081")

def test_repro_too_fast():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto(BASE_URL, wait_until="domcontentloaded")
            assert True
        finally:
            browser.close()
```"""

    scripted_llm = ScriptedLLMClient(
        settings,
        responses=[
            json.dumps(
                {
                    "thought": "Fill invalid promo code.",
                    "action": "fill",
                    "role": "textbox",
                    "name": "Promo code",
                    "value": "INVALIDCODE",
                    "suspect_bug": None,
                }
            ),
            json.dumps(
                {
                    "thought": "Click Apply Promo to trigger 500.",
                    "action": "click",
                    "role": "button",
                    "name": "Apply Promo",
                    "value": None,
                    "suspect_bug": None,
                }
            ),
            # Reproducer attempt 1 passes GREEN without reproducing -> should retry!
            too_fast_passing_script,
            # Reproducer attempt 2 reproduces RED cleanly
            BUG_A_REPRO_SCRIPT,
        ],
    )

    state = initial_agent_state(
        run_id=run_id,
        target_url=base_url,
        mode="blackbox",
        goal="Test promo codes",
        stop_on_first_bug=True,
    )
    async with BrowserDriver(headless=True) as driver:
        ctx = RunContext(
            run_id=run_id,
            driver=driver,
            llm=scripted_llm,
            db=None,
            events=events,
            settings=settings,
            screenshot_dir=tmp_path / "shots",
            cancel_event=cancel_event,
        )
        graph = build_blackbox_graph(ctx, checkpointer=MemorySaver())
        result = await graph.ainvoke(
            state,
            config={"configurable": {"thread_id": thread_id}},
        )

    assert len(result["findings"]) == 1
    assert result["findings"][0]["status"] == "repro_verified"
    # Verify retry feedback mentioning PASSED (GREEN) was passed to the second reproducer LLM call
    assert len(scripted_llm.calls) == 4
    assert "PASSED (GREEN)" in scripted_llm.calls[3][1]["content"]


async def test_blackbox_multi_finding_preserves_distinct_finding_ids(
    demo_target_server: tuple[str, int],
    tmp_path: Path,
) -> None:
    """Black-Box mode discovering 2 bugs in one run must preserve BOTH findings without overwriting."""
    base_url, port = demo_target_server
    httpx.post(f"{base_url}/reset", timeout=5.0).raise_for_status()

    settings = Settings(
        azure_openai_api_key="test-key",
        azure_openai_base_url="https://test-foundry.services.ai.azure.com/openai/v1",
        demo_target_port=port,
        manage_demo_target=False,
    )
    events = RunEventBus()
    run_id = "run_multi_finding"
    thread_id = "thread_multi_finding"
    cancel_event = events.create_channel(run_id)

    bug_b_repro_script = """```python
import os
from playwright.sync_api import sync_playwright

BASE_URL = os.environ.get("TARGET_URL", "http://127.0.0.1:8081")

def test_repro_empty_cart_checkout():
    page_errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
        try:
            page = browser.new_page()
            page.on("pageerror", lambda err: page_errors.append(f"{err.name}: {err.message}"))
            page.goto(BASE_URL, wait_until="networkidle")
            page.get_by_role("button", name="Checkout").click()
            page.wait_for_timeout(300)
            assert not page_errors, f"Uncaught JS error: {page_errors}"
        finally:
            browser.close()
```"""

    scripted_llm = ScriptedLLMClient(
        settings,
        responses=[
            # Finding 1: empty-cart Checkout -> JS TypeError
            json.dumps(
                {
                    "thought": "Click Checkout on empty cart.",
                    "action": "click",
                    "role": "button",
                    "name": "Checkout",
                    "value": None,
                    "suspect_bug": None,
                }
            ),
            bug_b_repro_script,
            # Finding 2: invalid promo code -> HTTP 500
            json.dumps(
                {
                    "thought": "Fill invalid promo code.",
                    "action": "fill",
                    "role": "textbox",
                    "name": "Promo code",
                    "value": "BADCODE",
                    "suspect_bug": None,
                }
            ),
            json.dumps(
                {
                    "thought": "Submit invalid promo code.",
                    "action": "click",
                    "role": "button",
                    "name": "Apply Promo",
                    "value": None,
                    "suspect_bug": None,
                }
            ),
            BUG_A_REPRO_SCRIPT,
            # Done
            json.dumps(
                {
                    "thought": "Both bugs verified.",
                    "action": "done",
                    "role": None,
                    "name": None,
                    "value": None,
                    "suspect_bug": None,
                }
            ),
        ],
    )

    state = initial_agent_state(
        run_id=run_id,
        target_url=base_url,
        mode="blackbox",
        goal="Find multiple bugs",
        stop_on_first_bug=False,
    )
    async with BrowserDriver(headless=True) as driver:
        ctx = RunContext(
            run_id=run_id,
            driver=driver,
            llm=scripted_llm,
            db=None,
            events=events,
            settings=settings,
            screenshot_dir=tmp_path / "shots",
            cancel_event=cancel_event,
        )
        graph = build_blackbox_graph(ctx, checkpointer=MemorySaver())
        result = await graph.ainvoke(
            state,
            config={"configurable": {"thread_id": thread_id}},
        )

    verified = [f for f in result["findings"] if f["status"] == "repro_verified"]
    assert len(verified) == 2
    assert len({f["id"] for f in verified}) == 2
    assert {f["category"] for f in verified} == {"console_error", "http_500"}
