from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Literal

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from backend.app.agent.context import RunContext
from backend.app.agent.events import RunEventBus
from backend.app.agent.nodes.explorer import make_explorer_node
from backend.app.agent.nodes.fixer import make_fixer_node
from backend.app.agent.nodes.human_gate import make_human_gate_node
from backend.app.agent.nodes.reproducer import make_reproducer_node
from backend.app.agent.nodes.verifier import make_verifier_node
from backend.app.agent.state import AgentState, initial_agent_state
from backend.app.agent.worktree import remove_worktree
from backend.app.browser.driver import BrowserDriver
from backend.app.browser.runner import is_managed_demo_target, reset_demo_target
from backend.app.config import Settings
from backend.app.db import DatabaseManager
from backend.app.llm import LLMClient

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


def _route_after_reproducer(
    state: AgentState,
) -> Literal["reproducer", "fixer", "explorer", "__end__"]:
    if state.get("error"):
        return END
    if state["total_cost_usd"] >= state["max_cost_usd"]:
        return END
    if state.get("suspected_bug"):
        return "reproducer"

    active_id = state.get("active_finding_id")
    if active_id:
        for f in state.get("findings") or []:
            if f["id"] == active_id and f["status"] == "repro_verified":
                if state["mode"] == "whitebox":
                    return "fixer"
                if state.get("stop_on_first_bug"):
                    return END
                break

    if state["step_count"] >= state["max_steps"]:
        return END
    return "explorer"


def _make_route_after_fixer(max_patch_attempts: int):
    def _route_after_fixer(state: AgentState) -> Literal["fixer", "verifier", "__end__"]:
        if state.get("error"):
            return END
        if state["total_cost_usd"] >= state["max_cost_usd"]:
            return END
        if state.get("patch_feedback") and state.get("patch_attempts", 0) < max_patch_attempts:
            return "fixer"
        if state.get("worktree_path"):
            return "verifier"
        return END

    return _route_after_fixer


def _make_route_after_verifier(max_patch_attempts: int):
    def _route_after_verifier(state: AgentState) -> Literal["human_gate", "fixer", "__end__"]:
        if state.get("error"):
            return END
        active_id = state.get("active_finding_id")
        for f in state.get("findings") or []:
            if f["id"] == active_id and f["status"] == "fix_verified":
                return "human_gate"
        if state.get("patch_feedback") and state.get("patch_attempts", 0) < max_patch_attempts:
            return "fixer"
        return END

    return _route_after_verifier


def build_agent_graph(ctx: RunContext, checkpointer: Any = None):
    """Compile the full two-mode (Black-Box + White-Box HITL) LangGraph StateGraph."""
    builder = StateGraph(AgentState)
    builder.add_node("explorer", make_explorer_node(ctx))
    builder.add_node("reproducer", make_reproducer_node(ctx))
    builder.add_node("fixer", make_fixer_node(ctx))
    builder.add_node("verifier", make_verifier_node(ctx))
    builder.add_node("human_gate", make_human_gate_node(ctx))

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
            "fixer": "fixer",
            "explorer": "explorer",
            END: END,
        },
    )
    builder.add_conditional_edges(
        "fixer",
        _make_route_after_fixer(ctx.settings.max_patch_attempts),
        {
            "fixer": "fixer",
            "verifier": "verifier",
            END: END,
        },
    )
    builder.add_conditional_edges(
        "verifier",
        _make_route_after_verifier(ctx.settings.max_patch_attempts),
        {
            "human_gate": "human_gate",
            "fixer": "fixer",
            END: END,
        },
    )
    builder.add_edge("human_gate", END)
    return builder.compile(checkpointer=checkpointer)


# Backwards-compatible alias for Milestone 2 tests/callers
build_blackbox_graph = build_agent_graph


def _extract_interrupt_payload(result: Any) -> dict[str, Any] | None:
    if not isinstance(result, dict):
        return None
    interrupts = result.get("__interrupt__")
    if not interrupts:
        return None
    first = interrupts[0]
    val = getattr(first, "value", first)
    return val if isinstance(val, dict) else {"value": val}


