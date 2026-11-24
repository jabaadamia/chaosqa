from __future__ import annotations

import json

import httpx
import pytest

from backend.app.config import (
    DEFAULT_INPUT_COST_PER_MILLION,
    DEFAULT_OPENROUTER_MODEL,
    DEFAULT_OUTPUT_COST_PER_MILLION,
    MAX_EXPLORE_STEPS,
    MAX_PATCH_ATTEMPTS,
    MAX_REPRO_ATTEMPTS,
    MAX_RUN_COST_USD,
    Settings,
)
from backend.app.llm import BudgetExceededError, CostTracker, OpenRouterClient


def test_default_settings_match_locked_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "LLM_PROVIDER",
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "OPENROUTER_MODEL",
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
    assert settings.openrouter_model == DEFAULT_OPENROUTER_MODEL == "google/gemini-3.8-flash"
    assert settings.llm_input_cost_per_million == DEFAULT_INPUT_COST_PER_MILLION == 0.825
    assert settings.llm_output_cost_per_million == DEFAULT_OUTPUT_COST_PER_MILLION == 4.125
    assert settings.max_explore_steps == MAX_EXPLORE_STEPS == 12
    assert settings.max_repro_attempts == MAX_REPRO_ATTEMPTS == 2
    assert settings.max_patch_attempts == MAX_PATCH_ATTEMPTS == 2
    assert settings.max_run_cost_usd == MAX_RUN_COST_USD == 0.30
    assert settings.langgraph_strict_msgpack is True


def test_cost_tracker_fallback_math_gemini_3_8_flash() -> None:
    tracker = CostTracker()
    assert tracker.calculate_cost(1_000_000, 0) == pytest.approx(0.825)
    assert tracker.calculate_cost(0, 1_000_000) == pytest.approx(4.125)
    # 10k input ($0.00825) + 2k output ($0.00825) = $0.0165
    call_cost = tracker.record_usage(10_000, 2_000)
    assert call_cost == pytest.approx(0.0165)
    assert tracker.total_input_tokens == 10_000
    assert tracker.total_output_tokens == 2_000
    assert tracker.total_cost_usd == pytest.approx(0.0165)


