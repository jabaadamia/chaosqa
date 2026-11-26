from __future__ import annotations

import json
import re
import uuid
from typing import Any

from backend.app.agent.context import RunContext
from backend.app.agent.parsing import extract_python_code
from backend.app.agent.state import AgentState, Finding
from backend.app.browser.runner import is_managed_demo_target, run_repro_script
from backend.app.llm import BudgetExceededError

REPRODUCER_SYSTEM_PROMPT = """You are ChaosQA Reproducer, an expert QA automation engineer who converts bug traces into clean, deterministic, standalone Playwright pytest reproduction scripts.

STRICT REQUIREMENTS — FOLLOW EVERY RULE:
1. Output ONLY valid Python code (no prose outside the code).
2. Use `pytest` and `playwright.sync_api` (`from playwright.sync_api import sync_playwright`). Do NOT use `pytest-asyncio` or custom pytest fixtures.
3. Read the target URL from the environment:
   `BASE_URL = os.environ.get("TARGET_URL", "<default_target_url>")`
   Navigate to `BASE_URL` (never hardcode a different URL).
4. Write a single `def test_repro_bug():` function that launches headless Chromium (`p.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])`), opens a fresh `browser.new_context()` and `page`, calls `page.set_default_timeout(8000)`, and ALWAYS closes `browser.close()` in a `finally` block.
5. Attach listeners BEFORE navigating or interacting:
   - `page_errors = []`
   - `page.on("pageerror", lambda err: page_errors.append(f"{err.name}: {err.message}"))`
   - `server_errors = []`
   - `page.on("response", lambda res: server_errors.append((res.status, res.url)) if res.status >= 500 else None)`
6. Distill ONLY the minimal sequence of steps needed to reproduce the reported bug (omit unrelated earlier exploration steps and unrelated intermediate assertions) using resilient Playwright locators (`get_by_role`, `get_by_label`, `get_by_placeholder`) taken directly from the ARIA snapshot and action history.
   - CRITICAL Playwright Python API rules:
     * `name=` in `get_by_role()`, `get_by_label()`, or `get_by_placeholder()` accepts ONLY a plain `str` or `re.compile(...)` (never pass a `lambda` or Python function as `name=`).
     * For short or CSS-styled labels (such as `"GEO"`/`"ENG"` language toggles), prefer case-insensitive exact regex with `.first` — e.g. `page.get_by_role("link", name=re.compile(r"^geo$", re.I)).first` — to avoid strict-mode substring collisions or uppercase CSS mismatches.
     * `playwright.sync_api.Page` has NO `wait_for_response()` or `wait_for_request()` method — ALWAYS put the triggering `.click()`/`.fill()` INSIDE `with page.expect_response(...) as resp_info:` (NEVER put `pass` inside the `with` block!), OR simply call `page.wait_for_timeout(600)` after the action.
     * NEVER use ARIA role names (`term`, `definition`, `spinbutton`, `textbox`, `region`, `complementary`) as raw CSS or XPath tag names inside `page.locator(...)` / `locator("xpath=...")` — use `page.get_by_role(...)`, `page.get_by_label(...)`, or `page.get_by_text(...)` instead.
   - CRITICAL RED -> GREEN rule for INVALID / ADVERSARIAL inputs (negative/zero/out-of-stock quantities, invalid promo codes, empty/malformed forms):
     * A proper fix rejects invalid inputs with HTTP `400`/`422` OR prevents the request client-side!
     * Therefore, NEVER assert `resp.ok` or `resp.status == 200` on an invalid/adversarial input request, and NEVER require `with page.expect_response(...)` for the invalid input action itself. Perform the invalid action (e.g., `.fill("-1")` + `.blur()`, or `.click()`), wait `page.wait_for_timeout(600)`, and assert ONLY the healthy end-state invariant (e.g., `assert not server_errors`, valid input value, non-negative/bounded total).
   - Note: `<input type="number">` has ARIA role `"spinbutton"` (or locate via `get_by_label(...)`).
   - For **page-load / async hydration bugs** (HTTP 5xx or JS `pageerror` triggered on initial `navigate`), NEVER assert immediately after `page.goto(BASE_URL)` without waiting for background hydration/fetch calls: use `page.goto(BASE_URL, wait_until="domcontentloaded")` followed by `try: page.wait_for_load_state("networkidle", timeout=5000)` (catching `Exception`) AND `page.wait_for_timeout(1500)` (or wrap `goto` in `with page.expect_response(...)` matching the failing URL observed in the trace) BEFORE asserting `server_errors` / `page_errors`.
   - After triggering a normal setup UI action (like adding an item to cart), wait explicitly for the resulting update (e.g., `with page.expect_response(...)` wrapping the `.click()`, or `page.wait_for_timeout(500)`) before continuing. Do NOT hardcode `/api/` unless `/api/` actually appeared in the trace, and NEVER rely solely on `page.wait_for_load_state("networkidle")` after a click.
   - If you fill a number/text input whose update triggers on `change`, call `.blur()` after `.fill(...)` and wait for the async update.
   - For rapid double-submit / duplicate-submission race bugs, trigger two rapid submissions (e.g., `locator.dblclick()` or two rapid clicks), wait for responses to settle, and assert that only a single submission/record was created. Prefer counting successful `2xx` mutation responses via `page.on("response", ...)` for the submission endpoint/method observed in the trace (e.g., `assert len(successful_mutations) == 1`) rather than naive before/after `listitem.count()` deltas, because empty lists often render a placeholder `<li>` (making `2 - 1 == 1` falsely pass) and paginated lists cap visible items.
7. Assert the EXPECTED HEALTHY BEHAVIOR so that:
   - On the buggy app, the test FAILS with a clear `AssertionError` (RED).
   - Once the bug is fixed, the exact same test PASSES (GREEN).
   - Keep assertions **MINIMAL and direct** (1–2 assertions proving the core invariant; do NOT pile on redundant secondary assertions on unrelated UI elements that may fail on GREEN).
   - IMPORTANT DOM vs. ARIA rule: an ARIA accessible name shown in snapshots (e.g., `link "Shopping bag, 15 items"`) often comes from `aria-label`, NOT `.text_content()`! Never regex-match an ARIA name against `.text_content()` — read `.input_value()`, `.get_attribute("aria-label")`, or direct visible element text instead.
   Examples:
   - HTTP 5xx bug: `assert not server_errors, f"Unexpected HTTP 5xx server error: {server_errors}"`
   - Uncaught JS error: `assert not page_errors, f"Uncaught JS pageerror: {page_errors}"`
   - Broken navigation / malformed URL routing: parse `urllib.parse.urlparse(page.url)` and assert clean route invariants (e.g., `assert "//" not in parsed.path`, no conflicting/duplicated locale prefixes, or expected navigation status != 404).
   - Broken interaction / silent no-op / failed state toggle: capture the relevant UI state before the action, trigger the action, wait for settle, and assert that the expected state transition occurred.
   - Responsive / mobile layout overflow or overlap (`ui_crash`): set the target viewport (`page.set_viewport_size({"width": 390, "height": 844})`), navigate + settle, and assert deterministic DOM geometry — e.g. `overflow = page.evaluate("() => Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - window.innerWidth"); assert overflow <= 8, f"Horizontal overflow on mobile viewport: {overflow}px"`.
   - Business logic / invariant bug (e.g., invalid negative computed value, duplicate records, missing validation): extract the rendered value/count and assert the valid invariant (e.g., `assert total_val >= 0` or `assert len(matching_records) == 1`).
   - NOTE: For `logic_bug` / routing / state-transition bugs on pages that also have unrelated pre-existing console errors, assert ONLY the specific logic/routing/state invariant (do NOT add an unrelated `assert not page_errors` that masks the real bug).
8. Do NOT call hidden reset/admin endpoints inside the test script — assume a clean starting state."""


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