async def run_agent(
    *,
    run_id: str,
    thread_id: str,
    target_url: str,
    settings: Settings,
    events: RunEventBus,
    db: DatabaseManager | None = None,
    llm_client: LLMClient | None = None,
    mode: Literal["blackbox", "whitebox"] = "blackbox",
    repo_path: str | None = None,
    goal: str = "",
    stop_on_first_bug: bool = False,
    max_steps: int | None = None,
    max_cost_usd: float | None = None,
    reset_demo_on_start: bool = True,
) -> AgentState:
    """Execute a Black-Box or White-Box agent run, pausing cleanly at human_gate interrupt()."""
    cancel_event = events.get_cancel_event(run_id)
    screenshot_dir = Path("/tmp/chaosqa_artifacts") / run_id
    screenshot_dir.mkdir(parents=True, exist_ok=True)

    effective_max_steps = max_steps if max_steps is not None else settings.max_explore_steps
    effective_max_cost = max_cost_usd if max_cost_usd is not None else settings.max_run_cost_usd

    if llm_client is None:
        llm = LLMClient(settings)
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
    paused_at_interrupt = False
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
            graph = build_agent_graph(ctx, checkpointer=checkpointer)
            config: dict[str, Any] = {
                "configurable": {"thread_id": thread_id},
                "recursion_limit": max(30, effective_max_steps * 4 + 10),
            }
            result = await graph.ainvoke(state, config=config)
            final_state = result  # type: ignore[assignment]

        # BrowserDriver is now cleanly closed BEFORE waiting on human approval!
        interrupt_payload = _extract_interrupt_payload(final_state)
        if interrupt_payload is not None:
            paused_at_interrupt = True
            if db is not None:
                await db.update_run(
                    run_id,
                    status="awaiting_approval",
                    step_count=final_state["step_count"],
                    total_input_tokens=final_state["total_input_tokens"],
                    total_output_tokens=final_state["total_output_tokens"],
                    total_cost_usd=final_state["total_cost_usd"],
                )
            await events.emit(run_id, "interrupt", interrupt_payload)
            return final_state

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
                    [
                        f
                        for f in final_state.get("findings") or []
                        if f["status"] in ("repro_verified", "fix_verified", "approved")
                    ]
                ),
                "error": final_state.get("error"),
            },
        )
        return final_state

    except asyncio.CancelledError:
        wt_path = Path(final_state.get("worktree_path") or f"/tmp/chaosqa_wt_{run_id}")
        if wt_path.exists():
            remove_worktree(
                Path(final_state.get("repo_path") or settings.demo_target_repo_path),
                wt_path,
            )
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
        err_msg = str(exc).strip() or f"{type(exc).__name__} (no error details)"
        wt_path = Path(final_state.get("worktree_path") or f"/tmp/chaosqa_wt_{run_id}")
        if wt_path.exists():
            remove_worktree(
                Path(final_state.get("repo_path") or settings.demo_target_repo_path),
                wt_path,
            )
        if db is not None:
            await db.update_run(
                run_id,
                status="failed",
                total_input_tokens=llm.tracker.total_input_tokens,
                total_output_tokens=llm.tracker.total_output_tokens,
                total_cost_usd=llm.tracker.total_cost_usd,
                error=err_msg,
            )
        await events.emit(run_id, "error", {"message": err_msg})
        await events.emit(
            run_id,
            "done",
            {
                "run_id": run_id,
                "status": "failed",
                "error": err_msg,
                "total_cost_usd": llm.tracker.total_cost_usd,
            },
        )
        final_state["total_input_tokens"] = llm.tracker.total_input_tokens
        final_state["total_output_tokens"] = llm.tracker.total_output_tokens
        final_state["total_cost_usd"] = llm.tracker.total_cost_usd
        final_state["error"] = err_msg
        return final_state

    finally:
        if not paused_at_interrupt:
            await events.close(run_id)


# Backwards-compatible alias for Milestone 2 tests/callers
run_blackbox_agent = run_agent


async def resume_agent_decision(
    *,
    run_id: str,
    thread_id: str,
    decision: Literal["approve", "reject"],
    settings: Settings,
    events: RunEventBus,
    db: DatabaseManager,
) -> AgentState:
    """Resume a White-Box run paused at human_gate interrupt() with approve or reject."""
    cancel_event = events.get_cancel_event(run_id)
    screenshot_dir = Path("/tmp/chaosqa_artifacts") / run_id
    ctx = RunContext(
        run_id=run_id,
        driver=None,
        llm=None,
        db=db,
        events=events,
        settings=settings,
        screenshot_dir=screenshot_dir,
        cancel_event=cancel_event,
    )
    graph = build_agent_graph(ctx, checkpointer=db.checkpointer)
    config: dict[str, Any] = {"configurable": {"thread_id": thread_id}}

    try:
        result = await graph.ainvoke(Command(resume=decision), config=config)
        final_state: AgentState = result  # type: ignore[assignment]

        final_status = "failed" if final_state.get("error") else "completed"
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
                "human_decision": decision,
                "step_count": final_state["step_count"],
                "total_cost_usd": final_state["total_cost_usd"],
                "error": final_state.get("error"),
            },
        )
        return final_state
    finally:
        await events.close(run_id)
