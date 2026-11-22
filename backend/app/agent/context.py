from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from backend.app.agent.events import RunEventBus
from backend.app.browser.driver import BrowserDriver
from backend.app.config import Settings
from backend.app.db import DatabaseManager
from backend.app.llm import OpenRouterClient


@dataclass
class RunContext:
    """Non-serializable runtime dependencies injected into LangGraph nodes via closures."""

    run_id: str
    driver: BrowserDriver | None
    llm: OpenRouterClient | None
    db: DatabaseManager | None
    events: RunEventBus
    settings: Settings
    screenshot_dir: Path
    cancel_event: asyncio.Event
