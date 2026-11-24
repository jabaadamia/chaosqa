from __future__ import annotations

import json
import logging
from typing import Any

from backend.app.agent.context import RunContext
from backend.app.agent.parsing import extract_json_object
from backend.app.agent.state import ActionRecord, AgentState, Finding
from backend.app.browser.driver import (
    detect_bot_challenge,
    extract_source_url_from_error,
    format_navigation_error,
    is_same_site_url,
)
from backend.app.llm import BudgetExceededError

logger = logging.getLogger("chaosqa.explorer")

EXPLORER_SYSTEM_PROMPT = """You are ChaosQA Explorer, an autonomous adversarial QA engineer testing a live web application via its Playwright accessibility tree (aria_snapshot).

Your job:
1. Explore the page thoughtfully and test edge cases aligned with the user's goal (or general flows if no goal is given): invalid or empty form inputs, boundary/negative/zero numeric values, empty-state actions, unexpected click sequences, rapid duplicate submissions, and inconsistent UI or calculation state.
2. Observe the ARIA snapshot, recent actions, and console/HTTP errors carefully.
3. Flag `suspect_bug` ONLY when you observe concrete, undeniable evidence of a real first-party bug:
   - Unhandled first-party HTTP 5xx server error
   - Uncaught first-party JavaScript runtime error (TypeError, ReferenceError, etc.)
   - Broken business logic or UI corruption (e.g., invalid/negative computed totals or counts, duplicate records created from a single action, NaN/undefined rendered in UI, broken form validation, malformed navigation routes/404s, or crashed layout)
   Do NOT invent or speculate about bugs on healthy applications, and ignore third-party tracker/analytics noise.
4. NEVER re-report a bug that is already listed in "Already Verified Findings".
5. Return `"action": "done"` ONLY when all testable parts of the user's goal have been covered (or after verifying the goal's bug) or when you have thoroughly tested the page and found no further bugs. If one sub-flow in a multi-part goal is unavailable or blocked, pivot to test the remaining parts of the goal before returning `"done"`.

Respond with a single JSON object (no prose outside JSON) matching this schema:
{
  "thought": "Brief 1-2 sentence reasoning about what you observe and your next test step.",
  "action": "click" | "dblclick" | "fill" | "press" | "select" | "scroll" | "navigate" | "done",
  "role": "ARIA role from the snapshot (e.g. button, textbox, spinbutton, link, combobox) or null",
  "name": "Exact accessible name/label from the snapshot, or null",
  "value": "String value for fill/select/press/navigate, or 'down'|'up'|'top'|'bottom' for scroll, or null",
  "suspect_bug": null OR {
    "title": "Short bug title",
    "severity": "high" | "medium" | "low",
    "category": "http_500" | "console_error" | "logic_bug" | "ui_crash",
    "summary": "Clear description of the observed bug and exact evidence"
  }
}

Important tips:
- Use exact `role` and `name` strings as shown in the ARIA snapshot or Viewport Interactive Elements (e.g. `<input type="number">` has role `"spinbutton"`). NEVER guess or invent element names that do not appear in the current snapshot.
- If the ARIA snapshot is truncated or target controls (products, forms, footers) are below the fold, use `"action": "scroll"` with `"value": "down"` to reveal them instead of guessing hidden locators.
- Note ARIA snapshot syntax: `- textbox "Search"` has accessible name `"Search"`, whereas `- textbox: "abc"` is an **unlabeled** textbox whose current *value* is `"abc"` — target unlabeled inputs with `"name": null`, NOT `"name": "abc"`.
- After filling a search or form input, remember to submit it (via `"action": "press"` with `"value": "Enter"` or clicking the submit button) before evaluating results.
- If you already see concrete bug evidence in the current snapshot or errors (such as an impossible negative total, duplicate submission, HTTP 5xx, or uncaught JS exception), set `suspect_bug` immediately and set `action` to `"done"` (or no-op) so the Reproducer verifies it right away.
- Use `"dblclick"` when testing rapid double-click / duplicate-submission behavior on a submit button.
- NEVER repeat an identical action that just failed in `Recent Action History`. Read its `error` field carefully: if an overlay/banner/modal intercepts clicks, dismiss that overlay first; if a locator was not found, pick a different visible element from the snapshot or `"scroll"`."""