async def test_openrouter_client_prefers_explicit_usage_cost_and_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "OPENROUTER_BASE_URL",
        "LLM_INPUT_COST_PER_MILLION",
        "LLM_OUTPUT_COST_PER_MILLION",
    ):
        monkeypatch.delenv(key, raising=False)
    captured_requests: list[dict] = []
    responses = [
        # Call 1: OpenRouter returns authoritative usage.cost (e.g. with prompt cache discount)
        {
            "model": "google/gemini-3.8-flash",
            "choices": [{"message": {"content": '{"action":"click"}'}}],
            "usage": {"prompt_tokens": 20_000, "completion_tokens": 1_000, "cost": 0.01234},
        },
        # Call 2: usage.cost omitted -> falls back to configured token rates ($0.825 / $4.125)
        {
            "model": "google/gemini-3.8-flash",
            "choices": [{"message": {"content": '{"action":"done"}'}}],
            "usage": {"prompt_tokens": 10_000, "completion_tokens": 2_000},
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("Authorization"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(200, json=responses[len(captured_requests) - 1])

    settings = Settings(
        _env_file=None,
        llm_provider="openrouter",
        gemini_api_key="",
        openrouter_api_key="test-key",
        openrouter_model="google/gemini-3.8-flash",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenRouterClient(settings, http_client=http_client)

        r1 = await client.chat_completion([{"role": "user", "content": "step 1"}])
        r2 = await client.chat_completion([{"role": "user", "content": "step 2"}])

    # Call 1 uses explicit OpenRouter cost verbatim
    assert r1.cost_source == "openrouter"
    assert r1.call_cost_usd == pytest.approx(0.01234)
    assert r1.content == '{"action":"click"}'

    # Call 2 falls back to token rates: 10k * 0.825/1M + 2k * 4.125/1M = 0.0165
    assert r2.cost_source == "estimated"
    assert r2.call_cost_usd == pytest.approx(0.0165)
    assert r2.total_cost_usd == pytest.approx(0.02884)
    assert client.tracker.total_input_tokens == 30_000
    assert client.tracker.total_output_tokens == 3_000

    assert captured_requests[0]["url"] == "https://openrouter.ai/api/v1/chat/completions"
    assert captured_requests[0]["auth"] == "Bearer test-key"
    assert captured_requests[0]["body"]["model"] == "google/gemini-3.8-flash"
    assert captured_requests[0]["body"]["usage"] == {"include": True}


async def test_openrouter_client_aborts_at_hard_budget_cap() -> None:
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(
            200,
            json={
                "model": "google/gemini-3.8-flash",
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 5_000, "completion_tokens": 1_000, "cost": 0.30},
            },
        )

    settings = Settings(
        _env_file=None,
        llm_provider="openrouter",
        gemini_api_key="",
        openrouter_api_key="test-key",
        max_run_cost_usd=0.30,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenRouterClient(settings, http_client=http_client)

        with pytest.raises(BudgetExceededError) as exc_info:
            await client.chat_completion([{"role": "user", "content": "expensive call"}])

        assert exc_info.value.total_cost_usd == pytest.approx(0.30)
        assert exc_info.value.max_cost_usd == pytest.approx(0.30)
        assert call_count == 1

        # Subsequent call must abort BEFORE touching the HTTP transport
        with pytest.raises(BudgetExceededError):
            await client.chat_completion([{"role": "user", "content": "blocked call"}])

        assert call_count == 1


async def test_openrouter_client_requires_api_key() -> None:
    settings = Settings(
        _env_file=None,
        llm_provider="openrouter",
        gemini_api_key="",
        openrouter_api_key="",
    )
    client = OpenRouterClient(settings)
    with pytest.raises(ValueError, match="OPENROUTER_API_KEY"):
        await client.chat_completion([{"role": "user", "content": "hello"}])


async def test_gemini_provider_routing_and_estimated_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "GEMINI_MODEL",
        "GEMINI_BASE_URL",
        "LLM_INPUT_COST_PER_MILLION",
        "LLM_OUTPUT_COST_PER_MILLION",
    ):
        monkeypatch.delenv(key, raising=False)
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("Authorization"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(
            200,
            json={
                "model": "gemini-3.8-flash",
                "choices": [{"message": {"content": '{"action":"done"}'}}],
                "usage": {"prompt_tokens": 10_000, "completion_tokens": 2_000},
            },
        )

    settings = Settings(
        _env_file=None,
        llm_provider="auto",
        gemini_api_key="test-gemini-key",
        openrouter_api_key="unused-openrouter-key",
    )
    assert settings.resolved_llm_provider() == "gemini"
    assert settings.resolved_llm_model() == "gemini-3.8-flash"

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenRouterClient(settings, http_client=http_client)
        resp = await client.chat_completion(
            [{"role": "user", "content": "hi"}],
            model="google/gemini-3.8-flash",
        )

    assert resp.cost_source == "estimated"
    assert resp.call_cost_usd == pytest.approx(0.0165)
    assert captured[0]["url"] == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
    assert captured[0]["auth"] == "Bearer test-gemini-key"
    assert captured[0]["body"]["model"] == "gemini-3.8-flash"
    assert "usage" not in captured[0]["body"]


async def test_openrouter_retries_without_response_format_on_empty_content() -> None:
    captured_bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_bodies.append(body)
        if len(captured_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "model": "nvidia/nemotron-3.5-lightning:free",
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {"content": "", "reasoning": "thinking..."},
                        }
                    ],
                    "usage": {"prompt_tokens": 500, "completion_tokens": 200, "cost": 0.0},
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "nvidia/nemotron-3.5-lightning:free",
                "choices": [{"finish_reason": "stop", "message": {"content": '{"action":"done"}'}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 50, "cost": 0.0},
            },
        )

    settings = Settings(
        _env_file=None,
        llm_provider="openrouter",
        gemini_api_key="",
        openrouter_api_key="test-key",
        openrouter_model="nvidia/nemotron-3.5-lightning:free",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = OpenRouterClient(settings, http_client=http_client)
        resp = await client.chat_completion(
            [{"role": "user", "content": "step"}],
            response_format={"type": "json_object"},
        )

    assert len(captured_bodies) == 2
    assert captured_bodies[0]["response_format"] == {"type": "json_object"}
    assert captured_bodies[0]["reasoning"] == {"effort": "low"}
    assert "response_format" not in captured_bodies[1]
    assert resp.content == '{"action":"done"}'


async def test_azure_provider_routing_v1_and_classic_and_reasoning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for key in (
        "LLM_PROVIDER",
        "GEMINI_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_BASE_URL",
        "AZURE_OPENAI_MODEL",
        "LLM_INPUT_COST_PER_MILLION",
        "LLM_OUTPUT_COST_PER_MILLION",
    ):
        monkeypatch.delenv(key, raising=False)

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
                "model": "gpt-4.1-mini",
                "choices": [{"message": {"content": '{"action":"done"}'}}],
                "usage": {"prompt_tokens": 10_000, "completion_tokens": 1_000},
            },
        )

    # 1) Plain resource root -> appends /openai/v1/chat/completions
    s_root = Settings(
        _env_file=None,
        llm_provider="azure",
        azure_openai_api_key="az-key-1",
        azure_openai_base_url="https://my-foundry.openai.azure.com/",
        azure_openai_model="gpt-4.1-mini",
        llm_input_cost_per_million=0.40,
        llm_output_cost_per_million=1.60,
    )
    assert s_root.resolved_llm_provider() == "azure"
    assert s_root.resolved_llm_model() == "gpt-4.1-mini"

    # 2) Full classic deployment URL -> preserved verbatim
    classic_url = (
        "https://my-foundry.openai.azure.com/openai/deployments/gpt-4.1-mini/"
        "chat/completions?api-version=2025-01-01-preview"
    )
    s_classic = Settings(
        _env_file=None,
        llm_provider="azure",
        azure_openai_api_key="az-key-2",
        azure_openai_base_url=classic_url,
        azure_openai_model="gpt-4.1-mini",
    )

    # 3) Reasoning model (gpt-5-mini) + Responses API URL pasted from AI Foundry portal
    s_gpt5 = Settings(
        _env_file=None,
        llm_provider="azure",
        azure_openai_api_key="az-key-3",
        azure_openai_base_url=(
            "https://my-foundry.services.ai.azure.com/api/projects/my-proj/openai/v1/responses"
        ),
        azure_openai_model="gpt-5-mini",
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        r1 = await OpenRouterClient(s_root, http_client=http_client).chat_completion(
            [{"role": "user", "content": "hi"}],
            max_tokens=1024,
        )
        await OpenRouterClient(s_classic, http_client=http_client).chat_completion(
            [{"role": "user", "content": "hi"}],
            max_tokens=1024,
        )
        await OpenRouterClient(s_gpt5, http_client=http_client).chat_completion(
            [{"role": "user", "content": "hi"}],
            max_tokens=2048,
        )

    assert r1.cost_source == "estimated"
    # 10k * 0.40/1M + 1k * 1.60/1M = 0.004 + 0.0016 = 0.0056
    assert r1.call_cost_usd == pytest.approx(0.0056)

    assert captured[0]["url"] == "https://my-foundry.openai.azure.com/openai/v1/chat/completions"
    assert captured[0]["api_key"] == "az-key-1"
    assert captured[0]["body"]["max_tokens"] == 1024
    assert captured[0]["body"]["temperature"] == 0.0
    assert "reasoning" not in captured[0]["body"]

    assert captured[1]["url"] == classic_url
    assert captured[1]["api_key"] == "az-key-2"

    assert (
        captured[2]["url"]
        == "https://my-foundry.services.ai.azure.com/api/projects/my-proj/openai/v1/chat/completions"
    )
    assert captured[2]["api_key"] == "az-key-3"
    assert captured[2]["body"]["max_completion_tokens"] == 2048
    assert "max_tokens" not in captured[2]["body"]
    assert "temperature" not in captured[2]["body"]