_ARIA_TAG_IN_LOCATOR_RE = re.compile(
    r"""(?:\.locator\(\s*["']\s*(?:xpath=[^\n"']*?(?:::|/))?(?:definition|term|spinbutton|textbox|searchbox|combobox|region|complementary|banner|navigation)\b)""",
    re.IGNORECASE,
)
_EMPTY_EXPECT_RESPONSE_RE = re.compile(
    r"with\s+[^\n]*expect_response\([^\n]*\)(?:\s+as\s+\w+)?\s*:\s*\n\s*(?:#[^\n]*\n\s*)*pass\b"
)


def _validate_repro_script(script_code: str) -> str | None:
    """Fast static pre-check catching broken Playwright patterns before executing pytest."""
    if "TARGET_URL" not in script_code:
        return (
            "Generated script did not read TARGET_URL from os.environ. "
            "Define BASE_URL = os.environ.get('TARGET_URL', ...) and navigate to BASE_URL."
        )
    if _ARIA_TAG_IN_LOCATOR_RE.search(script_code):
        return (
            "Generated script used an ARIA role name (such as 'definition', 'term', or 'spinbutton') "
            "inside `.locator(...)` as a raw CSS or XPath tag name. HTML uses real tags (dd/dt/input), "
            "not ARIA role names. Use page.get_by_role(...), page.get_by_label(...), or page.get_by_text(...) instead."
        )
    if _EMPTY_EXPECT_RESPONSE_RE.search(script_code):
        return (
            "Generated script placed `pass` inside `with page.expect_response(...)` instead of wrapping "
            "the triggering `.click()`/`.fill()`/`.blur()` call inside the `with` block. "
            "For invalid/adversarial inputs, omit `expect_response` entirely and call `page.wait_for_timeout(600)` "
            "after the action so client-side or HTTP 400/422 fixes pass cleanly."
        )
    return None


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
        aria_excerpt = await ctx.driver.get_aria_snapshot(max_chars=4000)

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
            "trigger": suspected_bug.get("trigger") or "interaction",
        }
        if suspected_bug.get("expected_outcome"):
            evidence["expected_outcome"] = suspected_bug["expected_outcome"]
        if suspected_bug.get("observed_diff"):
            evidence["observed_diff"] = suspected_bug["observed_diff"]

        # Static pre-check (TARGET_URL contract + common broken Playwright patterns)
        static_err = _validate_repro_script(script_code)
        if static_err is not None:
            feedback = (
                f"Previous Script (Attempt {attempt}):\n```python\n{script_code[:2500]}\n```\n\n"
                f"Static Validation Error:\n{static_err}"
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
                repro_output=static_err,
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
            timeout_seconds=45.0,
            reset_if_demo_target=True,
            demo_target_port=ctx.settings.demo_target_port,
        )
        was_demo_reset = is_managed_demo_target(
            state["target_url"],
            ctx.settings.demo_target_port,
        )

        async def _resync_browser_if_needed() -> None:
            if was_demo_reset and ctx.driver is not None:
                try:
                    await ctx.driver.goto(state["target_url"], include_screenshot=False)
                except Exception:
                    pass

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
            # If continuing exploration in Black-Box mode, resync browser DOM after /reset
            # and clear active_finding_id so subsequent findings never overwrite this verified row.
            continuing_blackbox = state["mode"] != "whitebox" and not state.get("stop_on_first_bug")
            if continuing_blackbox:
                await _resync_browser_if_needed()
            return {
                "findings": findings,
                "suspected_bug": None,
                "active_finding_id": None if continuing_blackbox else finding_id,
                "repro_attempts": 0,
                "repro_feedback": None,
                **totals,
            }

        if (
            outcome.classification in ("script_error", "timeout", "passed_no_bug")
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
            if outcome.classification == "passed_no_bug":
                retry_feedback = (
                    f"Previous Script (Attempt {attempt}) PASSED (GREEN) without reproducing the observed bug:\n"
                    f"```python\n{script_code[:2500]}\n```\n\n"
                    "Ensure you wait for async hydration / background network requests "
                    "(e.g., page.wait_for_load_state('networkidle', timeout=5000) + page.wait_for_timeout(1500) "
                    "or with page.expect_response(...)) and reproduce the exact failing step/assertion from the trace."
                )
            else:
                retry_feedback = (
                    f"Previous Script (Attempt {attempt}):\n```python\n{script_code[:2500]}\n```\n\n"
                    f"Execution Error:\n{outcome.combined_output[-1800:]}"
                )
            return {
                "findings": findings,
                "active_finding_id": finding_id,
                "repro_attempts": attempt,
                "repro_feedback": retry_feedback,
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
        await _resync_browser_if_needed()
        return {
            "findings": findings,
            "suspected_bug": None,
            "active_finding_id": None,
            "repro_attempts": 0,
            "repro_feedback": None,
            **totals,
        }

    return reproducer_node