def _is_uncaught_js_error(msg: str) -> bool:
    if not msg:
        return False
    if not msg.startswith("console.error:"):
        return True
    lower = msg.lower()
    return any(
        token in lower
        for token in ("typeerror", "referenceerror", "syntaxerror", "rangeerror", "uncaught")
    )


def _finding_signatures(findings: list[Finding]) -> set[str]:
    sigs: set[str] = set()
    discarded_counts: dict[str, int] = {}
    for f in findings:
        keys = {f"{f['category']}:{f['title'].strip().lower()}"}
        sig = (f.get("evidence") or {}).get("signature")
        if sig:
            keys.add(str(sig))

        if f["status"] in ("repro_verified", "patching", "fix_verified", "approved", "rejected"):
            sigs.update(keys)
        elif f["status"] == "discarded":
            for k in keys:
                discarded_counts[k] = discarded_counts.get(k, 0) + 1
                # Suppress signatures that failed reproduction twice so Explorer moves on
                if discarded_counts[k] >= 2:
                    sigs.add(k)
    return sigs


def _is_first_party_console_error(msg: str, target_url: str) -> bool:
    if not target_url:
        return True
    src_url = extract_source_url_from_error(msg)
    if not src_url:
        return True
    return is_same_site_url(src_url, target_url)


def _filter_first_party_errors(
    console_errors: list[str],
    http_errors: list[dict[str, Any]],
    target_url: str,
) -> tuple[list[str], list[dict[str, Any]]]:
    if not target_url:
        return list(console_errors), list(http_errors)
    fp_console = [err for err in console_errors if _is_first_party_console_error(err, target_url)]
    fp_http = [
        err
        for err in http_errors
        if is_same_site_url(str(err.get("url") or ""), target_url)
    ]
    return fp_console, fp_http


def _normalize_console_error_for_signature(err: str) -> str:
    # Strip appended source URL suffix ` (https://...)` so identical errors across pages share one signature
    base = err.split(" (http", 1)[0].strip()
    return base[:80].lower()


def _should_auto_flag_load_bug(state: AgentState) -> bool:
    # In White-Box mode with a specific functional goal, let Explorer decide whether a load error
    # is relevant instead of hijacking the single-bug patch flow before Step 1.
    if state["mode"] == "whitebox" and state.get("goal", "").strip():
        goal_lower = state["goal"].lower()
        return any(
            token in goal_lower
            for token in ("load", "console", "500", "crash", "general", "audit", "error")
        )
    return True


def _detect_severe_post_action_bug(
    *,
    action_desc: str,
    console_errors: list[str],
    http_errors: list[dict[str, Any]],
    existing_signatures: set[str],
    target_url: str = "",
) -> dict[str, Any] | None:
    fp_console, fp_http = _filter_first_party_errors(console_errors, http_errors, target_url)

    server_5xx = [err for err in fp_http if int(err.get("status", 0)) >= 500]
    if server_5xx:
        first = server_5xx[0]
        url = str(first.get("url", ""))
        sig = f"http_500:{url}"
        if sig not in existing_signatures:
            return {
                "title": f"HTTP {first.get('status')} server error on {first.get('method', 'REQUEST')} {url}",
                "severity": "high",
                "category": "http_500",
                "summary": (
                    f"Action '{action_desc}' triggered HTTP {first.get('status')} from {url}. "
                    f"Body snippet: {first.get('body_snippet', '')[:200]}"
                ),
                "signature": sig,
                "console_errors": fp_console,
                "http_errors": fp_http,
            }

    uncaught = [err for err in fp_console if _is_uncaught_js_error(err)]
    if uncaught:
        first_err = uncaught[0]
        sig = f"console_error:{_normalize_console_error_for_signature(first_err)}"
        if sig not in existing_signatures:
            return {
                "title": f"Uncaught JS error: {first_err.split(' (http', 1)[0][:80]}",
                "severity": "high",
                "category": "console_error",
                "summary": f"Action '{action_desc}' triggered uncaught browser error: {first_err}",
                "signature": sig,
                "console_errors": fp_console,
                "http_errors": fp_http,
            }

    return None


