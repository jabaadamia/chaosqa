from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlparse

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
_URL_RE = re.compile(r"https?://[^\s)'\"<>]+")
_VIEWPORT_DIMS_RE = re.compile(r"^\s*(\d{3,4})\s*[x×,]\s*(\d{3,4})\s*$", re.IGNORECASE)
_COMMON_SECOND_LEVEL_TLDS: frozenset[str] = frozenset(
    {"co", "com", "edu", "gov", "org", "net", "ac", "mil"}
)
VIEWPORT_PRESETS: dict[str, tuple[int, int]] = {
    "mobile": (390, 844),
    "tablet": (768, 1024),
    "desktop": (1280, 800),
}


def parse_viewport_size(value: str | None) -> tuple[int, int]:
    """Parse a viewport preset ('mobile'|'tablet'|'desktop') or 'WxH' string into clamped (width, height)."""
    cleaned = (value or "mobile").strip().lower()
    if cleaned in VIEWPORT_PRESETS:
        return VIEWPORT_PRESETS[cleaned]
    match = _VIEWPORT_DIMS_RE.match(cleaned)
    if match:
        width = max(320, min(1920, int(match.group(1))))
        height = max(480, min(1200, int(match.group(2))))
        return width, height
    return VIEWPORT_PRESETS["mobile"]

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


def _clean_aria_text(snapshot: str) -> str:
    """Strip noise (blank lines, data URIs, trailing whitespace) without truncating."""
    cleaned_lines: list[str] = []
    for raw_line in (snapshot or "").splitlines():
        line = _DATA_URI_RE.sub("data:<omitted>", raw_line.rstrip())
        if not line.strip():
            continue
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines)


def truncate_aria_snapshot(snapshot: str, max_chars: int = ARIA_MAX_CHARS) -> str:
    """Strip noise (blank lines, data URIs, trailing whitespace) and cap snapshot length."""
    if max_chars <= 0:
        return ""

    cleaned = _clean_aria_text(snapshot)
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


def _slice_lines_by_scroll(text: str, max_chars: int, scroll_ratio: float) -> str:
    """Slice a long ARIA block around scroll_ratio so scrolling reveals lower sections."""
    if len(text) <= max_chars:
        return text
    if scroll_ratio <= 0.05:
        return truncate_aria_snapshot(text, max_chars=max_chars)
    lines = text.splitlines()
    if len(lines) <= 4:
        return truncate_aria_snapshot(text, max_chars=max_chars)
    start_idx = min(len(lines) - 1, int(len(lines) * min(0.85, scroll_ratio)))
    window = "\n".join(lines[start_idx:])
    prefix = "... [scrolled past earlier content]\n"
    if max_chars <= len(prefix) + 20:
        return truncate_aria_snapshot(window, max_chars=max_chars)
    return prefix + truncate_aria_snapshot(window, max_chars=max_chars - len(prefix))


