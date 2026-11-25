from __future__ import annotations

from backend.app.agent.nodes.explorer import (
    _build_explorer_user_prompt,
    _collect_baseline_error_signatures,
    _detect_severe_post_action_bug,
    _exclude_baseline_errors,
    _finding_signatures,
    _should_auto_flag_load_bug,
)
from backend.app.agent.nodes.reproducer import _validate_repro_script
from backend.app.agent.state import ActionRecord, initial_agent_state
from backend.app.browser.driver import (
    BrowserDriver,
    compute_aria_diff,
    detect_bot_challenge,
    extract_source_url_from_error,
    format_navigation_error,
    format_observed_diff,
    is_same_site_url,
    parse_viewport_size,
    summarize_action_error,
)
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


def test_is_same_site_url_and_source_url_extraction() -> None:
    assert is_same_site_url("https://www.kiu.edu.ge/js/app.js", "https://kiu.edu.ge/") is True
    assert is_same_site_url("https://api.2nabiji.ge/api/auth/me", "https://2nabiji.ge/ge") is True
    assert is_same_site_url("http://127.0.0.1:8081/api/cart", "http://localhost:8081/") is True
    assert is_same_site_url("https://www.googletagmanager.com/gtm.js", "https://www.kiu.edu.ge/") is False
    assert is_same_site_url("https://connect.facebook.net/en_US/fbevents.js", "https://2nabiji.ge/ge") is False
    assert is_same_site_url("/relative/script.js", "https://2nabiji.ge/ge") is True

    assert (
        extract_source_url_from_error(
            "TypeError: Cannot read properties of null (https://www.kiu.edu.ge/assets/main.js:42:5)"
        )
        == "https://www.kiu.edu.ge/assets/main.js:42:5"
    )


def test_summarize_action_error_condenses_overlay_intercept_and_call_logs() -> None:
    raw_overlay = (
        "Locator.click: Timeout 5000ms exceeded.\n"
        "Call log:\n"
        "  - waiting for get_by_role(\"link\", name=\"Fruits\").first\n"
        "  - attempting click action\n"
        "    9 x waiting for element to be visible, enabled and stable\n"
        "      - <div class=\"MobileBanner_mobileBannerBackdrop__DquQ0\"></div> from "
        "<div class=\"MobileBanner_mobileBanner__0mVjV\">...</div> subtree intercepts pointer events\n"
    )
    summary = summarize_action_error(raw_overlay)
    assert len(summary) < 220
    assert "MobileBanner_mobileBannerBackdrop__DquQ0" in summary
    assert "dismiss" in summary.lower()


def test_detect_severe_post_action_bug_filters_third_party_and_dedupes_stack_urls() -> None:
    # Third-party 500 and third-party pageerror must be ignored
    ignored = _detect_severe_post_action_bug(
        action_desc="navigate https://2nabiji.ge/ge",
        console_errors=["TypeError: fbq is not defined (https://connect.facebook.net/fbevents.js:12)"],
        http_errors=[{"status": 500, "method": "GET", "url": "https://analytics.thirdparty.io/ping"}],
        existing_signatures=set(),
        target_url="https://2nabiji.ge/ge",
    )
    assert ignored is None

    # First-party 500 is caught
    caught_500 = _detect_severe_post_action_bug(
        action_desc="navigate https://2nabiji.ge/ge",
        console_errors=[],
        http_errors=[
            {
                "status": 500,
                "method": "GET",
                "url": "https://2nabiji.ge/api/auth/me",
                "body_snippet": "The user does not have a valid session.",
            }
        ],
        existing_signatures=set(),
        target_url="https://2nabiji.ge/ge",
    )
    assert caught_500 is not None
    assert caught_500["category"] == "http_500"

    # First-party pageerror signature strips appended script URL so repeated page loads dedupe cleanly
    caught_js = _detect_severe_post_action_bug(
        action_desc="navigate https://www.kiu.edu.ge/",
        console_errors=[
            "TypeError: Cannot read properties of null (reading 'setAttribute') (https://www.kiu.edu.ge/js/main.js:88)"
        ],
        http_errors=[],
        existing_signatures=set(),
        target_url="https://www.kiu.edu.ge/",
    )
    assert caught_js is not None
    assert caught_js["signature"] == "console_error:typeerror: cannot read properties of null (reading 'setattribute')"
    deduped = _detect_severe_post_action_bug(
        action_desc="click link:geo",
        console_errors=[
            "TypeError: Cannot read properties of null (reading 'setAttribute') (https://www.kiu.edu.ge/geo/js/other.js:9)"
        ],
        http_errors=[],
        existing_signatures={caught_js["signature"]},
        target_url="https://www.kiu.edu.ge/",
    )
    assert deduped is None


