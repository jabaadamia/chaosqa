from __future__ import annotations

from backend.app.agent.nodes.explorer import _finding_signatures
from backend.app.browser.driver import BrowserDriver, detect_bot_challenge, format_navigation_error
from backend.app.browser.runner import classify_pytest_result


def test_detect_bot_challenge_catches_cloudflare_and_captcha_interstitials() -> None:
    msg = detect_bot_challenge(
        title="Just a moment...",
        aria_snapshot="- heading 'Checking if the site connection is secure'",
    )
    assert msg is not None
    assert "anti-bot" in msg.lower()

    msg2 = detect_bot_challenge(
        title="Security",
        aria_snapshot="- paragraph: Please verify you are human to continue.",
    )
    assert msg2 is not None

    msg3 = detect_bot_challenge(
        title="Access Denied",
        aria_snapshot="- heading 'Access Denied'\n- paragraph: Reference #18.abc",
        http_errors=[{"status": 403, "url": "https://example.com"}],
    )
    assert msg3 is not None
    assert "403" in msg3


def test_detect_bot_challenge_ignores_normal_pages() -> None:
    assert (
        detect_bot_challenge(
            title="Tbilisi Brew & Gear — Specialty Coffee & Georgian Tea",
            aria_snapshot="- heading 'Small-batch roasts'\n- button 'Add to Cart'\n- button 'Checkout'",
        )
        is None
    )

    # Long normal article that happens to mention "cloudflare ray id" or "verify you are human"
    long_article = "- article: " + ("normal blog post content " * 80) + " cloudflare ray id"
    assert (
        detect_bot_challenge(
            title="Debugging Cloudflare Ray IDs in Production",
            aria_snapshot=long_article,
        )
        is None
    )


def test_format_navigation_error_produces_actionable_messages() -> None:
    assert "DNS lookup failed" in format_navigation_error(
        "https://no-such-domain.invalid",
        RuntimeError("Page.goto: net::ERR_NAME_NOT_RESOLVED at https://no-such-domain.invalid"),
    )
    assert "refused connection" in format_navigation_error(
        "http://127.0.0.1:9999",
        RuntimeError("Page.goto: net::ERR_CONNECTION_REFUSED at http://127.0.0.1:9999"),
    )
    assert "timed out" in format_navigation_error(
        "https://slow.example.com",
        RuntimeError("Page.goto: Timeout 15000ms exceeded."),
    )
    assert "TLS/SSL" in format_navigation_error(
        "https://self-signed.example.com",
        RuntimeError("Page.goto: net::ERR_CERT_AUTHORITY_INVALID"),
    )


def test_finding_signatures_suppresses_verified_and_repeatedly_discarded() -> None:
    def _mk(fid: str, status: str, title: str = "Duplicate order") -> dict:
        return {
            "id": fid,
            "title": title,
            "severity": "medium",
            "category": "logic_bug",
            "summary": "",
            "evidence": {"signature": f"logic_bug:{title.lower()}"},
            "repro_script": None,
            "repro_output": None,
            "status": status,
            "patch_diff": None,
            "verify_output": None,
        }

    # Single discard still allows one recovery attempt
    assert "logic_bug:duplicate order" not in _finding_signatures([_mk("f1", "discarded")])
    # Two discards suppress infinite re-flag loops
    assert "logic_bug:duplicate order" in _finding_signatures(
        [_mk("f1", "discarded"), _mk("f2", "discarded")]
    )
    # Verified finding is always suppressed
    assert "logic_bug:duplicate order" in _finding_signatures([_mk("f1", "repro_verified")])


def test_classify_pytest_result_catches_playwright_api_errors_as_script_error() -> None:
    assert (
        classify_pytest_result(
            1,
            "E   AttributeError: 'Page' object has no attribute 'wait_for_response'",
        )
        == "script_error"
    )
    assert (
        classify_pytest_result(
            1,
            "E   playwright._impl._errors.Error: Unsupported token '@' while parsing css selector",
        )
        == "script_error"
    )
    assert (
        classify_pytest_result(
            1,
            "E   AssertionError: Duplicate orders found: [('28.00 ₾', '03:25 PM')]",
        )
        == "repro_verified"
    )


async def test_resolve_locator_does_not_hijack_unrelated_sole_visible_input() -> None:
    class _FakeLoc:
        def __init__(self, values: list[str] | None = None) -> None:
            self._values = values or []

        async def count(self) -> int:
            return len(self._values)

        def nth(self, idx: int) -> _FakeLoc:
            return _FakeLoc([self._values[idx]])

        @property
        def first(self) -> _FakeLoc:
            return self.nth(0)

        async def is_visible(self) -> bool:
            return bool(self._values)

        async def input_value(self, timeout: int = 500) -> str:
            return self._values[0]

    class _FakePage:
        def __init__(self, textbox_values: list[str]) -> None:
            self._textbox_values = textbox_values

        def get_by_role(self, role: str, *, name: str | None = None, exact: bool = False) -> _FakeLoc:
            if role == "textbox" and name is None:
                return _FakeLoc(self._textbox_values)
            return _FakeLoc([])

        def get_by_label(self, name: str, *, exact: bool = False) -> _FakeLoc:
            return _FakeLoc([])

        def get_by_placeholder(self, name: str, *, exact: bool = False) -> _FakeLoc:
            return _FakeLoc([])

        def get_by_text(self, name: str, *, exact: bool = False) -> _FakeLoc:
            return _FakeLoc([])

    # Missing spinbutton must NOT fall back to an unrelated visible Promo code textbox
    driver = BrowserDriver()
    driver._page = _FakePage(textbox_values=[""])  # type: ignore[assignment]
    loc = await driver._resolve_locator(
        action="fill",
        role="spinbutton",
        name="Quantity for Saperavi Espresso Roast",
    )
    assert loc is None

    # Unlabeled input whose current value matches `name` still resolves cleanly
    driver._page = _FakePage(textbox_values=["!@#$%"])  # type: ignore[assignment]
    matched = await driver._resolve_locator(action="fill", role="textbox", name="!@#$%")
    assert matched is not None
    assert await matched.input_value() == "!@#$%"
