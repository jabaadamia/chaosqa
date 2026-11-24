from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from backend.app.agent.context import RunContext
from backend.app.agent.parsing import extract_json_object
from backend.app.agent.state import AgentState, Finding
from backend.app.agent.worktree import (
    apply_search_replace_edits,
    collect_relevant_files,
    create_worktree,
    list_repo_files,
    remove_worktree,
    reset_worktree,
)
from backend.app.llm import BudgetExceededError

logger = logging.getLogger("chaosqa.fixer")

FIXER_SYSTEM_PROMPT = """You are ChaosQA Fixer, a senior full-stack software engineer who writes minimal, surgical bug fixes.

Your job:
1. Diagnose the root cause of the verified bug using the failing Playwright reproduction test, console/HTTP error trace, and the target repository's source files.
2. Produce a MINIMAL, clean fix that makes the reproduction test PASS (GREEN) without breaking any existing happy-path functionality or tests.
3. Return ONLY a valid JSON object matching this exact schema (no prose outside JSON):
{
  "root_cause": "Brief 1-2 sentence explanation of the root cause.",
  "edits": [
    {
      "path": "relative/path/to/file.py",
      "search": "EXACT contiguous lines copied verbatim from the source file",
      "replace": "Minimal replacement lines fixing the bug"
    }
  ]
}

STRICT RULES:
- Every `search` block MUST match the source file verbatim (exact indentation, quotes, and newlines).
- The git worktree is reset to the clean original files before every retry attempt — ALWAYS copy `search` blocks verbatim from `Relevant Source Files` below, NEVER from `Previous Patch Diff`.
- Inspect the full relevant file before editing; modify existing handlers, listeners, or routes in place rather than adding duplicate ones.
- Fix the root cause on the authoritative layer (e.g., server-side validation or concurrency guards alongside client guards when appropriate) while keeping edits as small and targeted as possible. Do not rewrite entire files or reformat unrelated code.
- Check what the failing Playwright repro test actually asserts: if the backend rejects an invalid input with HTTP 4xx, check whether the frontend error handler (`catch`) also needs to re-render or revert the stale invalid input/UI state so both the server state and browser DOM stay consistent.
- If previous verification failed, read both the previous diff and failure feedback carefully and fix the root issue."""


def _find_active_finding(state: AgentState) -> Finding | None:
    active_id = state.get("active_finding_id")
    findings = state.get("findings") or []
    if active_id:
        for f in findings:
            if f["id"] == active_id:
                return f
    for f in reversed(findings):
        if f["status"] in ("repro_verified", "patching"):
            return f
    return None


def _upsert_finding(findings: list[Finding], updated: Finding) -> list[Finding]:
    return [updated if f["id"] == updated["id"] else f for f in findings]


def _build_fixer_prompt(
    *,
    finding: Finding,
    repo_files: list[str],
    relevant_files: dict[str, str],
    patch_feedback: str | None,
) -> str:
    sections = [
        f"Verified Bug Finding:\n{json.dumps({'title': finding['title'], 'category': finding['category'], 'severity': finding['severity'], 'summary': finding['summary'], 'evidence': finding['evidence']}, indent=2)}",
        f"Failing Playwright Repro Script:\n```python\n{finding.get('repro_script') or ''}\n```",
        f"Repro Failure Output (RED):\n```\n{(finding.get('repro_output') or '')[:2000]}\n```",
        f"Repository Source Files:\n{json.dumps(repo_files, indent=2)}",
    ]
    if patch_feedback:
        sections.append(
            f"Previous Patch Attempt Failed — Fix This Feedback:\n```\n{patch_feedback[-3500:]}\n```"
        )
    file_blocks: list[str] = []
    for rel_path, content in relevant_files.items():
        file_blocks.append(f"### FILE: {rel_path}\n```\n{content}\n```")
    sections.append("Relevant Source Files:\n" + "\n\n".join(file_blocks))
    sections.append("Return the JSON object with `root_cause` and `edits` now.")
    return "\n\n".join(sections)


