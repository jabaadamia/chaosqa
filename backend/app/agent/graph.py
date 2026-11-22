from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Literal

from langgraph.graph import END, START, StateGraph

from backend.app.agent.context import RunContext
from backend.app.agent.events import RunEventBus
from backend.app.agent.nodes.explorer import make_explorer_node
from backend.app.agent.nodes.reproducer import make_reproducer_node
from backend.app.agent.state import AgentState, initial_agent_state
from backend.app.browser.driver import BrowserDriver
from backend.app.browser.runner import is_managed_demo_target, reset_demo_target
from backend.app.config import Settings
from backend.app.db import DatabaseManager
from backend.app.llm import OpenRouterClient

logger = logging.getLogger("chaosqa.graph")


def _route_after_explorer(state: AgentState) -> Literal["reproducer", "explorer", "__end__"]:
    if state.get("error"):
        return END
    if state["total_cost_usd"] >= state["max_cost_usd"]:
        return END
    if state.get("suspected_bug"):
        return "reproducer"
    if state["step_count"] >= state["max_steps"]:
        return END
    history = state.get("action_history") or []
    if history and history[-1]["action"] == "done":
        return END
    return "explorer"


def _route_after_reproducer(state: AgentState) -> Literal["reproducer", "explorer", "__end__"]:
    if state.get("error"):
        return END
    if state["total_cost_usd"] >= state["max_cost_usd"]:
        return END
    # Retry reproducer if suspected_bug is still active
    if state.get("suspected_bug"):
        return "reproducer"

    # Check if we just verified a bug
    active_id = state.get("active_finding_id")
    if active_id:
        for f in state.get("findings") or []:
            if f["id"] == active_id and f["status"] == "repro_verified":
                if state["mode"] == "whitebox" or state.get("stop_on_first_bug"):
                    return END
                break

    if state["step_count"] >= state["max_steps"]:
        return END
    return "explorer"


def build_blackbox_graph(ctx: RunContext, checkpointer: Any = None):
    """Compile the Mode 1 (Black-Box Explorer -> Reproducer) LangGraph StateGraph."""
    builder = StateGraph(AgentState)
    builder.add_node("explorer", make_explorer_node(ctx))
    builder.add_node("reproducer", make_reproducer_node(ctx))

    builder.add_edge(START, "explorer")
    builder.add_conditional_edges(
        "explorer",
        _route_after_explorer,
        {
            "reproducer": "reproducer",
            "explorer": "explorer",
            END: END,
        },
    )
    builder.add_conditional_edges(
        "reproducer",
        _route_after_reproducer,
        {
            "reproducer": "reproducer",
            "explorer": "explorer",
            END: END,
        },
    )
    return builder.compile(checkpointer=checkpointer)


async def run_blackbox_agent(
    *,
    run_id: str,
    thread_id: str,
    target_url: str,
    settings: Settings,
    events: RunEventBus,
    db: DatabaseManager | None = None,
    llm_client: OpenRouterClient | None = None,
    mode: Literal["blackbox", "whitebox"] = "blackbox",
    repo_path: str | None = None,
    goal: str = "",
    stop_on_first_bug: bool = False,
    max_steps: int | None = None,
    max_cost_usd: float | None = None,
    reset_demo_on_start: bool = True,
) -> AgentState:
    """Execute a Mode 1 agent run end-to-end, managing browser lifecycle, persistence, and SSE."""
    cancel_event = events.get_cancel_event(run_id)
    screenshot_dir = Path("/tmp/chaosqa_artifacts") / run_id
    screenshot_dir.mkdir(parents=True, exist_ok=True)

    effective_max_steps = max_steps if max_steps is not None else settings.max_explore_steps
    effective_max_cost = max_cost_usd if max_cost_usd is not None else settings.max_run_cost_usd

    if llm_client is None:
        llm = OpenRouterClient(settings)
        llm.tracker.max_cost_usd = effective_max_cost
    else:
        llm = llm_client

    if reset_demo_on_start and is_managed_demo_target(target_url, settings.demo_target_port):
        await reset_demo_target(target_url)

    state = initial_agent_state(
        run_id=run_id,
        target_url=target_url,
        mode=mode,
        repo_path=repo_path,
        goal=goal,
        stop_on_first_bug=stop_on_first_bug,
        max_steps=effective_max_steps,
        max_cost_usd=effective_max_cost,
    )

    final_state: AgentState = state
    try:
        async with BrowserDriver(headless=True) as driver:
            ctx = RunContext(
                run_id=run_id,
                driver=driver,
                llm=llm,
                db=db,
                events=events,
                settings=settings,
                screenshot_dir=screenshot_dir,
                cancel_event=cancel_event,
            )
            checkpointer = db.checkpointer if db is not None else None
            graph = build_blackbox_graph(ctx, checkpointer=checkpointer)
            config: dict[str, Any] = {
                "configurable": {"thread_id": thread_id},
                "recursion_limit": max(30, effective_max_steps * 4),
            }
            result = await graph.ainvoke(state, config=config)
            final_state = result  # type: ignore[assignment]

        final_status = "cancelled" if cancel_event.is_set() else (
            "failed" if final_state.get("error") else "completed"
        )
        if db is not None:
            await db.update_run(
                run_id,
                status=final_status,
                step_count=final_state["step_count"],
                total_input_tokens=final_state["total_input_tokens"],
                total_output_tokens=final_state["total_output_tokens"],
                total_cost_usd=final_state["total_cost_usd"],
                error=final_state.get("error"),
            )

        await events.emit(
            run_id,
            "done",
            {
                "run_id": run_id,
                "status": final_status,
                "step_count": final_state["step_count"],
                "total_cost_usd": final_state["total_cost_usd"],
                "finding_count": len(
                    [f for f in final_state.get("findings") or [] if f["status"] == "repro_verified"]
                ),
                "error": final_state.get("error"),
            },
        )
        return final_state

    except asyncio.CancelledError:
        if db is not None:
            await db.update_run(
                run_id,
                status="cancelled",
                step_count=final_state.get("step_count", 0),
                total_input_tokens=llm.tracker.total_input_tokens,
                total_output_tokens=llm.tracker.total_output_tokens,
                total_cost_usd=llm.tracker.total_cost_usd,
                error="Run cancelled by user",
            )
        await events.emit(
            run_id,
            "done",
            {
                "run_id": run_id,
                "status": "cancelled",
                "total_cost_usd": llm.tracker.total_cost_usd,
            },
        )
        raise

    except Exception as exc:
        logger.exception("Agent run %s failed unexpectedly", run_id)
        if db is not None:
            await db.update_run(
                run_id,
                status="failed",
                total_input_tokens=llm.tracker.total_input_tokens,
                total_output_tokens=llm.tracker.total_output_tokens,
                total_cost_usd=llm.tracker.total_cost_usd,
                error=str(exc),
            )
        await events.emit(run_id, "error", {"message": str(exc)})
        await events.emit(
            run_id,
            "done",
            {
                "run_id": run_id,
                "status": "failed",
                "error": str(exc),
                "total_cost_usd": llm.tracker.total_cost_usd,
            },
        )
        final_state["total_input_tokens"] = llm.tracker.total_input_tokens
        final_state["total_output_tokens"] = llm.tracker.total_output_tokens
        final_state["total_cost_usd"] = llm.tracker.total_cost_usd
        final_state["error"] = str(exc)
        return final_state

    finally:
        await events.close(run_id)
