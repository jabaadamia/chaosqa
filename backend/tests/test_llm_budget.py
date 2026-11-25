from __future__ import annotations

import json

import httpx
import pytest

from backend.app.config import (
    DEFAULT_AZURE_MODEL,
    DEFAULT_INPUT_COST_PER_MILLION,
    DEFAULT_OUTPUT_COST_PER_MILLION,
    MAX_EXPLORE_STEPS,
    MAX_PATCH_ATTEMPTS,
    MAX_REPRO_ATTEMPTS,
    MAX_RUN_COST_USD,
    Settings,
)
from backend.app.llm import BudgetExceededError, CostTracker, LLMClient, _is_openai_reasoning_model


def test_default_settings_match_locked_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "AZURE_OPENAI_MODEL",
        "AZURE_REASONING_EFFORT",
        "LLM_INPUT_COST_PER_MILLION",
        "LLM_OUTPUT_COST_PER_MILLION",
        "MAX_EXPLORE_STEPS",
        "MAX_REPRO_ATTEMPTS",
        "MAX_PATCH_ATTEMPTS",
        "MAX_RUN_COST_USD",
        "LANGGRAPH_STRICT_MSGPACK",
    ):
        monkeypatch.delenv(key, raising=False)

    settings = Settings(_env_file=None)
    assert settings.resolved_llm_provider() == "azure"
    assert settings.azure_openai_model == DEFAULT_AZURE_MODEL == "gpt-6-luna"
    assert settings.resolved_llm_model() == "gpt-6-luna"
    assert settings.azure_reasoning_effort == "low"
    assert settings.llm_input_cost_per_million == DEFAULT_INPUT_COST_PER_MILLION == 0.10
    assert settings.llm_output_cost_per_million == DEFAULT_OUTPUT_COST_PER_MILLION == 0.50
    assert settings.max_explore_steps == MAX_EXPLORE_STEPS == 12
    assert settings.max_repro_attempts == MAX_REPRO_ATTEMPTS == 2
    assert settings.max_patch_attempts == MAX_PATCH_ATTEMPTS == 2
    assert settings.max_run_cost_usd == MAX_RUN_COST_USD == 0.30
    assert settings.langgraph_strict_msgpack is True


def test_cost_tracker_math_gpt6_luna() -> None:
    tracker = CostTracker()
    assert tracker.calculate_cost(1_000_000, 0) == pytest.approx(0.10)
    assert tracker.calculate_cost(0, 1_000_000) == pytest.approx(0.50)
    # 50k input ($0.005) + 4k output ($0.002) = $0.007
    call_cost = tracker.record_usage(50_000, 4_000)
    assert call_cost == pytest.approx(0.007)
    assert tracker.total_input_tokens == 50_000
    assert tracker.total_output_tokens == 4_000
    assert tracker.total_cost_usd == pytest.approx(0.007)


