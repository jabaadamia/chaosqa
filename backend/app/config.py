from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Hard budget guardrails (AGENTS.md Rule 3)
MAX_EXPLORE_STEPS = 12
MAX_REPRO_ATTEMPTS = 2
MAX_PATCH_ATTEMPTS = 2
MAX_RUN_COST_USD = 0.30

# Locked Gemini 3.8 Flash model slugs
# Fallback rates ($/1M tokens) used when provider omits explicit usage.cost
DEFAULT_OPENROUTER_MODEL = "google/gemini-3.8-flash"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_INPUT_COST_PER_MILLION = 0.825
DEFAULT_OUTPUT_COST_PER_MILLION = 4.125


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: str = Field(
        default="postgresql://chaosqa:chaosqa@localhost:5432/chaosqa",
        description="PostgreSQL connection string (local Docker Postgres or Neon)",
    )

    # LLM provider selection ("auto" prefers GEMINI_API_KEY, then AZURE_OPENAI_API_KEY, else OpenRouter)
    llm_provider: Literal["auto", "gemini", "openrouter", "azure"] = Field(default="auto")

    # Google AI Studio (Gemini OpenAI-compatible endpoint)
    gemini_api_key: str = Field(default="")
    gemini_base_url: str = Field(
        default="https://generativelanguage.googleapis.com/v1beta/openai"
    )
    gemini_model: str = Field(default=DEFAULT_GEMINI_MODEL)

    # Azure AI Foundry / Azure OpenAI (OpenAI-compatible v1 or deployment endpoint)
    azure_openai_api_key: str = Field(default="")
    azure_openai_base_url: str = Field(default="")
    azure_openai_model: str = Field(default="gpt-4.1-mini")

    # OpenRouter LLM configuration
    openrouter_api_key: str = Field(default="")
    openrouter_base_url: str = Field(default="https://openrouter.ai/api/v1")
    openrouter_model: str = Field(default=DEFAULT_OPENROUTER_MODEL)
    llm_input_cost_per_million: float = Field(default=DEFAULT_INPUT_COST_PER_MILLION)
    llm_output_cost_per_million: float = Field(default=DEFAULT_OUTPUT_COST_PER_MILLION)
    llm_timeout_seconds: float = Field(default=60.0)

    def resolved_llm_provider(self) -> Literal["gemini", "openrouter", "azure"]:
        if self.llm_provider in ("gemini", "openrouter", "azure"):
            return self.llm_provider
        if self.gemini_api_key:
            return "gemini"
        if self.azure_openai_api_key and self.azure_openai_base_url:
            return "azure"
        return "openrouter"

    def resolved_llm_model(self) -> str:
        provider = self.resolved_llm_provider()
        if provider == "gemini":
            return self.gemini_model
        if provider == "azure":
            return self.azure_openai_model
        return self.openrouter_model

    # Hard budget guardrails
    max_explore_steps: int = Field(default=MAX_EXPLORE_STEPS)
    max_repro_attempts: int = Field(default=MAX_REPRO_ATTEMPTS)
    max_patch_attempts: int = Field(default=MAX_PATCH_ATTEMPTS)
    max_run_cost_usd: float = Field(default=MAX_RUN_COST_USD)

    # LangGraph checkpointer requirement
    langgraph_strict_msgpack: bool = Field(default=True)

    # Server & bundled demo_target management
    app_host: str = Field(default="0.0.0.0")
    app_port: int = Field(default=8080)
    demo_target_host: str = Field(default="127.0.0.1")
    demo_target_port: int = Field(default=8081)
    demo_target_repo_path: str = Field(default="/tmp/demo_target_repo")
    manage_demo_target: bool = Field(default=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()