def test_should_auto_flag_load_bug_respects_whitebox_goal_focus() -> None:
    bb_state = initial_agent_state(
        run_id="r1",
        target_url="https://example.com",
        mode="blackbox",
        goal="Test cart checkout",
    )
    assert _should_auto_flag_load_bug(bb_state) is True

    wb_narrow = initial_agent_state(
        run_id="r2",
        target_url="http://127.0.0.1:8081",
        mode="whitebox",
        goal="Set negative cart quantity and verify total",
    )
    assert _should_auto_flag_load_bug(wb_narrow) is False

    wb_console_goal = initial_agent_state(
        run_id="r3",
        target_url="http://127.0.0.1:8081",
        mode="whitebox",
        goal="Check page load for uncaught console errors",
    )
    assert _should_auto_flag_load_bug(wb_console_goal) is True


def test_compute_aria_diff_and_format_observed_diff() -> None:
    before = '# Scroll Position: y=0px / 1000px (0%)\n- link "geo"\n- heading "მთავარი"'
    after_same = '# Scroll Position: y=0px / 1000px (0%)\n- link "geo"\n- heading "მთავარი"'
    no_change = compute_aria_diff(before, after_same)
    assert no_change["changed"] is False
    assert no_change["added_count"] == 0
    assert no_change["removed_count"] == 0

    dead_btn_summary = format_observed_diff(
        url_before="https://shop.example.com/cart",
        url_after="https://shop.example.com/cart",
        aria_diff=no_change,
        network_events=[{"method": "POST", "url": "https://analytics.google.com/g/collect", "status": 204}],
        target_url="https://shop.example.com",
    )
    assert "URL unchanged" in dead_btn_summary
    assert "Same-site network: 0 requests" in dead_btn_summary
    assert "NO VISIBLE CHANGE" in dead_btn_summary

    after_nav = '- link "geo"\n- heading "Home"'
    nav_diff = compute_aria_diff(before, after_nav)
    assert nav_diff["changed"] is True
    assert nav_diff["added_count"] == 1
    assert nav_diff["removed_count"] == 1

    route_summary = format_observed_diff(
        url_before="https://www.kiu.edu.ge/geo",
        url_after="https://www.kiu.edu.ge/eng//geo",
        aria_diff=nav_diff,
        network_events=[{"method": "GET", "url": "https://www.kiu.edu.ge/eng//geo", "status": 200}],
        target_url="https://www.kiu.edu.ge/",
    )
    assert "https://www.kiu.edu.ge/geo -> https://www.kiu.edu.ge/eng//geo" in route_summary
    assert "GET /eng//geo -> 200" in route_summary
    assert '+1/-1 lines' in route_summary


