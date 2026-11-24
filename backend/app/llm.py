from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
from typing import Any, Literal

import httpx

from backend.app.config import (
    DEFAULT_INPUT_COST_PER_MILLION,
    DEFAULT_OUTPUT_COST_PER_MILLION,
    MAX_RUN_COST_USD,
    Settings,
)

logger = logging.getLogger("chaosqa.llm")


class BudgetExceededError(RuntimeError):
    """Raised when cumulative LLM spend meets or exceeds the per-run USD cap."""

    def __init__(self, total_cost_usd: float, max_cost_usd: float) -> None:
        self.total_cost_usd = total_cost_usd
        self.max_cost_usd = max_cost_usd
        super().__init__(
            f"Run LLM budget exceeded: ${total_cost_usd:.6f} >= cap ${max_cost_usd:.2f}"
        )


@dataclass
class LLMResponse:
    content: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    call_cost_usd: float
    total_cost_usd: float
    cost_source: Literal["openrouter", "estimated"]
    raw: dict[str, Any]


@dataclass
class CostTracker:
    max_cost_usd: float = MAX_RUN_COST_USD
    input_cost_per_million: float = DEFAULT_INPUT_COST_PER_MILLION
    output_cost_per_million: float = DEFAULT_OUTPUT_COST_PER_MILLION
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_cost_usd: float = 0.0

    def calculate_cost(self, prompt_tokens: int, completion_tokens: int) -> float:
        input_cost = (prompt_tokens / 1_000_000.0) * self.input_cost_per_million
        output_cost = (completion_tokens / 1_000_000.0) * self.output_cost_per_million
        return input_cost + output_cost

    def check_budget(self) -> None:
        if self.total_cost_usd >= self.max_cost_usd:
            raise BudgetExceededError(self.total_cost_usd, self.max_cost_usd)

    def record_usage(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        *,
        explicit_cost_usd: float | None = None,
    ) -> float:
        if prompt_tokens < 0 or completion_tokens < 0:
            raise ValueError("Token counts must be non-negative")
        if explicit_cost_usd is not None:
            if explicit_cost_usd < 0:
                raise ValueError("Explicit cost must be non-negative")
            call_cost = float(explicit_cost_usd)
        else:
            call_cost = self.calculate_cost(prompt_tokens, completion_tokens)

        self.total_input_tokens += prompt_tokens
        self.total_output_tokens += completion_tokens
        self.total_cost_usd += call_cost
        self.check_budget()
        return call_cost


def _resolve_azure_chat_url(base_url: str) -> str:
    """Normalize an Azure AI Foundry / Azure OpenAI endpoint to its chat completions URL."""
    cleaned = base_url.strip()
    if "/chat/completions" in cleaned:
        return cleaned
    # If the user pasted the Azure AI Foundry Responses API URL (.../openai/v1/responses),
    # rewrite it to the sibling Chat Completions endpoint while preserving any query string.
    if "/responses" in cleaned:
        path_part, sep, query_part = cleaned.partition("?")
        if path_part.rstrip("/").endswith("/responses"):
            rewritten = path_part.rstrip("/")[: -len("/responses")] + "/chat/completions"
            return f"{rewritten}?{query_part}" if sep else rewritten
    trimmed = cleaned.rstrip("/")
    if trimmed.endswith(("/openai/v1", "/models")):
        return f"{trimmed}/chat/completions"
    return f"{trimmed}/openai/v1/chat/completions"


def _is_openai_reasoning_model(model_name: str) -> bool:
    lower = model_name.strip().lower()
    return lower.startswith(("gpt-5", "o1", "o3", "o4"))


