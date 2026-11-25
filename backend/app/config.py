from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Hard budget guardrails (AGENTS.md Rule 3)
MAX_EXPLORE_STEPS = 12
MAX_REPRO_ATTEMPTS = 2
MAX_PATCH_ATTEMPTS = 2
MAX_RUN_COST_USD = 0.30

# Locked Azure AI Foundry model defaults (GPT-6 Luna, $/1M tokens)
DEFAULT_AZURE_MODEL = "gpt-6-luna"
DEFAULT_INPUT_COST_PER_MILLION = 0.10
DEFAULT_OUTPUT_COST_PER_MILLION = 0.50


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: str = Field(
        default="postgresql://chaosqa:chaosqa@localhost:5432/chaosqa",
        description="PostgreSQL connection string (local Docker Postgres or Azure Postgres)",
    )

    # Azure AI Foundry / Azure OpenAI (plain httpx client)
    azure_openai_api_key: str = Field(default="")
    azure_openai_base_url: str = Field(default="")
    azure_openai_model: str = Field(default=DEFAULT_AZURE_MODEL)
    azure_reasoning_effort: str = Field(default="low")
    llm_input_cost_per_million: float = Field(default=DEFAULT_INPUT_COST_PER_MILLION)
    llm_output_cost_per_million: float = Field(default=DEFAULT_OUTPUT_COST_PER_MILLION)
    llm_timeout_seconds: float = Field(default=60.0)

    def resolved_llm_provider(self) -> str:
        return "azure"

    def resolved_llm_model(self) -> str:
        return self.azure_openai_model

    # Hard agent budget guardrails
    max_explore_steps: int = Field(default=MAX_EXPLORE_STEPS)
    max_repro_attempts: int = Field(default=MAX_REPRO_ATTEMPTS)
    max_patch_attempts: int = Field(default=MAX_PATCH_ATTEMPTS)
    max_run_cost_usd: float = Field(default=MAX_RUN_COST_USD)

    # Operational public-deployment guardrails (0 disables)
    max_active_runs: int = Field(default=1)
    max_daily_cost_usd: float = Field(default=2.00)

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