async def test_llm_client_aborts_at_hard_budget_cap() -> None:
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(
            200,
            json={
                "model": "gpt-6-luna",
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 5_000, "completion_tokens": 1_000, "cost": 0.30},
            },
        )

    settings = Settings(
        _env_file=None,
        azure_openai_api_key="test-key",
        azure_openai_base_url="https://my-foundry.services.ai.azure.com/openai/v1",
        max_run_cost_usd=0.30,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = LLMClient(settings, http_client=http_client)

        with pytest.raises(BudgetExceededError) as exc_info:
            await client.chat_completion([{"role": "user", "content": "expensive call"}])

        assert exc_info.value.total_cost_usd == pytest.approx(0.30)
        assert exc_info.value.max_cost_usd == pytest.approx(0.30)
        assert call_count == 1

        # Subsequent call must abort BEFORE touching the HTTP transport
        with pytest.raises(BudgetExceededError):
            await client.chat_completion([{"role": "user", "content": "blocked call"}])

        assert call_count == 1


async def test_llm_client_requires_azure_credentials() -> None:
    s_no_key = Settings(
        _env_file=None,
        azure_openai_api_key="",
        azure_openai_base_url="https://my-foundry.services.ai.azure.com/openai/v1",
    )
    with pytest.raises(ValueError, match="AZURE_OPENAI_API_KEY"):
        await LLMClient(s_no_key).chat_completion([{"role": "user", "content": "hello"}])

    s_no_url = Settings(
        _env_file=None,
        azure_openai_api_key="az-key",
        azure_openai_base_url="",
    )
    with pytest.raises(ValueError, match="AZURE_OPENAI_BASE_URL"):
        await LLMClient(s_no_url).chat_completion([{"role": "user", "content": "hello"}])


async def test_llm_client_retries_without_response_format_on_empty_content() -> None:
    captured_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        if len(captured_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "model": "gpt-6-luna",
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {"content": "", "reasoning": "thinking..."},
                        }
                    ],
                    "usage": {"prompt_tokens": 500, "completion_tokens": 200},
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "gpt-6-luna",
                "choices": [{"finish_reason": "stop", "message": {"content": '{"action":"done"}'}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 50},
            },
        )

    settings = Settings(
        _env_file=None,
        azure_openai_api_key="az-key",
        azure_openai_base_url="https://my-foundry.services.ai.azure.com/openai/v1",
        azure_openai_model="gpt-6-luna",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = LLMClient(settings, http_client=http_client)
        resp = await client.chat_completion(
            [{"role": "user", "content": "step"}],
            response_format={"type": "json_object"},
        )

    assert len(captured_bodies) == 2
    assert captured_bodies[0]["response_format"] == {"type": "json_object"}
    assert "response_format" not in captured_bodies[1]
    assert resp.content == '{"action":"done"}'


async def test_azure_routing_v1_classic_responses_and_reasoning() -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "url": str(request.url),
                "api_key": request.headers.get("api-key"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(
            200,
            json={
                "model": "gpt-6-luna",
                "choices": [{"message": {"content": '{"action":"done"}'}}],
                "usage": {"prompt_tokens": 10_000, "completion_tokens": 1_000},
            },
        )

    # 1) Plain resource root + non-reasoning model -> appends /openai/v1/chat/completions
    s_root = Settings(
        _env_file=None,
        azure_openai_api_key="az-key-1",
        azure_openai_base_url="https://my-foundry.openai.azure.com/",
        azure_openai_model="gpt-4.1-mini",
        llm_input_cost_per_million=0.40,
        llm_output_cost_per_million=1.60,
    )

    # 2) Full classic deployment URL -> preserved verbatim
    classic_url = (
        "https://my-foundry.openai.azure.com/openai/deployments/gpt-4.1-mini/"
        "chat/completions?api-version=2025-01-01-preview"
    )
    s_classic = Settings(
        _env_file=None,
        azure_openai_api_key="az-key-2",
        azure_openai_base_url=classic_url,
        azure_openai_model="gpt-4.1-mini",
    )

    # 3) GPT-6 Luna + Responses API URL pasted from AI Foundry portal
    s_luna = Settings(
        _env_file=None,
        azure_openai_api_key="az-key-3",
        azure_openai_base_url=(
            "https://my-foundry.services.ai.azure.com/api/projects/my-proj/openai/v1/responses"
        ),
        azure_openai_model="gpt-6-luna",
        azure_reasoning_effort="low",
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        r1 = await LLMClient(s_root, http_client=http_client).chat_completion(
            [{"role": "user", "content": "hi"}],
            max_tokens=1024,
        )
        await LLMClient(s_classic, http_client=http_client).chat_completion(
            [{"role": "user", "content": "hi"}],
            max_tokens=1024,
        )
        await LLMClient(s_luna, http_client=http_client).chat_completion(
            [{"role": "user", "content": "hi"}],
            max_tokens=2048,
        )

    assert r1.cost_source == "estimated"
    assert r1.call_cost_usd == pytest.approx(0.0056)

    assert captured[0]["url"] == "https://my-foundry.openai.azure.com/openai/v1/chat/completions"
    assert captured[0]["api_key"] == "az-key-1"
    assert captured[0]["body"]["max_tokens"] == 1024
    assert captured[0]["body"]["temperature"] == 0.0
    assert "reasoning_effort" not in captured[0]["body"]

    assert captured[1]["url"] == classic_url
    assert captured[1]["api_key"] == "az-key-2"

    assert (
        captured[2]["url"]
        == "https://my-foundry.services.ai.azure.com/api/projects/my-proj/openai/v1/chat/completions"
    )
    assert captured[2]["api_key"] == "az-key-3"
    assert captured[2]["body"]["max_completion_tokens"] == 2048
    assert captured[2]["body"]["reasoning_effort"] == "low"
    assert "max_tokens" not in captured[2]["body"]
    assert "temperature" not in captured[2]["body"]


def test_reasoning_model_detection_boundaries() -> None:
    assert _is_openai_reasoning_model("gpt-6-luna") is True
    assert _is_openai_reasoning_model("gpt-6-sol") is True
    assert _is_openai_reasoning_model("gpt-6-astra") is True
    assert _is_openai_reasoning_model("gpt-5-mini") is True
    assert _is_openai_reasoning_model("luna") is True
    assert _is_openai_reasoning_model("gpt-4.1-mini") is False
    assert _is_openai_reasoning_model("my-solution-gpt41") is False


async def test_llm_client_retries_transient_read_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    async def _fast_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ReadTimeout("")
        return httpx.Response(
            200,
            json={
                "model": "gpt-6-luna",
                "choices": [{"message": {"content": '{"action":"done"}'}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20},
            },
        )

    settings = Settings(
        _env_file=None,
        azure_openai_api_key="az-key",
        azure_openai_base_url="https://my-foundry.services.ai.azure.com/openai/v1",
        azure_openai_model="gpt-6-luna",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        resp = await LLMClient(settings, http_client=http_client).chat_completion(
            [{"role": "user", "content": "hi"}]
        )
    assert attempts["n"] == 2
    assert resp.content == '{"action":"done"}'

    # When all retries time out, raise a descriptive non-empty error message
    def always_timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("")

    async with httpx.AsyncClient(transport=httpx.MockTransport(always_timeout)) as http_client:
        with pytest.raises(RuntimeError, match="ReadTimeout"):
            await LLMClient(settings, http_client=http_client).chat_completion(
                [{"role": "user", "content": "hi"}]
            )
