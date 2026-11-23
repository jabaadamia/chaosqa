from __future__ import annotations

import json
import uuid
from typing import Any

from backend.app.agent.context import RunContext
from backend.app.agent.parsing import extract_python_code
from backend.app.agent.state import AgentState, Finding
from backend.app.browser.runner import run_repro_script
from backend.app.llm import BudgetExceededError

REPRODUCER_SYSTEM_PROMPT = """You are ChaosQA Reproducer, an expert QA automation engineer who converts bug traces into clean, deterministic, standalone Playwright pytest reproduction scripts.

STRICT REQUIREMENTS — FOLLOW EVERY RULE:
1. Output ONLY valid Python code (no prose outside the code).
2. Use `pytest` and `playwright.sync_api` (`from playwright.sync_api import sync_playwright`). Do NOT use `pytest-asyncio` or custom pytest fixtures.
3. Read the target URL from the environment:
   `BASE_URL = os.environ.get("TARGET_URL", "<default_target_url>")`
   Navigate to `BASE_URL` (never hardcode a different URL).
4. Write a single `def test_repro_bug():` function that launches headless Chromium (`p.chromium.launch(headless=True)`), opens a fresh `browser.new_context()` and `page`, and ALWAYS closes `browser.close()` in a `finally` block.
5. Attach listeners BEFORE interacting:
   - `page_errors = []`
   - `page.on("pageerror", lambda err: page_errors.append(f"{err.name}: {err.message}"))`
   - `server_errors = []`
   - `page.on("response", lambda res: server_errors.append((res.status, res.url)) if res.status >= 500 else None)`
6. Reproduce the exact bug using resilient Playwright locators (`get_by_role`, `get_by_label`, `get_by_placeholder`).
   - CRITICAL Playwright API rule: `name=` in `get_by_role()`, `get_by_label()`, or `get_by_placeholder()` accepts ONLY a plain `str` or `re.compile(...)` (never pass a `lambda` or Python function as `name=`).
   - Note: `<input type="number">` has ARIA role `"spinbutton"` (or locate via `get_by_label(...)`).
   - After triggering an async UI action (click/submit/change), ALWAYS wait explicitly for the async response (`with page.expect_response(lambda r: "/api/" in r.url): ...` or `page.wait_for_timeout(500)` after the action) before asserting. NEVER rely solely on `page.wait_for_load_state("networkidle")` after a click — in SPAs it can return immediately before `fetch()` completes!
   - If you fill a number/text input whose update triggers on `change`, call `.blur()` after `.fill(...)` and wait for the async response/networkidle.
   - For rapid double-submit / duplicate-order race bugs, trigger two rapid submissions (e.g., `locator.dblclick()` or two rapid clicks via `page.evaluate`) and wait for responses before asserting order count or remaining stock consistency.
7. Assert the EXPECTED HEALTHY BEHAVIOR so that:
   - On the buggy app, the test FAILS with a clear `AssertionError` (RED).
   - Once the bug is fixed, the exact same test PASSES (GREEN).
   Examples:
   - HTTP 500 bug: `assert not server_errors, f"Unexpected HTTP 5xx server error: {server_errors}"`
   - Uncaught JS error: `assert not page_errors, f"Uncaught JS pageerror: {page_errors}"`
   - Negative cart total / invalid quantity bug: parse the rendered total number and assert `total >= 0` (e.g., `assert not total_text.strip().startswith("-"), ...` AND parse numeric float `assert total_val >= 0`).
8. Do NOT call `/reset` inside the test script — the test runner handles clean server state automatically."""


def _build_reproducer_prompt(
    *,
    state: AgentState,
    suspected_bug: dict[str, Any],
    aria_excerpt: str,
) -> str:
    sections = [
        f"Target URL: {state['target_url']}",
        f"Suspected Bug:\n{json.dumps(suspected_bug, indent=2)}",
        f"Action History Leading To Bug:\n{json.dumps(state['action_history'], indent=2)}",
        f"Current Page ARIA Snapshot Excerpt:\n```yaml\n{aria_excerpt}\n```",
    ]
    if state.get("repro_feedback"):
        sections.append(
            "Previous Repro Script Failed With a Script/Locator Error — Fix It:\n"
            f"```\n{state['repro_feedback']}\n```"
        )
    sections.append("Write the standalone pytest + playwright.sync_api reproduction script now.")
    return "\n\n".join(sections)