def compose_smart_aria_snapshot(
    *,
    body_snapshot: str,
    main_snapshot: str = "",
    dialog_snapshot: str = "",
    viewport_summary: str = "",
    scroll_y: int = 0,
    scroll_height: int = 0,
    viewport_height: int = 0,
    max_chars: int = ARIA_MAX_CHARS,
) -> str:
    """Prioritize active dialogs, viewport interactive elements, and <main> within max_chars."""
    if max_chars <= 0:
        return ""

    body_cleaned = _clean_aria_text(body_snapshot)
    dialog_cleaned = _clean_aria_text(dialog_snapshot)
    main_cleaned = _clean_aria_text(main_snapshot)
    viewport_cleaned = _clean_aria_text(viewport_summary)

    # Fast path: short page with no scroll offset and no separate dialog — preserve exact ARIA tree
    if len(body_cleaned) <= max_chars and scroll_y <= 0 and not dialog_cleaned:
        return body_cleaned

    parts: list[str] = []
    remaining = max_chars
    max_scroll = max(0, scroll_height - viewport_height)
    scroll_ratio = (scroll_y / max_scroll) if max_scroll > 0 else 0.0

    if max_scroll > 50:
        pct = min(100, int(round(scroll_ratio * 100)))
        scroll_header = (
            f"# Scroll Position: y={scroll_y}px / {max_scroll}px ({pct}%) "
            f"— use action=\"scroll\" value=\"down\"|\"up\" to see more"
        )
        if len(scroll_header) + 2 < remaining:
            parts.append(scroll_header)
            remaining -= len(scroll_header) + 2

    if dialog_cleaned and remaining > 120:
        header = "# Active Dialog / Overlay\n"
        budget = min(int(max_chars * 0.28), remaining - len(header))
        if budget > 40:
            block = header + truncate_aria_snapshot(dialog_cleaned, max_chars=budget)
            parts.append(block)
            remaining -= len(block) + 2

    if viewport_cleaned and remaining > 160:
        header = "# Viewport Interactive Elements (currently visible on screen)\n"
        budget = min(int(max_chars * 0.35), remaining - len(header))
        if budget > 60:
            block = header + truncate_aria_snapshot(viewport_cleaned, max_chars=budget)
            parts.append(block)
            remaining -= len(block) + 2

    if main_cleaned and remaining > 200:
        header = "# Main Content\n"
        # Reserve ~22% of max_chars for top-of-page navigation/header when body has content
        nav_reserve = min(int(max_chars * 0.22), len(body_cleaned) + 32) if body_cleaned else 0
        budget = max(120, remaining - nav_reserve - len(header))
        budget = min(budget, remaining - len(header))
        if budget > 60:
            sliced_main = _slice_lines_by_scroll(main_cleaned, budget, scroll_ratio)
            block = header + sliced_main
            parts.append(block)
            remaining -= len(block) + 2

    if body_cleaned and remaining > 100:
        header = "# Page Navigation / Top\n"
        budget = remaining - len(header)
        if budget > 40:
            block = header + truncate_aria_snapshot(body_cleaned, max_chars=budget)
            parts.append(block)

    if not parts:
        return truncate_aria_snapshot(body_snapshot, max_chars=max_chars)

    composed = "\n\n".join(parts)
    if len(composed) > max_chars:
        return truncate_aria_snapshot(composed, max_chars=max_chars)
    return composed


def _registrable_domain(host: str) -> str:
    h = host.strip().lower().rstrip(".")
    if h.startswith("www."):
        h = h[4:]
    if h in ("localhost", "127.0.0.1", "::1"):
        return h
    parts = [p for p in h.split(".") if p]
    if len(parts) <= 2 or all(p.isdigit() for p in parts):
        return ".".join(parts)
    if len(parts[-1]) == 2 and parts[-2] in _COMMON_SECOND_LEVEL_TLDS:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def is_same_site_url(candidate_url: str, target_url: str) -> bool:
    """Return True when candidate_url belongs to the same site/domain as target_url (or is inline/relative)."""
    if not candidate_url or not target_url:
        return True
    cand = urlparse(candidate_url.strip())
    if cand.scheme not in ("http", "https") or not cand.hostname:
        return True
    tgt = urlparse(target_url.strip())
    if not tgt.hostname:
        return True
    c_host = cand.hostname.lower()
    t_host = tgt.hostname.lower()
    if c_host == t_host:
        return True
    if {c_host, t_host} <= {"localhost", "127.0.0.1"}:
        return True
    return _registrable_domain(c_host) == _registrable_domain(t_host)


def extract_source_url_from_error(err_text: str) -> str | None:
    """Extract the first HTTP(S) URL from a console/pageerror message or stack frame."""
    match = _URL_RE.search(err_text or "")
    if not match:
        return None
    return match.group(0).rstrip(".,;:)")


def summarize_action_error(raw_error: str) -> str:
    """Condense verbose Playwright error call logs into a concise, actionable 1-2 line summary."""
    text = (raw_error or "").strip()
    if not text:
        return ""

    if "intercepts pointer events" in text.lower():
        blocker = "an overlay element"
        for line in text.splitlines():
            if "intercepts pointer events" in line.lower():
                tag_match = re.search(r"<[^>]{1,120}>", line)
                if tag_match:
                    blocker = tag_match.group(0)
                break
        return (
            f"Click blocked: {blocker} intercepts pointer events. "
            "Dismiss the visible banner/modal/overlay first before retrying."
        )

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    first_line = lines[0]
    if "Call log:" in text:
        reason = ""
        for line in lines[1:]:
            lower = line.lower()
            if any(
                key in lower
                for key in (
                    "strict mode violation",
                    "not visible",
                    "not enabled",
                    "detached",
                    "resolved to",
                    "outside of the viewport",
                )
            ):
                reason = line.lstrip("- ").strip()
                break
        combined = f"{first_line} ({reason})" if reason else first_line
        return combined[:280]

    return first_line[:280]


