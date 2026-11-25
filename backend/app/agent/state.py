from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

from backend.app.config import MAX_EXPLORE_STEPS, MAX_RUN_COST_USD


class ActionRecord(TypedDict):
    step: int
    action: str  # click | dblclick | fill | press | select | scroll | resize | navigate | done
    target: str  # role locator, label, or URL
    value: str | None
    url_after: str
    error: str | None
    console_errors: list[str]
    http_errors: list[dict[str, Any]]  # {"status": int, "method": str, "url": str, "body_snippet": str}
    thought: NotRequired[str]
    expected_outcome: NotRequired[str]
    observed_diff: NotRequired[str]


class Finding(TypedDict):
    id: str
    title: str
    severity: str  # high | medium | low
    category: str  # http_500 | console_error | logic_bug | ui_crash
    summary: str
    evidence: dict[str, Any]  # console_errors, http_errors, screenshot_path (never raw base64)
    repro_script: str | None
    repro_output: str | None
    status: str  # investigating | discarded | repro_verified | patching | fix_verified | approved | rejected
    patch_diff: str | None
    verify_output: str | None


class AgentState(TypedDict):
    run_id: str
    mode: Literal["blackbox", "whitebox"]
    target_url: str
    repo_path: str | None
    goal: str
    stop_on_first_bug: bool
    step_count: int
    max_steps: int
    total_input_tokens: int
    total_output_tokens: int
    total_cost_usd: float
    max_cost_usd: float
    visited_urls: list[str]
    action_history: list[ActionRecord]
    baseline_error_signatures: NotRequired[list[str]]
    suspected_bug: dict[str, Any] | None
    findings: list[Finding]
    active_finding_id: str | None
    repro_attempts: int
    repro_feedback: str | None
    patch_attempts: int
    patch_feedback: str | None
    worktree_path: str | None
    human_decision: Literal["approve", "reject"] | None
    error: str | None


def initial_agent_state(
    *,
    run_id: str,
    target_url: str,
    mode: Literal["blackbox", "whitebox"] = "blackbox",
    repo_path: str | None = None,
    goal: str = "",
    stop_on_first_bug: bool = False,
    max_steps: int = MAX_EXPLORE_STEPS,
    max_cost_usd: float = MAX_RUN_COST_USD,
) -> AgentState:
    return AgentState(
        run_id=run_id,
        mode=mode,
        target_url=target_url,
        repo_path=repo_path,
        goal=goal,
        stop_on_first_bug=stop_on_first_bug,
        step_count=0,
        max_steps=max_steps,
        total_input_tokens=0,
        total_output_tokens=0,
        total_cost_usd=0.0,
        max_cost_usd=max_cost_usd,
        visited_urls=[],
        action_history=[],
        baseline_error_signatures=[],
        suspected_bug=None,
        findings=[],
        active_finding_id=None,
        repro_attempts=0,
        repro_feedback=None,
        patch_attempts=0,
        patch_feedback=None,
        worktree_path=None,
        human_decision=None,
        error=None,
    )