def test_baseline_error_filtering_and_last_step_verification_prompt() -> None:
    baseline = _collect_baseline_error_signatures(
        console_errors=[
            "TypeError: Cannot read properties of null (reading 'setAttribute') (https://www.kiu.edu.ge/:914:45)",
            "TypeError: fbq failed (https://connect.facebook.net/fbevents.js:10)",
        ],
        http_errors=[
            {"status": 500, "method": "GET", "url": "https://www.kiu.edu.ge/api/ping"},
            {"status": 500, "method": "GET", "url": "https://tracker.thirdparty.io/hit"},
        ],
        target_url="https://www.kiu.edu.ge/",
    )
    assert len(baseline) == 2

    # Interactive step emits the same recurring baseline error PLUS one brand-new error
    new_console, new_http = _exclude_baseline_errors(
        console_errors=[
            "TypeError: Cannot read properties of null (reading 'setAttribute') (https://www.kiu.edu.ge/eng/about:691:45)",
            "ReferenceError: submitForm is not defined (https://www.kiu.edu.ge/eng/contact:12:4)",
        ],
        http_errors=[
            {"status": 500, "method": "GET", "url": "https://www.kiu.edu.ge/api/ping"},
            {"status": 500, "method": "POST", "url": "https://www.kiu.edu.ge/api/contact"},
        ],
        baseline_sigs=set(baseline),
    )
    assert len(new_console) == 1
    assert "submitForm is not defined" in new_console[0]
    assert len(new_http) == 1
    assert new_http[0]["url"].endswith("/api/contact")

    state = initial_agent_state(run_id="r4", target_url="https://www.kiu.edu.ge/")
    state["step_count"] = 2
    state["action_history"] = [
        ActionRecord(
            step=2,
            action="click",
            target="link:eng",
            value=None,
            url_after="https://www.kiu.edu.ge/eng//geo",
            error=None,
            console_errors=[],
            http_errors=[],
            thought="Switch language to English.",
            expected_outcome="Page switches cleanly to English at /eng",
            observed_diff="URL changed: https://www.kiu.edu.ge/geo -> https://www.kiu.edu.ge/eng//geo | Same-site network (1): GET /eng//geo -> 200",
        )
    ]
    prompt = _build_explorer_user_prompt(
        state=state,
        current_url="https://www.kiu.edu.ge/eng//geo",
        page_title="KIU",
        aria_snapshot='- link "geo"',
        pending_console_errors=[],
        pending_http_errors=[],
    )
    assert "Last Step Verification (Expectation vs. Actual" in prompt
    assert "Your Expected Outcome: Page switches cleanly to English at /eng" in prompt
    assert "/geo -> https://www.kiu.edu.ge/eng//geo" in prompt


def test_validate_repro_script_catches_broken_xpath_and_empty_expect_response() -> None:
    # Missing TARGET_URL
    err1 = _validate_repro_script("def test_repro():\n    pass\n")
    assert err1 is not None and "TARGET_URL" in err1

    # ARIA role name used as raw XPath or CSS tag in .locator(...)
    bad_xpath = (
        'BASE_URL = os.environ.get("TARGET_URL", "http://127.0.0.1:8081")\n'
        'total_def = total_term.locator("xpath=following-sibling::definition[1]")\n'
    )
    err2 = _validate_repro_script(bad_xpath)
    assert err2 is not None and "ARIA role name" in err2

    bad_css = (
        'BASE_URL = os.environ.get("TARGET_URL", "http://127.0.0.1:8081")\n'
        'total_defs = page.locator("definition")\n'
    )
    err2b = _validate_repro_script(bad_css)
    assert err2b is not None and "ARIA role name" in err2b

    # Empty `with page.expect_response(...): pass`
    bad_expect = (
        'BASE_URL = os.environ.get("TARGET_URL", "http://127.0.0.1:8081")\n'
        'btn.click()\n'
        'with page.expect_response(re.compile(r"/api/cart/items/5")) as resp_info:\n'
        '    pass\n'
    )
    err3 = _validate_repro_script(bad_expect)
    assert err3 is not None and "expect_response" in err3

    # Clean valid script passes
    good_script = (
        'BASE_URL = os.environ.get("TARGET_URL", "http://127.0.0.1:8081")\n'
        'with page.expect_response(re.compile(r"/api/cart/items")) as resp_info:\n'
        '    btn.click()\n'
        'assert int(spin.input_value()) <= 4\n'
    )
    assert _validate_repro_script(good_script) is None


def test_parse_viewport_size_and_layout_anomalies_in_diff() -> None:
    assert parse_viewport_size("mobile") == (390, 844)
    assert parse_viewport_size("tablet") == (768, 1024)
    assert parse_viewport_size("desktop") == (1280, 800)
    assert parse_viewport_size("375x812") == (375, 812)
    assert parse_viewport_size("100x200") == (320, 480)
    assert parse_viewport_size("invalid") == (390, 844)

    summary = format_observed_diff(
        url_before="https://www.kiu.edu.ge/",
        url_after="https://www.kiu.edu.ge/",
        layout_anomalies=[
            "Horizontal page overflow at 390x844: scrollWidth=640px exceeds viewport by +250px"
        ],
        target_url="https://www.kiu.edu.ge/",
    )
    assert "Layout anomalies:" in summary
    assert "+250px" in summary