def compute_aria_diff(
    before_aria: str,
    after_aria: str,
    *,
    max_lines: int = 6,
) -> dict[str, Any]:
    """Compute a compact structural diff between before/after ARIA snapshots."""
    def _meaningful_lines(text: str) -> list[str]:
        out: list[str] = []
        for raw in (text or "").splitlines():
            line = raw.strip()
            if not line or line.startswith(("# Scroll Position:", "... [")):
                continue
            out.append(line)
        return out

    before_lines = _meaningful_lines(before_aria)
    after_lines = _meaningful_lines(after_aria)

    before_counts: dict[str, int] = {}
    for line in before_lines:
        before_counts[line] = before_counts.get(line, 0) + 1

    after_counts: dict[str, int] = {}
    for line in after_lines:
        after_counts[line] = after_counts.get(line, 0) + 1

    added: list[str] = []
    seen_added = dict(before_counts)
    for line in after_lines:
        if seen_added.get(line, 0) > 0:
            seen_added[line] -= 1
        else:
            added.append(line[:110])

    removed: list[str] = []
    seen_removed = dict(after_counts)
    for line in before_lines:
        if seen_removed.get(line, 0) > 0:
            seen_removed[line] -= 1
        else:
            removed.append(line[:110])

    return {
        "changed": bool(added or removed),
        "added_count": len(added),
        "removed_count": len(removed),
        "added_sample": added[:max_lines],
        "removed_sample": removed[:max_lines],
    }


def format_observed_diff(
    *,
    url_before: str,
    url_after: str,
    title_before: str = "",
    title_after: str = "",
    aria_diff: dict[str, Any] | None = None,
    network_events: list[dict[str, Any]] | None = None,
    layout_anomalies: list[str] | None = None,
    target_url: str = "",
    error: str | None = None,
) -> str:
    """Format a concise Before -> After summary for Explorer's hypothesis verification."""
    parts: list[str] = []

    if error:
        parts.append(f"Action failed: {error}")

    if url_before and url_after:
        if url_before != url_after:
            parts.append(f"URL changed: {url_before} -> {url_after}")
        else:
            parts.append(f"URL unchanged ({url_after})")

    if title_before and title_after and title_before != title_after:
        parts.append(f"Title changed: {title_before!r} -> {title_after!r}")

    if layout_anomalies:
        parts.append("Layout anomalies: " + "; ".join(layout_anomalies[:3]))

    same_site_net: list[str] = []
    for ev in network_events or []:
        ev_url = str(ev.get("url") or "")
        if target_url and not is_same_site_url(ev_url, target_url):
            continue
        parsed = urlparse(ev_url)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        same_site_net.append(f"{ev.get('method', 'GET')} {path[:70]} -> {ev.get('status')}")

    if same_site_net:
        shown = ", ".join(same_site_net[:5])
        extra = f" (+{len(same_site_net) - 5} more)" if len(same_site_net) > 5 else ""
        parts.append(f"Same-site network ({len(same_site_net)}): {shown}{extra}")
    else:
        parts.append("Same-site network: 0 requests")

    if aria_diff is not None:
        if not aria_diff.get("changed"):
            parts.append("DOM/ARIA: NO VISIBLE CHANGE")
        else:
            add_n = int(aria_diff.get("added_count") or 0)
            rem_n = int(aria_diff.get("removed_count") or 0)
            add_sample = aria_diff.get("added_sample") or []
            rem_sample = aria_diff.get("removed_sample") or []
            dom_bits = [f"+{add_n}/-{rem_n} lines"]
            if add_sample:
                dom_bits.append("added: " + "; ".join(add_sample[:3]))
            if rem_sample:
                dom_bits.append("removed: " + "; ".join(rem_sample[:2]))
            parts.append("DOM/ARIA: " + " | ".join(dom_bits))

    return " | ".join(parts)[:700]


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
    viewport: str = "1280x800"
    console_errors: list[str] = field(default_factory=list)
    http_errors: list[dict[str, Any]] = field(default_factory=list)
    layout_anomalies: list[str] = field(default_factory=list)
    screenshot_b64: str | None = None