def _build_explorer_user_prompt(
    *,
    state: AgentState,
    current_url: str,
    page_title: str,
    aria_snapshot: str,
    pending_console_errors: list[str],
    pending_http_errors: list[dict[str, Any]],
) -> str:
    verified = [
        {"title": f["title"], "category": f["category"], "summary": f["summary"]}
        for f in state["findings"]
        if f["status"] == "repro_verified"
    ]
    discarded = [
        {"title": f["title"], "summary": f["summary"]}
        for f in state["findings"]
        if f["status"] == "discarded"
    ]
    recent_actions = state["action_history"][-8:]

    sections = [
        f"Target URL: {state['target_url']}",
        f"Current URL: {current_url}",
        f"Page Title: {page_title}",
        f"Goal: {state['goal'] or 'General QA audit — explore interactive flows and boundary inputs for real bugs.'}",
        f"Step: {state['step_count'] + 1} / {state['max_steps']}",
    ]
    if verified:
        sections.append(f"Already Verified Findings (DO NOT re-report):\n{json.dumps(verified, indent=2)}")
    if discarded:
        sections.append(f"Previously Discarded Hypotheses:\n{json.dumps(discarded, indent=2)}")
    if recent_actions:
        sections.append(f"Recent Action History:\n{json.dumps(recent_actions, indent=2)}")
    if pending_console_errors:
        sections.append(f"New Console/Page Errors:\n{json.dumps(pending_console_errors, indent=2)}")
    if pending_http_errors:
        sections.append(f"New HTTP 4xx/5xx Errors:\n{json.dumps(pending_http_errors, indent=2)}")
    sections.append(f"Current ARIA Snapshot (truncated <= 4000 chars):\n```yaml\n{aria_snapshot}\n```")
    return "\n\n".join(sections)