class OpenRouterClient:
    """Plain httpx LLM client supporting Gemini, Azure AI Foundry, and OpenRouter with USD budget caps."""

    def __init__(
        self,
        settings: Settings,
        *,
        tracker: CostTracker | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.tracker = tracker or CostTracker(
            max_cost_usd=settings.max_run_cost_usd,
            input_cost_per_million=settings.llm_input_cost_per_million,
            output_cost_per_million=settings.llm_output_cost_per_million,
        )
        self._external_client = http_client

    async def chat_completion(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        # Hard guard before spending any tokens
        self.tracker.check_budget()

        provider = self.settings.resolved_llm_provider()
        if provider == "gemini":
            if not self.settings.gemini_api_key:
                raise ValueError("GEMINI_API_KEY is not configured")
            raw_model = model or self.settings.gemini_model
            target_model = raw_model.removeprefix("google/")
            url = f"{self.settings.gemini_base_url.rstrip('/')}/chat/completions"
            headers = {
                "Authorization": f"Bearer {self.settings.gemini_api_key}",
                "Content-Type": "application/json",
            }
            payload: dict[str, Any] = {
                "model": target_model,
                "messages": messages,
                "temperature": temperature,
            }
        elif provider == "azure":
            if not self.settings.azure_openai_api_key:
                raise ValueError("AZURE_OPENAI_API_KEY is not configured")
            if not self.settings.azure_openai_base_url:
                raise ValueError("AZURE_OPENAI_BASE_URL is not configured")
            target_model = model or self.settings.azure_openai_model
            url = _resolve_azure_chat_url(self.settings.azure_openai_base_url)
            headers = {
                "api-key": self.settings.azure_openai_api_key,
                "Content-Type": "application/json",
            }
            payload = {
                "model": target_model,
                "messages": messages,
            }
            if not _is_openai_reasoning_model(target_model):
                payload["temperature"] = temperature
        else:
            if not self.settings.openrouter_api_key:
                raise ValueError("OPENROUTER_API_KEY is not configured")
            target_model = model or self.settings.openrouter_model
            url = f"{self.settings.openrouter_base_url.rstrip('/')}/chat/completions"
            headers = {
                "Authorization": f"Bearer {self.settings.openrouter_api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://chaosqa.local",
                "X-Title": "ChaosQA",
            }
            payload = {
                "model": target_model,
                "messages": messages,
                "temperature": temperature,
                "usage": {"include": True},
                "reasoning": {"effort": "low"},
            }

        if max_tokens is not None:
            if provider == "azure" and _is_openai_reasoning_model(target_model):
                payload["max_completion_tokens"] = max_tokens
            else:
                payload["max_tokens"] = max_tokens
        if response_format is not None:
            payload["response_format"] = response_format

        response: httpx.Response | None = None
        max_attempts = 3
        for attempt in range(max_attempts):
            if self._external_client is not None:
                response = await self._external_client.post(url, headers=headers, json=payload)
            else:
                async with httpx.AsyncClient(timeout=self.settings.llm_timeout_seconds) as client:
                    response = await client.post(url, headers=headers, json=payload)

            if not response.is_error:
                break

            detail = ""
            try:
                err_json = response.json()
                err_obj = err_json.get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    detail = str(err_obj["message"])
                elif err_obj:
                    detail = str(err_obj)
            except Exception:
                detail = response.text[:300]

            is_transient = response.status_code in (429, 502, 503, 504) or (
                response.status_code == 402 and "in-flight" in detail.lower()
            )
            if is_transient and attempt + 1 < max_attempts:
                await asyncio.sleep(2.0 * (attempt + 1))
                continue

            provider_label = {
                "gemini": "Gemini API",
                "azure": "Azure AI Foundry",
                "openrouter": "OpenRouter",
            }[provider]
            raise httpx.HTTPStatusError(
                f"{provider_label} HTTP {response.status_code}: {detail or response.reason_phrase}",
                request=response.request,
                response=response,
            )

        assert response is not None
        data = response.json()

        usage = data.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens", 0))
        completion_tokens = int(usage.get("completion_tokens", 0))
        raw_cost = usage.get("cost")
        if raw_cost is not None:
            explicit_cost: float | None = float(raw_cost)
            cost_source: Literal["openrouter", "estimated"] = "openrouter"
        else:
            explicit_cost = None
            cost_source = "estimated"

        call_cost = self.tracker.record_usage(
            prompt_tokens,
            completion_tokens,
            explicit_cost_usd=explicit_cost,
        )

        choices = data.get("choices") or []
        content = ""
        if choices:
            choice = choices[0] or {}
            message = choice.get("message") or {}
            content = message.get("content") or ""
            if not content.strip():
                finish_reason = choice.get("finish_reason")
                reasoning = message.get("reasoning") or message.get("reasoning_content") or ""
                logger.warning(
                    "LLM returned empty content (model=%s, finish_reason=%s, completion_tokens=%d, reasoning_chars=%d)",
                    data.get("model", target_model),
                    finish_reason,
                    completion_tokens,
                    len(str(reasoning)),
                )
                if response_format is not None:
                    logger.info("Retrying LLM call without response_format constraint")
                    return await self.chat_completion(
                        messages,
                        model=model,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        response_format=None,
                    )

        return LLMResponse(
            content=content,
            model=data.get("model", target_model),
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            call_cost_usd=call_cost,
            total_cost_usd=self.tracker.total_cost_usd,
            cost_source=cost_source,
            raw=data,
        )