@dataclass
class ActionResult:
    ok: bool
    action: str
    target: str
    value: str | None
    url_after: str
    url_before: str = ""
    error: str | None = None
    console_errors: list[str] = field(default_factory=list)
    http_errors: list[dict[str, Any]] = field(default_factory=list)
    network_events: list[dict[str, Any]] = field(default_factory=list)
    layout_anomalies: list[str] = field(default_factory=list)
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
        self._network_events: list[dict[str, Any]] = []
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
        self._browser = await self._playwright.chromium.launch(
            headless=self.headless,
            args=["--disable-dev-shm-usage"],
        )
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
                loc = getattr(msg, "location", None) or {}
                loc_url = str(loc.get("url") or "").strip()
                line_num = loc.get("lineNumber")
                suffix = ""
                if loc_url and loc_url not in text:
                    suffix = (
                        f" ({loc_url[:140]}:{line_num})"
                        if line_num is not None
                        else f" ({loc_url[:140]})"
                    )
                self._console_errors.append(f"console.error: {text}{suffix}")

    def _on_pageerror(self, err: Any) -> None:
        name = getattr(err, "name", None)
        message = getattr(err, "message", None)
        if name and message:
            formatted = f"{name}: {message}"
        else:
            formatted = str(err)
        stack = str(getattr(err, "stack", None) or "")
        src_url = extract_source_url_from_error(stack)
        if src_url and src_url not in formatted:
            formatted = f"{formatted} ({src_url[:140]})"
        self._console_errors.append(formatted)

    def _on_response(self, response: Response) -> None:
        res_type = getattr(response.request, "resource_type", "") or ""
        if res_type in ("document", "xhr", "fetch") and len(self._network_events) < 25:
            self._network_events.append(
                {
                    "status": response.status,
                    "method": response.request.method,
                    "url": response.url,
                    "resource_type": res_type,
                }
            )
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
        console_errors, http_errors, _ = await self.drain_step_telemetry()
        return console_errors, http_errors

    async def drain_step_telemetry(
        self,
    ) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
        """Await pending HTTP error captures, return buffered errors + network events, and clear buffers."""
        if self._pending_tasks:
            done, _ = await asyncio.wait(list(self._pending_tasks), timeout=1.0)
            for t in done:
                self._pending_tasks.discard(t)
        console_errors = list(self._console_errors)
        http_errors = list(self._http_errors)
        network_events = list(self._network_events)
        self._console_errors.clear()
        self._http_errors.clear()
        self._network_events.clear()
        return console_errors, http_errors, network_events

    async def _settle(self, networkidle_timeout_ms: int = 1000, extra_sleep: float = 0.2) -> None:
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

    async def _collect_viewport_interactive_summary(self) -> tuple[str, int, int, int]:
        """Collect concise ARIA-style interactive elements currently inside the viewport + scroll metrics."""
        try:
            data = await self.page.evaluate(
                """() => {
                    const vh = window.innerHeight || 800;
                    const scrollY = Math.round(window.scrollY || 0);
                    const scrollHeight = Math.round(document.documentElement.scrollHeight || document.body.scrollHeight || vh);
                    const sel = 'a[href], button, input, select, textarea, [role="button"], [role="link"], [role="textbox"], [role="searchbox"], [role="spinbutton"], [role="combobox"], [role="tab"], [role="checkbox"]';
                    const nodes = Array.from(document.querySelectorAll(sel));
                    const items = [];
                    const seen = new Set();
                    for (const el of nodes) {
                        if (items.length >= 35) break;
                        const rect = el.getBoundingClientRect();
                        if (!rect || rect.width < 2 || rect.height < 2) continue;
                        if (rect.bottom <= 0 || rect.top >= vh) continue;
                        const style = window.getComputedStyle(el);
                        if (style.visibility === 'hidden' || style.display === 'none' || style.opacity === '0') continue;
                        const tag = el.tagName.toLowerCase();
                        let role = (el.getAttribute('role') || '').toLowerCase();
                        if (!role) {
                            if (tag === 'a') role = 'link';
                            else if (tag === 'button') role = 'button';
                            else if (tag === 'select') role = 'combobox';
                            else if (tag === 'textarea') role = 'textbox';
                            else if (tag === 'input') {
                                const t = (el.getAttribute('type') || 'text').toLowerCase();
                                if (t === 'hidden') continue;
                                if (t === 'number') role = 'spinbutton';
                                else if (t === 'search') role = 'searchbox';
                                else if (t === 'checkbox') role = 'checkbox';
                                else if (t === 'radio') role = 'radio';
                                else if (t === 'submit' || t === 'button') role = 'button';
                                else role = 'textbox';
                            }
                        }
                        if (!role) continue;
                        let name = (el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('title') || '').trim();
                        if (!name && el.id) {
                            const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                            if (lbl) name = (lbl.innerText || '').trim();
                        }
                        if (!name) {
                            name = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                        }
                        if (!name) {
                            const img = el.querySelector('img[alt]');
                            if (img) name = (img.getAttribute('alt') || '').trim();
                        }
                        if (name.length > 60) name = name.slice(0, 60) + '...';
                        const val = (tag === 'input' || tag === 'textarea' || tag === 'select') ? String(el.value || '').trim().slice(0, 30) : '';
                        const line = name
                            ? (val ? `- ${role} "${name}": "${val}"` : `- ${role} "${name}"`)
                            : (val ? `- ${role}: "${val}"` : `- ${role}`);
                        if (seen.has(line)) continue;
                        seen.add(line);
                        items.push(line);
                    }
                    return { summary: items.join('\\n'), scrollY, scrollHeight, vh };
                }"""
            )
            if isinstance(data, dict):
                return (
                    str(data.get("summary") or ""),
                    int(data.get("scrollY") or 0),
                    int(data.get("scrollHeight") or 0),
                    int(data.get("vh") or self.viewport_height),
                )
        except PlaywrightError:
            pass
        return "", 0, 0, self.viewport_height

    async def get_aria_snapshot(self, max_chars: int = ARIA_MAX_CHARS) -> str:
        try:
            body_raw = await self.page.locator("body").aria_snapshot(timeout=self.action_timeout_ms)
        except PlaywrightError:
            body_raw = ""

        dialog_raw = ""
        try:
            dialog_loc = self.page.locator('[role="dialog"], [role="alertdialog"], [aria-modal="true"]').first
            if await dialog_loc.count() > 0 and await dialog_loc.is_visible():
                dialog_raw = await dialog_loc.aria_snapshot(timeout=1500)
        except PlaywrightError:
            dialog_raw = ""

        viewport_summary, scroll_y, scroll_height, vh = await self._collect_viewport_interactive_summary()

        # Fast path when entire page fits comfortably and isn't scrolled
        body_cleaned = _clean_aria_text(body_raw)
        if len(body_cleaned) <= max_chars and scroll_y <= 0 and not dialog_raw.strip():
            return body_cleaned

        main_raw = ""
        try:
            main_loc = self.page.locator('main, [role="main"]').first
            if await main_loc.count() > 0:
                main_raw = await main_loc.aria_snapshot(timeout=2000)
        except PlaywrightError:
            main_raw = ""

        return compose_smart_aria_snapshot(
            body_snapshot=body_raw,
            main_snapshot=main_raw,
            dialog_snapshot=dialog_raw,
            viewport_summary=viewport_summary,
            scroll_y=scroll_y,
            scroll_height=scroll_height,
            viewport_height=vh,
            max_chars=max_chars,
        )

    async def _collect_layout_anomalies(self) -> list[str]:
        """Detect unmistakable deterministic CSS geometry defects (horizontal overflow, clipped/overlapping controls)."""
        try:
            anomalies = await self.page.evaluate(
                """() => {
                    const out = [];
                    const vw = window.innerWidth || 0;
                    const vh = window.innerHeight || 0;
                    if (!vw || !vh) return out;

                    // 1. Horizontal page overflow (the #1 responsive layout break)
                    const sw = Math.max(
                        document.documentElement ? document.documentElement.scrollWidth : 0,
                        document.body ? document.body.scrollWidth : 0
                    );
                    const overflow = Math.round(sw - vw);
                    if (overflow > 8) {
                        const offenders = [];
                        for (const el of document.querySelectorAll('body *')) {
                            if (offenders.length >= 2) break;
                            const r = el.getBoundingClientRect();
                            if (!r || r.width < 20 || r.height < 10) continue;
                            if (r.right <= vw + 8) continue;
                            const st = window.getComputedStyle(el);
                            if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') continue;
                            // Skip elements nested inside an intentionally horizontally scrollable container
                            let cur = el.parentElement;
                            let inScrollContainer = false;
                            while (cur && cur !== document.body) {
                                const ox = window.getComputedStyle(cur).overflowX;
                                if (ox === 'auto' || ox === 'scroll' || ox === 'hidden') {
                                    inScrollContainer = true;
                                    break;
                                }
                                cur = cur.parentElement;
                            }
                            if (inScrollContainer) continue;
                            const tag = el.tagName.toLowerCase();
                            const cls = typeof el.className === 'string'
                                ? el.className.trim().split(/\\s+/).slice(0, 2).join('.')
                                : '';
                            offenders.push(`${tag}${cls ? '.' + cls : ''} (right=${Math.round(r.right)}px)`);
                        }
                        const detail = offenders.length ? ` [offenders: ${offenders.join(', ')}]` : '';
                        out.push(`Horizontal page overflow at ${vw}x${vh}: scrollWidth=${sw}px exceeds viewport by +${overflow}px${detail}`);
                    }

                    // 2. Clipped off-screen or severely overlapping visible interactive controls
                    const sel = 'a[href], button, input:not([type="hidden"]), select, [role="button"]';
                    const boxes = [];
                    for (const el of document.querySelectorAll(sel)) {
                        if (boxes.length >= 60) break;
                        const r = el.getBoundingClientRect();
                        if (!r || r.width < 12 || r.height < 12) continue;
                        if (r.bottom <= 0 || r.top >= vh) continue;
                        const st = window.getComputedStyle(el);
                        if (st.display === 'none' || st.visibility === 'hidden' || st.opacity === '0') continue;
                        const label = (
                            el.getAttribute('aria-label') ||
                            (el.innerText || '').replace(/\\s+/g, ' ').trim() ||
                            el.getAttribute('placeholder') ||
                            el.tagName.toLowerCase()
                        ).slice(0, 32);
                        boxes.push({ el, r, label, z: st.zIndex });
                    }

                    const clipped = [];
                    for (const b of boxes) {
                        if (clipped.length >= 3) break;
                        if (b.r.right > vw + 8 || b.r.left < -8) {
                            let cur = b.el.parentElement;
                            let clippedByScroll = false;
                            while (cur && cur !== document.body) {
                                const ox = window.getComputedStyle(cur).overflowX;
                                if (ox === 'auto' || ox === 'scroll' || ox === 'hidden') {
                                    clippedByScroll = true;
                                    break;
                                }
                                cur = cur.parentElement;
                            }
                            if (!clippedByScroll) {
                                clipped.push(`"${b.label}" (x=${Math.round(b.r.left)}..${Math.round(b.r.right)}px)`);
                            }
                        }
                    }
                    if (clipped.length) {
                        out.push(`Interactive controls clipped outside ${vw}px viewport: ${clipped.join(', ')}`);
                    }

                    const overlaps = [];
                    for (let i = 0; i < boxes.length && overlaps.length < 2; i++) {
                        for (let j = i + 1; j < boxes.length && overlaps.length < 2; j++) {
                            const a = boxes[i];
                            const b = boxes[j];
                            if (a.el.contains(b.el) || b.el.contains(a.el)) continue;
                            if (a.z !== b.z) continue;
                            const ix = Math.min(a.r.right, b.r.right) - Math.max(a.r.left, b.r.left);
                            const iy = Math.min(a.r.bottom, b.r.bottom) - Math.max(a.r.top, b.r.top);
                            if (ix < 12 || iy < 12) continue;
                            const interArea = ix * iy;
                            const minArea = Math.min(a.r.width * a.r.height, b.r.width * b.r.height);
                            if (minArea > 0 && interArea / minArea > 0.45) {
                                overlaps.push(`"${a.label}" overlaps "${b.label}"`);
                            }
                        }
                    }
                    if (overlaps.length) {
                        out.push(`Overlapping interactive controls at ${vw}x${vh}: ${overlaps.join('; ')}`);
                    }

                    return out;
                }"""
            )
            if isinstance(anomalies, list):
                return [str(item) for item in anomalies if item]
        except PlaywrightError:
            pass
        return []

    async def observe(self, *, include_screenshot: bool = False) -> BrowserObservation:
        aria = await self.get_aria_snapshot()
        try:
            title = await self.page.title()
        except PlaywrightError:
            title = ""
        vp = self.page.viewport_size or {"width": self.viewport_width, "height": self.viewport_height}
        vp_str = f"{vp.get('width', self.viewport_width)}x{vp.get('height', self.viewport_height)}"
        layout_anomalies = await self._collect_layout_anomalies()
        console_errors, http_errors = await self.drain_errors()
        shot = await self.screenshot_b64() if include_screenshot else None
        return BrowserObservation(
            url=self.page.url,
            title=title,
            aria_snapshot=aria,
            viewport=vp_str,
            console_errors=console_errors,
            http_errors=http_errors,
            layout_anomalies=layout_anomalies,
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

        # Drain any stale errors/network telemetry before performing this action
        url_before = self.page.url
        await self.drain_step_telemetry()

        if norm_action == "done":
            shot = await self.screenshot_b64() if include_screenshot else None
            return ActionResult(
                ok=True,
                action="done",
                target="",
                value=None,
                url_before=url_before,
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
                url_before = self.page.url
                await locator.click(timeout=self.action_timeout_ms)
                await self._settle()
                # Allow SPA client-side routers (Next.js/React Router) a brief window to finish URL transitions
                if (role or "").strip().lower() in ("link", "") and self.page.url == url_before:
                    try:
                        await self.page.wait_for_url(lambda u: u != url_before, timeout=400)
                        await self._settle(networkidle_timeout_ms=1000, extra_sleep=0.15)
                    except PlaywrightTimeoutError:
                        pass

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

            elif norm_action == "scroll":
                direction = (value or "down").strip().lower()
                target_desc = f"scroll:{direction}"
                if direction == "up":
                    await self.page.evaluate("() => window.scrollBy(0, -Math.round(window.innerHeight * 0.8))")
                elif direction == "top":
                    await self.page.evaluate("() => window.scrollTo(0, 0)")
                elif direction == "bottom":
                    await self.page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
                else:
                    await self.page.evaluate("() => window.scrollBy(0, Math.round(window.innerHeight * 0.8))")
                await self._settle(networkidle_timeout_ms=800, extra_sleep=0.3)

            elif norm_action == "resize":
                width, height = parse_viewport_size(value)
                target_desc = f"viewport:{width}x{height}"
                self.viewport_width = width
                self.viewport_height = height
                await self.page.set_viewport_size({"width": width, "height": height})
                await self._settle(networkidle_timeout_ms=800, extra_sleep=0.35)

            else:
                raise ValueError(f"Unsupported browser action: {action!r}")

        except Exception as exc:
            error_msg = summarize_action_error(str(exc))

        console_errors, http_errors, network_events = await self.drain_step_telemetry()
        layout_anomalies = (
            await self._collect_layout_anomalies()
            if norm_action == "resize" and error_msg is None
            else []
        )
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
            url_before=url_before,
            url_after=self.page.url,
            error=error_msg,
            console_errors=console_errors,
            http_errors=http_errors,
            network_events=network_events,
            layout_anomalies=layout_anomalies,
            screenshot_b64=shot,
        )