def make_fixer_node(ctx: RunContext):
    async def fixer_node(state: AgentState) -> dict[str, Any]:
        if ctx.cancel_event.is_set():
            return {"error": "Run cancelled by user"}

        assert ctx.llm is not None, "LLM client is required for fixer node"

        finding = _find_active_finding(state)
        if finding is None:
            return {"error": "Fixer invoked without an active verified finding"}

        if state["total_cost_usd"] >= state["max_cost_usd"]:
            return {
                "error": (
                    f"Run LLM budget exceeded: ${state['total_cost_usd']:.4f} "
                    f">= cap ${state['max_cost_usd']:.2f}"
                )
            }

        repo_path_str = state.get("repo_path") or ctx.settings.demo_target_repo_path
        repo_path = Path(repo_path_str)
        if not (repo_path / ".git").exists():
            return {"error": f"Target git repo not initialized at {repo_path}"}

        attempt = state.get("patch_attempts", 0) + 1
        worktree_str = state.get("worktree_path")
        worktree_path = Path(worktree_str) if worktree_str else Path(f"/tmp/chaosqa_wt_{ctx.run_id}")

        try:
            if worktree_str and worktree_path.exists():
                reset_worktree(worktree_path)
            else:
                create_worktree(repo_path, worktree_path)
        except Exception as exc:
            logger.exception("Failed to prepare git worktree for %s", ctx.run_id)
            return {"error": f"Failed to create git worktree: {exc}"}

        # Mark finding as patching
        patching_finding = Finding(**{**finding, "status": "patching"})
        findings = _upsert_finding(state["findings"], patching_finding)
        if ctx.db is not None:
            await ctx.db.upsert_finding(ctx.run_id, dict(patching_finding))
        await ctx.events.emit(ctx.run_id, "finding", dict(patching_finding))
        await ctx.events.emit(
            ctx.run_id,
            "step",
            {
                "node": "fixer",
                "step": state["step_count"],
                "max_steps": state["max_steps"],
                "thought": f"Diagnosing root cause and generating minimal patch (attempt {attempt}/{ctx.settings.max_patch_attempts}).",
                "action": "generate_patch",
                "target": finding["title"],
                "cost_usd": state["total_cost_usd"],
            },
        )

        hint_text = " ".join(
            [
                finding["title"],
                finding["summary"],
                finding["category"],
                json.dumps(finding.get("evidence") or {}),
                finding.get("repro_output") or "",
            ]
        )
        repo_files = list_repo_files(worktree_path)
        relevant_files = collect_relevant_files(worktree_path, hint_text=hint_text)
        prompt = _build_fixer_prompt(
            finding=finding,
            repo_files=repo_files,
            relevant_files=relevant_files,
            patch_feedback=state.get("patch_feedback"),
        )

        try:
            llm_resp = await ctx.llm.chat_completion(
                messages=[
                    {"role": "system", "content": FIXER_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.0,
                max_tokens=8192,
                response_format={"type": "json_object"},
            )
        except BudgetExceededError as exc:
            remove_worktree(repo_path, worktree_path)
            await ctx.events.emit(ctx.run_id, "error", {"message": str(exc)})
            return {
                "worktree_path": None,
                "total_input_tokens": ctx.llm.tracker.total_input_tokens,
                "total_output_tokens": ctx.llm.tracker.total_output_tokens,
                "total_cost_usd": ctx.llm.tracker.total_cost_usd,
                "error": str(exc),
            }

        totals = {
            "total_input_tokens": ctx.llm.tracker.total_input_tokens,
            "total_output_tokens": ctx.llm.tracker.total_output_tokens,
            "total_cost_usd": ctx.llm.tracker.total_cost_usd,
        }

        try:
            parsed = extract_json_object(llm_resp.content)
            edits = parsed.get("edits")
            if not isinstance(edits, list):
                raise ValueError("LLM response missing 'edits' list")
            patch_diff = apply_search_replace_edits(worktree_path, edits)
            root_cause = str(parsed.get("root_cause") or "").strip()
        except Exception as exc:
            feedback = f"Patch application failed on attempt {attempt}: {exc}"
            logger.warning("%s", feedback)
            if attempt < ctx.settings.max_patch_attempts:
                if ctx.db is not None:
                    await ctx.db.update_run(ctx.run_id, **totals)
                return {
                    "findings": findings,
                    "repo_path": str(repo_path),
                    "worktree_path": str(worktree_path),
                    "patch_attempts": attempt,
                    "patch_feedback": feedback,
                    **totals,
                }
            # Exhausted patch attempts -> clean up worktree and revert to repro_verified
            remove_worktree(repo_path, worktree_path)
            reverted = Finding(**{**finding, "status": "repro_verified", "verify_output": feedback})
            findings = _upsert_finding(state["findings"], reverted)
            if ctx.db is not None:
                await ctx.db.upsert_finding(ctx.run_id, dict(reverted))
                await ctx.db.update_run(ctx.run_id, **totals)
            await ctx.events.emit(ctx.run_id, "finding", dict(reverted))
            return {
                "findings": findings,
                "repo_path": str(repo_path),
                "worktree_path": None,
                "patch_attempts": attempt,
                "patch_feedback": feedback,
                **totals,
            }

        updated_summary = (
            f"{finding['summary']}\n\nRoot Cause: {root_cause}"
            if root_cause and "Root Cause:" not in finding["summary"]
            else finding["summary"]
        )
        patched_finding = Finding(
            **{
                **finding,
                "summary": updated_summary,
                "patch_diff": patch_diff,
                "status": "patching",
            }
        )
        findings = _upsert_finding(state["findings"], patched_finding)
        if ctx.db is not None:
            await ctx.db.upsert_finding(ctx.run_id, dict(patched_finding))
            await ctx.db.update_run(ctx.run_id, **totals)
        await ctx.events.emit(ctx.run_id, "finding", dict(patched_finding))

        return {
            "findings": findings,
            "repo_path": str(repo_path),
            "worktree_path": str(worktree_path),
            "patch_attempts": attempt,
            "patch_feedback": None,
            **totals,
        }

    return fixer_node
