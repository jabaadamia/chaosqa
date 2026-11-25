from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import re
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
    cost_source: Literal["reported", "estimated"]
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


_REASONING_TOKEN_RE = re.compile(r"(?:^|[-_./\s])(luna|sol|astra)(?:$|[-_./\s])")


def _is_openai_reasoning_model(model_name: str) -> bool:
    lower = model_name.strip().lower()
    if lower.startswith(("gpt-5", "gpt-6", "o1", "o3", "o4")):
        return True
    return bool(_REASONING_TOKEN_RE.search(lower))


class LLMClient:
    """Plain httpx Azure AI Foundry LLM client with token accounting and hard USD budget caps."""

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
        payload: dict[str, Any] = {
            "model": target_model,
            "messages": messages,
        }
        is_reasoning = _is_openai_reasoning_model(target_model)
        if not is_reasoning:
            payload["temperature"] = temperature
        elif self.settings.azure_reasoning_effort:
            payload["reasoning_effort"] = self.settings.azure_reasoning_effort

        if max_tokens is not None:
            if is_reasoning:
                payload["max_completion_tokens"] = max_tokens
            else:
                payload["max_tokens"] = max_tokens
        if response_format is not None:
            payload["response_format"] = response_format

        response: httpx.Response | None = None
        max_attempts = 3
        for attempt in range(max_attempts):
            try:
                if self._external_client is not None:
                    response = await self._external_client.post(url, headers=headers, json=payload)
                else:
                    async with httpx.AsyncClient(timeout=self.settings.llm_timeout_seconds) as client:
                        response = await client.post(url, headers=headers, json=payload)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                err_detail = str(exc).strip() or type(exc).__name__
                logger.warning(
                    "Azure AI Foundry transport error on attempt %d/%d: %s (%s)",
                    attempt + 1,
                    max_attempts,
                    type(exc).__name__,
                    err_detail,
                )
                if attempt + 1 < max_attempts:
                    await asyncio.sleep(2.0 * (attempt + 1))
                    continue
                raise RuntimeError(
                    f"Azure AI Foundry request failed after {max_attempts} attempts "
                    f"({type(exc).__name__}: {err_detail})"
                ) from exc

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

            is_transient = response.status_code in (429, 502, 503, 504)
            if is_transient and attempt + 1 < max_attempts:
                await asyncio.sleep(2.0 * (attempt + 1))
                continue

            raise httpx.HTTPStatusError(
                f"Azure AI Foundry HTTP {response.status_code}: {detail or response.reason_phrase}",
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
            cost_source: Literal["reported", "estimated"] = "reported"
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