def make_explorer_node(ctx: RunContext):
    async def explorer_node(state: AgentState) -> dict[str, Any]:
        if ctx.cancel_event.is_set():
            return {"error": "Run cancelled by user"}

        if state["step_count"] >= state["max_steps"]:
            return {}

        if state["total_cost_usd"] >= state["max_cost_usd"]:
            return {
                "error": (
                    f"Run LLM budget exceeded: ${state['total_cost_usd']:.4f} "
                    f">= cap ${state['max_cost_usd']:.2f}"
                )
            }

        visited_urls = list(state["visited_urls"])
        action_history = list(state["action_history"])
        existing_sigs = _finding_signatures(state["findings"])

        # Initial navigation on first entry
        if not visited_urls:
            try:
                obs = await ctx.driver.goto(state["target_url"], include_screenshot=True)
            except Exception as exc:
                friendly = format_navigation_error(state["target_url"], exc)
                logger.warning("Initial navigation failed for %s: %s", state["target_url"], exc)
                await ctx.events.emit(
                    ctx.run_id,
                    "step",
                    {
                        "node": "explorer",
                        "step": 0,
                        "max_steps": state["max_steps"],
                        "thought": friendly,
                        "action": "navigate",
                        "target": state["target_url"],
                        "url": state["target_url"],
                        "error": friendly,
                        "cost_usd": state["total_cost_usd"],
                    },
                )
                await ctx.events.emit(ctx.run_id, "error", {"message": friendly})
                return {"error": friendly}

            visited_urls.append(obs.url)
            if obs.screenshot_b64:
                await ctx.events.emit(
                    ctx.run_id,
                    "screenshot",
                    {"step": 0, "url": obs.url, "image_b64": obs.screenshot_b64},
                )

            bot_block = detect_bot_challenge(obs.title, obs.aria_snapshot, obs.http_errors)
            if bot_block is not None:
                logger.warning("Bot/CAPTCHA gate detected on %s: %s", obs.url, bot_block)
                await ctx.events.emit(
                    ctx.run_id,
                    "step",
                    {
                        "node": "explorer",
                        "step": 0,
                        "max_steps": state["max_steps"],
                        "thought": bot_block,
                        "action": "blocked",
                        "target": obs.url,
                        "url": obs.url,
                        "error": bot_block,
                        "http_errors": obs.http_errors,
                        "cost_usd": state["total_cost_usd"],
                    },
                )
                await ctx.events.emit(ctx.run_id, "error", {"message": bot_block})
                return {
                    "visited_urls": visited_urls,
                    "error": bot_block,
                }

            load_bug = (
                _detect_severe_post_action_bug(
                    action_desc=f"navigate {state['target_url']}",
                    console_errors=obs.console_errors,
                    http_errors=obs.http_errors,
                    existing_signatures=existing_sigs,
                    target_url=state["target_url"],
                )
                if _should_auto_flag_load_bug(state)
                else None
            )
            if load_bug is not None:
                shot_path = ctx.screenshot_dir / "step_0_bug.jpg"
                await ctx.driver.save_screenshot(shot_path)
                load_bug["screenshot_path"] = str(shot_path)
                load_thought = f"Detected severe first-party error on initial page load: {load_bug['title']}"
                load_record = ActionRecord(
                    step=0,
                    action="navigate",
                    target=state["target_url"],
                    value=None,
                    url_after=obs.url,
                    error=None,
                    console_errors=load_bug["console_errors"],
                    http_errors=load_bug["http_errors"],
                    thought=load_thought,
                )
                action_history.append(load_record)
                await ctx.events.emit(
                    ctx.run_id,
                    "step",
                    {
                        "node": "explorer",
                        "step": 0,
                        "max_steps": state["max_steps"],
                        "thought": load_thought,
                        "action": "navigate",
                        "target": state["target_url"],
                        "url": obs.url,
                        "console_errors": load_bug["console_errors"],
                        "http_errors": load_bug["http_errors"],
                        "cost_usd": state["total_cost_usd"],
                    },
                )
                return {
                    "visited_urls": visited_urls,
                    "action_history": action_history,
                    "suspected_bug": load_bug,
                    "repro_attempts": 0,
                    "repro_feedback": None,
                }
        else:
            obs = await ctx.driver.observe(include_screenshot=False)

        fp_obs_console, fp_obs_http = _filter_first_party_errors(
            obs.console_errors, obs.http_errors, state["target_url"]
        )
        user_prompt = _build_explorer_user_prompt(
            state=state,
            current_url=obs.url,
            page_title=obs.title,
            aria_snapshot=obs.aria_snapshot,
            pending_console_errors=fp_obs_console,
            pending_http_errors=fp_obs_http,
        )

        try:
            llm_resp = await ctx.llm.chat_completion(
                messages=[
                    {"role": "system", "content": EXPLORER_SYSTEM_PROMPT},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.0,
                max_tokens=4096,
                response_format={"type": "json_object"},
            )
        except BudgetExceededError as exc:
            await ctx.events.emit(ctx.run_id, "error", {"message": str(exc)})
            return {
                "visited_urls": visited_urls,
                "total_input_tokens": ctx.llm.tracker.total_input_tokens,
                "total_output_tokens": ctx.llm.tracker.total_output_tokens,
                "total_cost_usd": ctx.llm.tracker.total_cost_usd,
                "error": str(exc),
            }

        try:
            decision = extract_json_object(llm_resp.content)
        except ValueError as exc:
            logger.warning("Explorer JSON parse failed: %s", exc)
            decision = {
                "thought": f"Invalid JSON output from model ({exc}); stopping gracefully.",
                "action": "done",
                "role": None,
                "name": None,
                "value": None,
                "suspect_bug": None,
            }

        thought = str(decision.get("thought") or "")
        action = str(decision.get("action") or "done").strip().lower()
        role = decision.get("role")
        name = decision.get("name")
        value = decision.get("value")
        raw_suspect = decision.get("suspect_bug")

        next_step = state["step_count"] + 1
        totals = {
            "total_input_tokens": ctx.llm.tracker.total_input_tokens,
            "total_output_tokens": ctx.llm.tracker.total_output_tokens,
            "total_cost_usd": ctx.llm.tracker.total_cost_usd,
        }

        # Check if LLM flagged a suspected bug from current observation
        if isinstance(raw_suspect, dict) and raw_suspect.get("title"):
            category = str(raw_suspect.get("category") or "logic_bug")
            title = str(raw_suspect.get("title"))
            sig = f"{category}:{title.strip().lower()}"
            if sig not in existing_sigs:
                shot_path = ctx.screenshot_dir / f"step_{next_step}_suspect.jpg"
                shot_b64 = await ctx.driver.save_screenshot(shot_path)
                suspect_bug = {
                    "title": title,
                    "severity": str(raw_suspect.get("severity") or "medium"),
                    "category": category,
                    "summary": str(raw_suspect.get("summary") or thought),
                    "signature": sig,
                    "console_errors": obs.console_errors,
                    "http_errors": obs.http_errors,
                    "screenshot_path": str(shot_path),
                }
                await ctx.events.emit(
                    ctx.run_id,
                    "step",
                    {
                        "node": "explorer",
                        "step": next_step,
                        "max_steps": state["max_steps"],
                        "thought": thought,
                        "action": "flag_bug",
                        "target": title,
                        "url": obs.url,
                        "cost_usd": totals["total_cost_usd"],
                    },
                )
                await ctx.events.emit(
                    ctx.run_id,
                    "screenshot",
                    {"step": next_step, "url": obs.url, "image_b64": shot_b64},
                )
                if ctx.db is not None:
                    await ctx.db.update_run(
                        ctx.run_id,
                        step_count=next_step,
                        **totals,
                    )
                return {
                    "step_count": next_step,
                    "visited_urls": visited_urls,
                    "action_history": action_history,
                    "suspected_bug": suspect_bug,
                    "repro_attempts": 0,
                    "repro_feedback": None,
                    **totals,
                }

        # Execute the chosen browser action
        action_result = await ctx.driver.execute_action(
            action,
            role=str(role) if role is not None else None,
            name=str(name) if name is not None else None,
            value=str(value) if value is not None else None,
            url=str(value) if action == "navigate" and value is not None else None,
            include_screenshot=True,
        )

        if action_result.url_after and action_result.url_after not in visited_urls:
            visited_urls.append(action_result.url_after)

        record = ActionRecord(
            step=next_step,
            action=action_result.action,
            target=action_result.target,
            value=action_result.value,
            url_after=action_result.url_after,
            error=action_result.error,
            console_errors=action_result.console_errors,
            http_errors=action_result.http_errors,
            thought=thought,
        )
        action_history.append(record)

        await ctx.events.emit(
            ctx.run_id,
            "step",
            {
                "node": "explorer",
                "step": next_step,
                "max_steps": state["max_steps"],
                "thought": thought,
                "action": record["action"],
                "target": record["target"],
                "value": record["value"],
                "url": record["url_after"],
                "error": record["error"],
                "console_errors": record["console_errors"],
                "http_errors": record["http_errors"],
                "cost_usd": totals["total_cost_usd"],
            },
        )
        if action_result.screenshot_b64:
            await ctx.events.emit(
                ctx.run_id,
                "screenshot",
                {
                    "step": next_step,
                    "url": action_result.url_after,
                    "image_b64": action_result.screenshot_b64,
                },
            )

        if ctx.db is not None:
            await ctx.db.update_run(
                ctx.run_id,
                step_count=next_step,
                **totals,
            )

        # Auto-detect severe post-action bugs (first-party HTTP 5xx or uncaught JS error) to save an LLM turn
        auto_bug = _detect_severe_post_action_bug(
            action_desc=f"{record['action']} {record['target']}".strip(),
            console_errors=action_result.console_errors,
            http_errors=action_result.http_errors,
            existing_signatures=existing_sigs,
            target_url=state["target_url"],
        )
        if auto_bug is not None:
            shot_path = ctx.screenshot_dir / f"step_{next_step}_auto_bug.jpg"
            await ctx.driver.save_screenshot(shot_path)
            auto_bug["screenshot_path"] = str(shot_path)

        return {
            "step_count": next_step,
            "visited_urls": visited_urls,
            "action_history": action_history,
            "suspected_bug": auto_bug,
            "repro_attempts": 0,
            "repro_feedback": None,
            **totals,
        }

    return explorer_node
