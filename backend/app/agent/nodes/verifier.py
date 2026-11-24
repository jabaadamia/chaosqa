from __future__ import annotations

from pathlib import Path
from typing import Any

from backend.app.agent.context import RunContext
from backend.app.agent.state import AgentState, Finding
from backend.app.agent.worktree import (
    cleanup_sqlite_files,
    find_free_port,
    remove_worktree,
    run_repo_pytest,
    start_worktree_server,
    stop_server_process,
    wait_for_server_health,
)
from backend.app.browser.runner import run_repro_script


def _find_active_finding(state: AgentState) -> Finding | None:
    active_id = state.get("active_finding_id")
    findings = state.get("findings") or []
    if active_id:
        for f in findings:
            if f["id"] == active_id:
                return f
    for f in reversed(findings):
        if f["status"] == "patching":
            return f
    return None


def _upsert_finding(findings: list[Finding], updated: Finding) -> list[Finding]:
    return [updated if f["id"] == updated["id"] else f for f in findings]


def make_verifier_node(ctx: RunContext):
    async def verifier_node(state: AgentState) -> dict[str, Any]:
        if ctx.cancel_event.is_set():
            return {"error": "Run cancelled by user"}

        finding = _find_active_finding(state)
        worktree_str = state.get("worktree_path")
        repo_path_str = state.get("repo_path") or ctx.settings.demo_target_repo_path
        repo_path = Path(repo_path_str)

        if finding is None or not worktree_str:
            return {"error": "Verifier invoked without active finding or worktree"}

        worktree_path = Path(worktree_str)
        repro_script = finding.get("repro_script") or ""
        if not repro_script:
            return {"error": "Verifier invoked without a repro script"}

        port = find_free_port()
        db_path = Path(f"/tmp/chaosqa_wt_{ctx.run_id}.db")
        cleanup_sqlite_files(db_path)

        await ctx.events.emit(
            ctx.run_id,
            "step",
            {
                "node": "verifier",
                "step": state["step_count"],
                "max_steps": state["max_steps"],
                "thought": f"Booting patched worktree on ephemeral port {port} and verifying RED -> GREEN + existing pytest suite.",
                "action": "verify_patch",
                "target": f"http://127.0.0.1:{port}",
                "cost_usd": state["total_cost_usd"],
            },
        )

        proc = None
        repro_green = False
        pytest_green = False
        log_parts: list[str] = []

        try:
            proc = start_worktree_server(worktree_path, port, db_path)
            healthy, health_msg = await wait_for_server_health(
                port,
                proc=proc,
                timeout_seconds=10.0,
            )
            if not healthy:
                log_parts.append(f"[SERVER BOOT FAILED]\n{health_msg}")
            else:
                target_url = f"http://127.0.0.1:{port}"
                repro_outcome = await run_repro_script(
                    repro_script,
                    target_url,
                    timeout_seconds=45.0,
                    reset_if_demo_target=False,
                )
                repro_green = repro_outcome.classification == "passed_no_bug"
                log_parts.append(
                    f"[REPRO TEST: {'GREEN' if repro_green else 'RED/ERROR'} ({repro_outcome.classification})]\n"
                    f"{repro_outcome.combined_output[:2000]}"
                )

                if repro_green:
                    pytest_green, pytest_output = await run_repo_pytest(
                        worktree_path,
                        timeout_seconds=30.0,
                    )
                    log_parts.append(
                        f"[EXISTING PYTEST SUITE: {'GREEN' if pytest_green else 'FAILED'}]\n"
                        f"{pytest_output[:2000]}"
                    )
        finally:
            stop_server_process(proc)
            cleanup_sqlite_files(db_path)

        verify_output = "\n\n".join(log_parts)[:4000]

        if repro_green and pytest_green:
            verified_finding = Finding(
                **{
                    **finding,
                    "status": "fix_verified",
                    "verify_output": verify_output,
                }
            )
            findings = _upsert_finding(state["findings"], verified_finding)
            if ctx.db is not None:
                await ctx.db.upsert_finding(ctx.run_id, dict(verified_finding))
            await ctx.events.emit(ctx.run_id, "finding", dict(verified_finding))
            await ctx.events.emit(
                ctx.run_id,
                "step",
                {
                    "node": "verifier",
                    "step": state["step_count"],
                    "max_steps": state["max_steps"],
                    "thought": "Patch verified GREEN: reproduction test and existing pytest suite both pass.",
                    "action": "verify_passed",
                    "target": finding["title"],
                    "cost_usd": state["total_cost_usd"],
                },
            )
            return {
                "findings": findings,
                "patch_feedback": None,
            }

        # Verification failed -> retry fixer if attempts remain, else clean up worktree
        if state.get("patch_attempts", 0) < ctx.settings.max_patch_attempts:
            await ctx.events.emit(
                ctx.run_id,
                "step",
                {
                    "node": "verifier",
                    "step": state["step_count"],
                    "max_steps": state["max_steps"],
                    "thought": "Verification failed; sending previous diff and failure output back to Fixer for another attempt.",
                    "action": "verify_failed_retry",
                    "target": finding["title"],
                    "cost_usd": state["total_cost_usd"],
                },
            )
            prev_diff = (finding.get("patch_diff") or "")[:1500]
            retry_feedback = (
                f"Previous Patch Diff (Failed Verification):\n{prev_diff}\n\n{verify_output}"
                if prev_diff
                else verify_output
            )
            return {
                "patch_feedback": retry_feedback,
            }

        remove_worktree(repo_path, worktree_path)
        reverted = Finding(
            **{
                **finding,
                "status": "repro_verified",
                "patch_diff": None,
                "verify_output": verify_output,
            }
        )
        findings = _upsert_finding(state["findings"], reverted)
        if ctx.db is not None:
            await ctx.db.upsert_finding(ctx.run_id, dict(reverted))
        await ctx.events.emit(ctx.run_id, "finding", dict(reverted))
        return {
            "findings": findings,
            "worktree_path": None,
            "patch_feedback": verify_output,
        }

    return verifier_node
