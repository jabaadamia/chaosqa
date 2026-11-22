from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from langgraph.types import interrupt

from backend.app.agent.context import RunContext
from backend.app.agent.state import AgentState, Finding
from backend.app.agent.worktree import remove_worktree


def _find_active_finding(state: AgentState) -> Finding | None:
    active_id = state.get("active_finding_id")
    findings = state.get("findings") or []
    if active_id:
        for f in findings:
            if f["id"] == active_id:
                return f
    for f in reversed(findings):
        if f["status"] == "fix_verified":
            return f
    return None


def _upsert_finding(findings: list[Finding], updated: Finding) -> list[Finding]:
    return [updated if f["id"] == updated["id"] else f for f in findings]


def make_human_gate_node(ctx: RunContext):
    async def human_gate_node(state: AgentState) -> dict[str, Any]:
        finding = _find_active_finding(state)
        if finding is None:
            return {"error": "Human gate invoked without a fix_verified finding"}

        # Suspend graph cleanly via LangGraph interrupt() — resumes with "approve" or "reject"
        raw_decision = interrupt(
            {
                "run_id": state["run_id"],
                "finding_id": finding["id"],
                "title": finding["title"],
                "summary": finding["summary"],
                "patch_diff": finding.get("patch_diff"),
                "verify_output": finding.get("verify_output"),
            }
        )

        decision_str = str(raw_decision).strip().lower()
        decision: Literal["approve", "reject"] = "approve" if decision_str == "approve" else "reject"
        new_status = "approved" if decision == "approve" else "rejected"

        repo_path_str = state.get("repo_path") or ctx.settings.demo_target_repo_path
        worktree_str = state.get("worktree_path")
        if worktree_str:
            remove_worktree(Path(repo_path_str), Path(worktree_str))

        updated_finding = Finding(**{**finding, "status": new_status})
        findings = _upsert_finding(state["findings"], updated_finding)

        if ctx.db is not None:
            await ctx.db.upsert_finding(ctx.run_id, dict(updated_finding))

        await ctx.events.emit(ctx.run_id, "finding", dict(updated_finding))
        await ctx.events.emit(
            ctx.run_id,
            "step",
            {
                "node": "human_gate",
                "step": state["step_count"],
                "max_steps": state["max_steps"],
                "thought": f"Human reviewer chose '{decision}'. Patch marked {new_status.upper()} and worktree cleaned up.",
                "action": f"human_{decision}",
                "target": finding["title"],
                "cost_usd": state["total_cost_usd"],
            },
        )

        return {
            "findings": findings,
            "human_decision": decision,
            "worktree_path": None,
        }

    return human_gate_node
