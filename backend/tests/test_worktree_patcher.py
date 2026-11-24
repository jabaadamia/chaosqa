from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from backend.app.agent.worktree import (
    apply_search_replace_edits,
    cleanup_sqlite_files,
    collect_relevant_files,
    create_worktree,
    find_free_port,
    remove_worktree,
    reset_worktree,
    run_repo_pytest,
    start_worktree_server,
    stop_server_process,
    wait_for_server_health,
)
from backend.app.browser.runner import run_repro_script
from backend.app.main import BUNDLED_DEMO_TARGET_DIR, init_demo_target_repo

BUG_A_SEARCH = """        promo_map = {row["code"]: int(row["discount_percent"]) for row in rows}
        discount_percent = promo_map[normalized]"""

BUG_A_REPLACE = """        promo_map = {row["code"]: int(row["discount_percent"]) for row in rows}
        if not normalized or normalized not in promo_map:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or unknown promo code",
            )
        discount_percent = promo_map[normalized]"""

BUG_A_REPRO_SCRIPT = """
import os
from playwright.sync_api import sync_playwright

BASE_URL = os.environ.get("TARGET_URL", "http://127.0.0.1:8081")

def test_repro_unknown_promo_code_500():
    server_errors = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context()
            page = context.new_page()
            page.on(
                "response",
                lambda r: server_errors.append((r.status, r.url)) if r.status >= 500 else None,
            )
            page.goto(BASE_URL, wait_until="domcontentloaded")
            page.get_by_label("Promo code").fill("INVALIDCODE")
            with page.expect_response(lambda r: "/api/cart/apply-promo" in r.url):
                page.get_by_role("button", name="Apply Promo").click()
            assert not server_errors, f"Unexpected HTTP 5xx server error: {server_errors}"
        finally:
            browser.close()
"""


def test_collect_relevant_files_prioritizes_matching_source(tmp_path: Path) -> None:
    repo_dir = init_demo_target_repo(BUNDLED_DEMO_TARGET_DIR, tmp_path / "repo")
    files = collect_relevant_files(
        repo_dir,
        hint_text="HTTP 500 server error on POST /api/cart/apply-promo",
        max_files=3,
    )
    assert "app.py" in files
    assert list(files.keys())[0] == "app.py"


def test_apply_edits_rejects_path_traversal_and_missing_search(tmp_path: Path) -> None:
    repo_dir = init_demo_target_repo(BUNDLED_DEMO_TARGET_DIR, tmp_path / "repo")
    wt_dir = create_worktree(repo_dir, tmp_path / "wt_err")
    try:
        with pytest.raises(ValueError, match="escapes worktree"):
            apply_search_replace_edits(
                wt_dir,
                [{"path": "../outside.py", "search": "a", "replace": "b"}],
            )

        with pytest.raises(ValueError, match="Search block not found"):
            apply_search_replace_edits(
                wt_dir,
                [{"path": "app.py", "search": "NON_EXISTENT_LINE_12345", "replace": "x"}],
            )
    finally:
        remove_worktree(repo_dir, wt_dir)
    assert not wt_dir.exists()


async def test_worktree_patch_red_to_green_and_clean_teardown(tmp_path: Path) -> None:
    """Apply Bug A patch in isolated git worktree, verify RED->GREEN + existing pytest + clean teardown."""
    repo_dir = init_demo_target_repo(BUNDLED_DEMO_TARGET_DIR, tmp_path / "repo")
    wt_dir = create_worktree(repo_dir, tmp_path / "wt_bug_a")
    db_path = tmp_path / "wt_bug_a.db"
    proc = None

    try:
        # 1. Verify reset_worktree clears bad edits cleanly
        diff = apply_search_replace_edits(
            wt_dir,
            [{"path": "app.py", "search": BUG_A_SEARCH, "replace": BUG_A_REPLACE}],
        )
        assert "Invalid or unknown promo code" in diff
        reset_worktree(wt_dir)
        clean_diff = subprocess.run(
            ["git", "diff"], cwd=str(wt_dir), check=True, capture_output=True, text=True
        ).stdout
        assert clean_diff == ""

        # 2. Re-apply valid Bug A fix
        diff = apply_search_replace_edits(
            wt_dir,
            [{"path": "app.py", "search": BUG_A_SEARCH, "replace": BUG_A_REPLACE}],
        )
        assert "+        if not normalized or normalized not in promo_map:" in diff

        # 3. Boot patched worktree on ephemeral port with isolated SQLite DB
        port = find_free_port()
        proc = start_worktree_server(wt_dir, port, db_path)
        healthy, msg = await wait_for_server_health(port, proc=proc, timeout_seconds=10.0)
        assert healthy, msg

        # 4. Exact Playwright repro script must now pass (GREEN)
        repro_outcome = await run_repro_script(
            BUG_A_REPRO_SCRIPT,
            f"http://127.0.0.1:{port}",
            timeout_seconds=25.0,
            reset_if_demo_target=False,
        )
        assert repro_outcome.classification == "passed_no_bug", repro_outcome.combined_output

        # 5. Existing demo_target pytest suite must stay 100% GREEN
        pytest_ok, pytest_out = await run_repo_pytest(wt_dir, timeout_seconds=30.0)
        assert pytest_ok, pytest_out
    finally:
        stop_server_process(proc)
        cleanup_sqlite_files(db_path)
        remove_worktree(repo_dir, wt_dir)

    # 6. Assert zero leftover worktree, DB files, orphan process, or dirty baseline repo
    assert proc is not None and proc.poll() is not None
    assert not wt_dir.exists()
    assert not db_path.exists()
    repo_status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert repo_status == ""


def test_collect_relevant_files_includes_full_app_js_and_marks_truncation() -> None:
    files = collect_relevant_files(
        BUNDLED_DEMO_TARGET_DIR,
        hint_text="Duplicate orders on rapid double-click of Place Order in static/app.js",
    )
    assert "static/app.js" in files
    assert "placeOrderBtn.addEventListener" in files["static/app.js"]
    assert "[TRUNCATED" not in files["static/app.js"]

    truncated = collect_relevant_files(
        BUNDLED_DEMO_TARGET_DIR,
        hint_text="static/app.js",
        max_chars_per_file=500,
    )
    assert "static/app.js" in truncated
    assert "[TRUNCATED after 500 chars;" in truncated["static/app.js"]
