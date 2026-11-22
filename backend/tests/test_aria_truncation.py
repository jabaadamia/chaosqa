from __future__ import annotations

from backend.app.browser.driver import ARIA_MAX_CHARS, truncate_aria_snapshot


def test_short_aria_snapshot_passes_through_cleaned() -> None:
    raw = (
        "- banner:\n"
        "  - heading \"Tbilisi Brew & Gear\" [level=1]   \n\n"
        "  - button \"Checkout\"\n"
    )
    cleaned = truncate_aria_snapshot(raw)
    assert cleaned == (
        '- banner:\n'
        '  - heading "Tbilisi Brew & Gear" [level=1]\n'
        '  - button "Checkout"'
    )
    assert len(cleaned) <= ARIA_MAX_CHARS


def test_aria_snapshot_capped_at_4000_chars() -> None:
    lines = [f'  - listitem "Product item number {i} with description"' for i in range(400)]
    raw = "- list:\n" + "\n".join(lines)
    assert len(raw) > ARIA_MAX_CHARS

    truncated = truncate_aria_snapshot(raw)
    assert len(truncated) <= ARIA_MAX_CHARS
    assert truncated.endswith("[aria_snapshot truncated]")


def test_aria_snapshot_strips_blank_lines_and_data_uris() -> None:
    fake_b64 = "A" * 200
    raw = f'\n\n- img "logo" [url=data:image/png;base64,{fake_b64}]\n\n  - button "Apply Promo"\n\n'
    cleaned = truncate_aria_snapshot(raw)
    assert fake_b64 not in cleaned
    assert "data:<omitted>" in cleaned
    assert "\n\n" not in cleaned
    assert 'button "Apply Promo"' in cleaned


def test_aria_snapshot_handles_tiny_and_zero_limits() -> None:
    assert truncate_aria_snapshot("- button \"OK\"", max_chars=0) == ""
    tiny = truncate_aria_snapshot("- button \"Checkout Now\"", max_chars=10)
    assert len(tiny) == 10
