from __future__ import annotations

from backend.app.browser.driver import (
    ARIA_MAX_CHARS,
    compose_smart_aria_snapshot,
    truncate_aria_snapshot,
)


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


def test_compose_smart_aria_snapshot_prioritizes_dialog_viewport_and_main() -> None:
    mega_nav = "\n".join(f'- link "Category Navigation Item {i}"' for i in range(250))
    main_products = "\n".join(
        f'- article "Organic Apple Pack {i}"\n  - button "Add Pack {i}"' for i in range(40)
    )
    dialog = '- dialog:\n  - button "Close Promo Banner"'
    viewport = '- button "Close Promo Banner"\n- button "Add Pack 0"\n- searchbox "Search products"'

    composed = compose_smart_aria_snapshot(
        body_snapshot=mega_nav + "\n" + main_products,
        main_snapshot=main_products,
        dialog_snapshot=dialog,
        viewport_summary=viewport,
        scroll_y=0,
        scroll_height=2400,
        viewport_height=800,
        max_chars=ARIA_MAX_CHARS,
    )
    assert len(composed) <= ARIA_MAX_CHARS
    assert "Close Promo Banner" in composed
    assert "Search products" in composed
    assert "Add Pack 0" in composed
    # Dialog should appear before top-of-body mega-nav
    assert composed.index("Close Promo Banner") < composed.index("Category Navigation Item 0")


def test_compose_smart_aria_snapshot_scroll_reveals_lower_main_content() -> None:
    mega_nav = "\n".join(f'- link "Nav Item {i}"' for i in range(200))
    main_products = "\n".join(f'- button "Product Button {i:03d}"' for i in range(180))

    scrolled = compose_smart_aria_snapshot(
        body_snapshot=mega_nav + "\n" + main_products,
        main_snapshot=main_products,
        viewport_summary='- button "Product Button 150"',
        scroll_y=1400,
        scroll_height=2400,
        viewport_height=800,
        max_chars=ARIA_MAX_CHARS,
    )
    assert len(scrolled) <= ARIA_MAX_CHARS
    assert "scrolled past earlier content" in scrolled
    assert "Product Button 150" in scrolled
