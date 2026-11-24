from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any

from playwright.async_api import (
    Browser,
    BrowserContext,
    ConsoleMessage,
    Error as PlaywrightError,
    Locator,
    Page,
    Playwright,
    Response,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

ARIA_MAX_CHARS = 4000
_TRUNCATION_SUFFIX = "\n... [aria_snapshot truncated]"
_DATA_URI_RE = re.compile(r"data:[a-zA-Z0-9+/.-]+;base64,[A-Za-z0-9+/=]{40,}")

_VALID_ARIA_ROLES: frozenset[str] = frozenset(
    {
        "alert",
        "alertdialog",
        "article",
        "banner",
        "button",
        "cell",
        "checkbox",
        "columnheader",
        "combobox",
        "complementary",
        "contentinfo",
        "dialog",
        "document",
        "feed",
        "figure",
        "form",
        "grid",
        "gridcell",
        "group",
        "heading",
        "img",
        "link",
        "list",
        "listbox",
        "listitem",
        "log",
        "main",
        "marquee",
        "math",
        "menu",
        "menubar",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "navigation",
        "note",
        "option",
        "progressbar",
        "radio",
        "radiogroup",
        "region",
        "row",
        "rowgroup",
        "rowheader",
        "scrollbar",
        "search",
        "searchbox",
        "separator",
        "slider",
        "spinbutton",
        "status",
        "switch",
        "tab",
        "table",
        "tablist",
        "tabpanel",
        "term",
        "textbox",
        "timer",
        "toolbar",
        "tooltip",
        "tree",
        "treegrid",
        "treeitem",
    }
)

_ROLE_FALLBACKS: dict[str, tuple[str, ...]] = {
    "textbox": ("spinbutton", "searchbox", "combobox"),
    "spinbutton": ("textbox", "searchbox"),
    "searchbox": ("textbox", "spinbutton"),
    "input": ("textbox", "spinbutton", "searchbox", "combobox"),
    "number": ("spinbutton", "textbox"),
    "field": ("textbox", "spinbutton", "searchbox"),
    "select": ("combobox", "listbox"),
    "dropdown": ("combobox", "listbox"),
    "button": ("link",),
    "link": ("button",),
}


def truncate_aria_snapshot(snapshot: str, max_chars: int = ARIA_MAX_CHARS) -> str:
    """Strip noise (blank lines, data URIs, trailing whitespace) and cap snapshot length."""
    if max_chars <= 0:
        return ""

    cleaned_lines: list[str] = []
    for raw_line in snapshot.splitlines():
        line = _DATA_URI_RE.sub("data:<omitted>", raw_line.rstrip())
        if not line.strip():
            continue
        cleaned_lines.append(line)

    cleaned = "\n".join(cleaned_lines)
    if len(cleaned) <= max_chars:
        return cleaned

    if max_chars <= len(_TRUNCATION_SUFFIX):
        return cleaned[:max_chars]

    budget = max_chars - len(_TRUNCATION_SUFFIX)
    candidate = cleaned[:budget]
    last_newline = candidate.rfind("\n")
    if last_newline > budget // 2:
        candidate = candidate[:last_newline]
    return f"{candidate}{_TRUNCATION_SUFFIX}"


_BOT_CHALLENGE_TITLES: tuple[str, ...] = (
    "just a moment...",
    "attention required! | cloudflare",
    "ddos-guard",
    "human verification",
    "bot verification",
    "are you a robot",
    "verify you are human",
)

_BOT_CHALLENGE_BODY_MARKERS: tuple[str, ...] = (
    "verify you are human",
    "checking your browser before accessing",
    "checking if the site connection is secure",
    "enable javascript and cookies to continue",
    "performing security verification",
    "please complete the security check",
    "unusual traffic from your computer",
    "complete the captcha",
    "cloudflare ray id",
)


def detect_bot_challenge(
    title: str,
    aria_snapshot: str,
    http_errors: list[dict[str, Any]] | None = None,
) -> str | None:
    """Detect unmistakable anti-bot / CAPTCHA interstitials so ChaosQA stops cleanly."""
    clean_title = (title or "").strip().lower()
    clean_aria = (aria_snapshot or "").strip().lower()
    is_short_interstitial = len(clean_aria) < 1500

    for marker in _BOT_CHALLENGE_TITLES:
        if marker in clean_title:
            return (
                f"Target URL is gated by an anti-bot or CAPTCHA challenge (page title: {title!r}) "
                "and cannot be tested automatically."
            )

    if is_short_interstitial:
        for marker in _BOT_CHALLENGE_BODY_MARKERS:
            if marker in clean_aria:
                return (
                    f"Target URL is gated by an anti-bot or CAPTCHA challenge (matched {marker!r}) "
                    "and cannot be tested automatically."
                )
        if "access denied" in clean_title and any(
            int(e.get("status", 0)) in (403, 429, 503) for e in (http_errors or [])
        ):
            return (
                f"Target URL blocked automated access (HTTP 403/429/503, page title: {title!r}) "
                "and cannot be tested automatically."
            )

    return None


def format_navigation_error(url: str, exc: Exception) -> str:
    """Translate raw Playwright goto() exceptions into a clean user-facing error message."""
    raw = str(exc)
    first_line = raw.splitlines()[0].strip() if raw else type(exc).__name__
    upper = raw.upper()

    if "ERR_NAME_NOT_RESOLVED" in upper:
        return f"Target URL is unreachable (DNS lookup failed): {url}"
    if "ERR_CONNECTION_REFUSED" in upper:
        return f"Target URL refused connection (is the server running?): {url}"
    if "ERR_CONNECTION_TIMED_OUT" in upper or isinstance(exc, PlaywrightTimeoutError) or "TIMEOUT" in upper:
        return f"Target URL timed out while loading: {url}"
    if "ERR_CERT_" in upper or "ERR_SSL_" in upper:
        return f"Target URL failed TLS/SSL certificate validation: {url}"
    if "ERR_INTERNET_DISCONNECTED" in upper or "ERR_NETWORK" in upper or "ERR_ADDRESS_UNREACHABLE" in upper:
        return f"Network error reaching target URL: {url}"
    return f"Failed to load target URL ({url}): {first_line}"


@dataclass
class BrowserObservation:
    url: str
    title: str
    aria_snapshot: str
    console_errors: list[str] = field(default_factory=list)
    http_errors: list[dict[str, Any]] = field(default_factory=list)
    screenshot_b64: str | None = None


@dataclass
class ActionResult:
    ok: bool
    action: str
    target: str
    value: str | None
    url_after: str
    error: str | None = None
    console_errors: list[str] = field(default_factory=list)
    http_errors: list[dict[str, Any]] = field(default_factory=list)
    screenshot_b64: str | None = None


class BrowserDriver:
    """Async Playwright Chromium driver capturing ARIA snapshots, console/HTTP errors, and screenshots."""

    def __init__(
        self,
        *,
        headless: bool = True,
        viewport_width: int = 1280,
        viewport_height: int = 800,
        action_timeout_ms: int = 5000,
    ) -> None:
        self.headless = headless
        self.viewport_width = viewport_width
        self.viewport_height = viewport_height
        self.action_timeout_ms = action_timeout_ms

        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None

        self._console_errors: list[str] = []
        self._http_errors: list[dict[str, Any]] = []
        self._pending_tasks: set[asyncio.Task[Any]] = set()

    @property
    def page(self) -> Page:
        if self._page is None:
            raise RuntimeError("BrowserDriver is not started")
        return self._page

    async def __aenter__(self) -> BrowserDriver:
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def start(self) -> None:
        if self._page is not None:
            return
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(headless=self.headless)
        self._context = await self._browser.new_context(
            viewport={"width": self.viewport_width, "height": self.viewport_height}
        )
        self._page = await self._context.new_page()
        self._page.set_default_timeout(self.action_timeout_ms)

        self._page.on("console", self._on_console)
        self._page.on("pageerror", self._on_pageerror)
        self._page.on("response", self._on_response)

    async def close(self) -> None:
        if self._pending_tasks:
            await asyncio.gather(*list(self._pending_tasks), return_exceptions=True)
            self._pending_tasks.clear()

        if self._context is not None:
            try:
                await self._context.close()
            except Exception:
                pass
            self._context = None
            self._page = None
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    def _on_console(self, msg: ConsoleMessage) -> None:
        if msg.type == "error":
            text = msg.text.strip()
            if text:
                self._console_errors.append(f"console.error: {text}")

    def _on_pageerror(self, err: Any) -> None:
        name = getattr(err, "name", None)
        message = getattr(err, "message", None)
        if name and message:
            formatted = f"{name}: {message}"
        else:
            formatted = str(err)
        self._console_errors.append(formatted)

    def _on_response(self, response: Response) -> None:
        if response.status < 400:
            return
        task = asyncio.create_task(self._record_http_error(response))
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    async def _record_http_error(self, response: Response) -> None:
        body_snippet = ""
        try:
            body = await asyncio.wait_for(response.text(), timeout=1.0)
            body_snippet = body.strip()[:300]
        except Exception:
            body_snippet = ""
        self._http_errors.append(
            {
                "status": response.status,
                "method": response.request.method,
                "url": response.url,
                "body_snippet": body_snippet,
            }
        )

    async def drain_errors(self) -> tuple[list[str], list[dict[str, Any]]]:
        """Await pending HTTP error captures, return buffered errors, and clear step buffers."""
        if self._pending_tasks:
            done, _ = await asyncio.wait(list(self._pending_tasks), timeout=1.0)
            for t in done:
                self._pending_tasks.discard(t)
        console_errors = list(self._console_errors)
        http_errors = list(self._http_errors)
        self._console_errors.clear()
        self._http_errors.clear()
        return console_errors, http_errors

    async def _settle(self, networkidle_timeout_ms: int = 1500, extra_sleep: float = 0.15) -> None:
        try:
            await self.page.wait_for_load_state("networkidle", timeout=networkidle_timeout_ms)
        except PlaywrightTimeoutError:
            pass
        if extra_sleep > 0:
            await asyncio.sleep(extra_sleep)

    async def goto(
        self,
        url: str,
        *,
        include_screenshot: bool = False,
        timeout_ms: int = 15000,
    ) -> BrowserObservation:
        await self.drain_errors()
        await self.page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        await self._settle(networkidle_timeout_ms=3000, extra_sleep=0.2)
        return await self.observe(include_screenshot=include_screenshot)

    async def screenshot_b64(self, *, quality: int = 60) -> str:
        raw = await self.page.screenshot(type="jpeg", quality=quality, full_page=False)
        return base64.b64encode(raw).decode("ascii")

    async def save_screenshot(self, path: Path, *, quality: int = 75) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = await self.page.screenshot(type="jpeg", quality=quality, full_page=False)
        path.write_bytes(raw)
        return base64.b64encode(raw).decode("ascii")

    async def get_aria_snapshot(self, max_chars: int = ARIA_MAX_CHARS) -> str:
        try:
            raw = await self.page.locator("body").aria_snapshot(timeout=self.action_timeout_ms)
        except PlaywrightError:
            raw = ""
        return truncate_aria_snapshot(raw, max_chars=max_chars)

    async def observe(self, *, include_screenshot: bool = False) -> BrowserObservation:
        aria = await self.get_aria_snapshot()
        try:
            title = await self.page.title()
        except PlaywrightError:
            title = ""
        console_errors, http_errors = await self.drain_errors()
        shot = await self.screenshot_b64() if include_screenshot else None
        return BrowserObservation(
            url=self.page.url,
            title=title,
            aria_snapshot=aria,
            console_errors=console_errors,
            http_errors=http_errors,
            screenshot_b64=shot,
        )

    async def _resolve_locator(
        self,
        *,
        action: str,
        role: str | None,
        name: str | None,
    ) -> Locator | None:
        norm_role = (role or "").strip().lower()
        clean_name = (name or "").strip()

        candidates: list[Locator] = []

        roles_to_try: list[str] = []
        if norm_role in _VALID_ARIA_ROLES:
            roles_to_try.append(norm_role)
        for alt in _ROLE_FALLBACKS.get(norm_role, ()):
            if alt not in roles_to_try and alt in _VALID_ARIA_ROLES:
                roles_to_try.append(alt)

        for r in roles_to_try:
            if clean_name:
                candidates.append(self.page.get_by_role(r, name=clean_name, exact=True))  # type: ignore[arg-type]
                candidates.append(self.page.get_by_role(r, name=clean_name))  # type: ignore[arg-type]
            else:
                candidates.append(self.page.get_by_role(r))  # type: ignore[arg-type]

        if clean_name:
            candidates.append(self.page.get_by_label(clean_name, exact=True))
            candidates.append(self.page.get_by_label(clean_name))
            candidates.append(self.page.get_by_placeholder(clean_name, exact=True))
            candidates.append(self.page.get_by_placeholder(clean_name))
            if action in ("click", "dblclick", "press"):
                candidates.append(self.page.get_by_text(clean_name, exact=True))
                candidates.append(self.page.get_by_text(clean_name))

        for loc in candidates:
            try:
                count = await loc.count()
            except PlaywrightError:
                continue
            if count == 0:
                continue
            for idx in range(min(count, 5)):
                nth = loc.nth(idx)
                try:
                    if await nth.is_visible():
                        return nth
                except PlaywrightError:
                    continue
            return loc.first

        # Fallback for unlabeled inputs where aria_snapshot shows `- textbox: "<current value>"`
        # and the LLM mistakenly passes the current value as `name`.
        # Never blindly fall back to an unrelated labeled input (e.g., typing a removed cart
        # quantity into the Promo code field) — require an exact current input_value() match.
        if clean_name and action in ("fill", "press"):
            fallback_roles = roles_to_try or ["textbox", "searchbox", "spinbutton"]
            for r in fallback_roles:
                role_loc = self.page.get_by_role(r)  # type: ignore[arg-type]
                try:
                    count = await role_loc.count()
                except PlaywrightError:
                    continue
                for idx in range(min(count, 10)):
                    nth = role_loc.nth(idx)
                    try:
                        if not await nth.is_visible():
                            continue
                        current_val = (await nth.input_value(timeout=500)).strip()
                        if current_val and current_val == clean_name:
                            return nth
                    except PlaywrightError:
                        continue

        return None

    async def execute_action(
        self,
        action: str,
        *,
        role: str | None = None,
        name: str | None = None,
        value: str | None = None,
        url: str | None = None,
        include_screenshot: bool = True,
    ) -> ActionResult:
        """Execute a single structured browser action and return step errors and optional screenshot."""
        norm_action = action.strip().lower()
        target_desc = (
            url
            if norm_action == "navigate" and url
            else (f"{role}:{name}" if role and name else (name or role or value or ""))
        )

        # Drain any stale errors before performing this action
        await self.drain_errors()

        if norm_action == "done":
            shot = await self.screenshot_b64() if include_screenshot else None
            return ActionResult(
                ok=True,
                action="done",
                target="",
                value=None,
                url_after=self.page.url,
                screenshot_b64=shot,
            )

        error_msg: str | None = None
        try:
            if norm_action == "navigate":
                dest = (url or value or "").strip()
                if not dest:
                    raise ValueError("navigate action requires a url or value")
                await self.page.goto(dest, wait_until="domcontentloaded", timeout=15000)
                await self._settle(networkidle_timeout_ms=2500, extra_sleep=0.15)

            elif norm_action == "click":
                locator = await self._resolve_locator(action="click", role=role, name=name)
                if locator is None:
                    raise LookupError(f"Could not locate clickable element (role={role!r}, name={name!r})")
                await locator.click(timeout=self.action_timeout_ms)
                await self._settle()

            elif norm_action == "dblclick":
                locator = await self._resolve_locator(action="dblclick", role=role, name=name)
                if locator is None:
                    raise LookupError(f"Could not locate clickable element (role={role!r}, name={name!r})")
                await locator.dblclick(timeout=self.action_timeout_ms)
                await self._settle()

            elif norm_action == "fill":
                locator = await self._resolve_locator(action="fill", role=role, name=name)
                if locator is None:
                    raise LookupError(f"Could not locate input element (role={role!r}, name={name!r})")
                fill_val = "" if value is None else str(value)
                await locator.fill(fill_val, timeout=self.action_timeout_ms)
                try:
                    await locator.blur(timeout=1000)
                except PlaywrightError:
                    pass
                await self._settle()

            elif norm_action == "select":
                locator = await self._resolve_locator(
                    action="select", role=role or "combobox", name=name
                )
                if locator is None:
                    raise LookupError(f"Could not locate select element (role={role!r}, name={name!r})")
                if value is None:
                    raise ValueError("select action requires a value")
                await locator.select_option(str(value), timeout=self.action_timeout_ms)
                await self._settle()

            elif norm_action == "press":
                key = (value or "Enter").strip()
                if role or name:
                    locator = await self._resolve_locator(action="press", role=role, name=name)
                    if locator is None:
                        raise LookupError(
                            f"Could not locate element for key press (role={role!r}, name={name!r})"
                        )
                    await locator.press(key, timeout=self.action_timeout_ms)
                else:
                    await self.page.keyboard.press(key)
                await self._settle()

            else:
                raise ValueError(f"Unsupported browser action: {action!r}")

        except Exception as exc:
            error_msg = str(exc)

        console_errors, http_errors = await self.drain_errors()
        shot: str | None = None
        if include_screenshot:
            try:
                shot = await self.screenshot_b64()
            except PlaywrightError:
                shot = None

        return ActionResult(
            ok=error_msg is None,
            action=norm_action,
            target=target_desc,
            value=value,
            url_after=self.page.url,
            error=error_msg,
            console_errors=console_errors,
            http_errors=http_errors,
            screenshot_b64=shot,
        )
