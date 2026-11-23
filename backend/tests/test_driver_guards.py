from __future__ import annotations

from backend.app.browser.driver import detect_bot_challenge, format_navigation_error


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