def _upsert_state_finding(findings: list[Finding], updated: Finding) -> list[Finding]:
    result = [f for f in findings if f["id"] != updated["id"]]
    result.append(updated)
    return result


def make_reproducer_node(ctx: RunContext):
    async def reproducer_node(state: AgentState) -> dict[str, Any]:
        if ctx.cancel_event.is_set():
            return {"error": "Run cancelled by user"}

        suspected_bug = state.get("suspected_bug")
        if not suspected_bug:
            return {"repro_attempts": 0, "repro_feedback": None}

        if state["total_cost_usd"] >= state["max_cost_usd"]:
            return {
                "error": (
                    f"Run LLM budget exceeded: ${state['total_cost_usd']:.4f} "
                    f">= cap ${state['max_cost_usd']:.2f}"
                )
            }

        finding_id = state.get("active_finding_id") or f"f_{uuid.uuid4().hex[:8]}"
        attempt = state.get("repro_attempts", 0) + 1
        aria_excerpt = await ctx.driver.get_aria_snapshot(max_chars=2500)

        prompt = _build_reproducer_prompt(
            state=state,
            suspected_bug=suspected_bug,
            aria_excerpt=aria_excerpt,
        )

        try:
            llm_resp = await ctx.llm.chat_completion(
                messages=[
                    {"role": "system", "content": REPRODUCER_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.0,
                max_tokens=8192,
            )
        except BudgetExceededError as exc:
            await ctx.events.emit(ctx.run_id, "error", {"message": str(exc)})
            return {
                "total_input_tokens": ctx.llm.tracker.total_input_tokens,
                "total_output_tokens": ctx.llm.tracker.total_output_tokens,
                "total_cost_usd": ctx.llm.tracker.total_cost_usd,
                "error": str(exc),
            }

        script_code = extract_python_code(llm_resp.content)
        totals = {
            "total_input_tokens": ctx.llm.tracker.total_input_tokens,
            "total_output_tokens": ctx.llm.tracker.total_output_tokens,
            "total_cost_usd": ctx.llm.tracker.total_cost_usd,
        }

        evidence: dict[str, Any] = {
            "console_errors": list(suspected_bug.get("console_errors") or []),
            "http_errors": list(suspected_bug.get("http_errors") or []),
            "screenshot_path": suspected_bug.get("screenshot_path"),
            "signature": suspected_bug.get("signature"),
        }

        # Enforce TARGET_URL contract so Milestone 3 Verifier can re-run the exact same script
        if "TARGET_URL" not in script_code:
            feedback = (
                "Generated script did not read TARGET_URL from os.environ. "
                "Define BASE_URL = os.environ.get('TARGET_URL', ...) and navigate to BASE_URL."
            )
            if attempt < ctx.settings.max_repro_attempts:
                return {
                    "active_finding_id": finding_id,
                    "repro_attempts": attempt,
                    "repro_feedback": feedback,
                    **totals,
                }
            discarded = Finding(
                id=finding_id,
                title=str(suspected_bug.get("title", "Suspected bug")),
                severity=str(suspected_bug.get("severity", "medium")),
                category=str(suspected_bug.get("category", "logic_bug")),
                summary=str(suspected_bug.get("summary", "")),
                evidence=evidence,
                repro_script=script_code,
                repro_output=feedback,
                status="discarded",
                patch_diff=None,
                verify_output=None,
            )
            findings = _upsert_state_finding(state["findings"], discarded)
            if ctx.db is not None:
                await ctx.db.upsert_finding(ctx.run_id, dict(discarded))
                await ctx.db.update_run(ctx.run_id, **totals)
            await ctx.events.emit(ctx.run_id, "finding", dict(discarded))
            return {
                "findings": findings,
                "suspected_bug": None,
                "active_finding_id": None,
                "repro_attempts": 0,
                "repro_feedback": None,
                **totals,
            }

        await ctx.events.emit(
            ctx.run_id,
            "step",
            {
                "node": "reproducer",
                "step": state["step_count"],
                "max_steps": state["max_steps"],
                "thought": f"Running generated Playwright repro script (attempt {attempt}/{ctx.settings.max_repro_attempts}).",
                "action": "run_repro",
                "target": str(suspected_bug.get("title", "")),
                "cost_usd": totals["total_cost_usd"],
            },
        )

        outcome = await run_repro_script(
            script_code,
            state["target_url"],
            timeout_seconds=30.0,
            reset_if_demo_target=True,
            demo_target_port=ctx.settings.demo_target_port,
        )

        if outcome.classification == "repro_verified":
            finding = Finding(
                id=finding_id,
                title=str(suspected_bug.get("title", "Verified bug")),
                severity=str(suspected_bug.get("severity", "high")),
                category=str(suspected_bug.get("category", "logic_bug")),
                summary=str(suspected_bug.get("summary", "")),
                evidence=evidence,
                repro_script=script_code,
                repro_output=outcome.combined_output[:4000],
                status="repro_verified",
                patch_diff=None,
                verify_output=None,
            )
            findings = _upsert_state_finding(state["findings"], finding)
            if ctx.db is not None:
                await ctx.db.upsert_finding(ctx.run_id, dict(finding))
                await ctx.db.update_run(ctx.run_id, **totals)
            await ctx.events.emit(ctx.run_id, "finding", dict(finding))
            return {
                "findings": findings,
                "suspected_bug": None,
                "active_finding_id": finding_id,
                "repro_attempts": 0,
                "repro_feedback": None,
                **totals,
            }

        if (
            outcome.classification in ("script_error", "timeout")
            and attempt < ctx.settings.max_repro_attempts
        ):
            investigating = Finding(
                id=finding_id,
                title=str(suspected_bug.get("title", "Suspected bug")),
                severity=str(suspected_bug.get("severity", "medium")),
                category=str(suspected_bug.get("category", "logic_bug")),
                summary=str(suspected_bug.get("summary", "")),
                evidence=evidence,
                repro_script=script_code,
                repro_output=outcome.combined_output[:4000],
                status="investigating",
                patch_diff=None,
                verify_output=None,
            )
            findings = _upsert_state_finding(state["findings"], investigating)
            if ctx.db is not None:
                await ctx.db.upsert_finding(ctx.run_id, dict(investigating))
                await ctx.db.update_run(ctx.run_id, **totals)
            await ctx.events.emit(ctx.run_id, "finding", dict(investigating))
            return {
                "findings": findings,
                "active_finding_id": finding_id,
                "repro_attempts": attempt,
                "repro_feedback": outcome.combined_output[-2000:],
                **totals,
            }

        # Either script passed (no bug reproduced) or max retries exhausted -> DISCARDED
        discarded = Finding(
            id=finding_id,
            title=str(suspected_bug.get("title", "Suspected bug")),
            severity=str(suspected_bug.get("severity", "medium")),
            category=str(suspected_bug.get("category", "logic_bug")),
            summary=str(suspected_bug.get("summary", "")),
            evidence=evidence,
            repro_script=script_code,
            repro_output=outcome.combined_output[:4000],
            status="discarded",
            patch_diff=None,
            verify_output=None,
        )
        findings = _upsert_state_finding(state["findings"], discarded)
        if ctx.db is not None:
            await ctx.db.upsert_finding(ctx.run_id, dict(discarded))
            await ctx.db.update_run(ctx.run_id, **totals)
        await ctx.events.emit(ctx.run_id, "finding", dict(discarded))
        return {
            "findings": findings,
            "suspected_bug": None,
            "active_finding_id": None,
            "repro_attempts": 0,
            "repro_feedback": None,
            **totals,
        }

    return reproducer_node
