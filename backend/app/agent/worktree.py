from __future__ import annotations

import asyncio
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import time

import httpx

_IGNORED_DIRS: frozenset[str] = frozenset(
    {".git", "__pycache__", ".pytest_cache", "node_modules", ".venv", "venv", "tests"}
)
_ALLOWED_EXTENSIONS: frozenset[str] = frozenset({".py", ".js", ".html", ".css", ".ts", ".jsx", ".tsx"})
_TOKEN_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_/-]{2,}")


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def list_repo_files(repo_path: Path) -> list[str]:
    """Return sorted relative paths of editable source files in repo_path."""
    results: list[str] = []
    root = repo_path.resolve()
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in _IGNORED_DIRS for part in rel.parts):
            continue
        if path.suffix.lower() not in _ALLOWED_EXTENSIONS:
            continue
        results.append(rel.as_posix())
    return sorted(results)


def collect_relevant_files(
    repo_path: Path,
    *,
    hint_text: str,
    max_files: int = 4,
    max_chars_per_file: int = 30000,
) -> dict[str, str]:
    """Select the most relevant backend/frontend source files using route/error keyword matching."""
    root = repo_path.resolve()
    rel_paths = list_repo_files(root)
    hint_lower = hint_text.lower()
    hint_tokens = {
        tok.lower()
        for tok in _TOKEN_RE.findall(hint_text)
        if len(tok) >= 3 and tok.lower() not in {"http", "https", "127", "localhost", "error", "status"}
    }

    scored: list[tuple[int, str, str]] = []
    for rel in rel_paths:
        full_path = root / rel
        try:
            content = full_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

        score = 0
        rel_lower = rel.lower()
        content_lower = content.lower()

        if rel_lower in hint_lower or Path(rel).name.lower() in hint_lower:
            score += 20
        if rel_lower.endswith(".py") and ("http 500" in hint_lower or "/api/" in hint_lower):
            score += 10
        if rel_lower.endswith(".js") and ("typeerror" in hint_lower or "console" in hint_lower):
            score += 10
        for token in hint_tokens:
            if token in rel_lower:
                score += 5
            elif token in content_lower:
                score += 2

        if len(content) > max_chars_per_file:
            omitted = len(content) - max_chars_per_file
            snippet = (
                content[:max_chars_per_file]
                + f"\n... [TRUNCATED after {max_chars_per_file} chars; {omitted} chars omitted]"
            )
        else:
            snippet = content

        scored.append((score, rel, snippet))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return {rel: content for _, rel, content in scored[:max_files]}


def create_worktree(repo_path: Path, worktree_path: Path) -> Path:
    """Create an isolated detached-HEAD git worktree at worktree_path."""
    repo = repo_path.resolve()
    if not (repo / ".git").exists():
        raise ValueError(f"Repository at {repo} is not a git repository")

    if worktree_path.exists():
        remove_worktree(repo, worktree_path)

    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(worktree_path), "HEAD"],
        cwd=str(repo),
        check=True,
        capture_output=True,
        text=True,
    )
    return worktree_path


def reset_worktree(worktree_path: Path) -> None:
    """Reset all tracked/untracked modifications inside an existing worktree."""
    subprocess.run(
        ["git", "checkout", "--", "."],
        cwd=str(worktree_path),
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "clean", "-fd"],
        cwd=str(worktree_path),
        check=True,
        capture_output=True,
        text=True,
    )


def remove_worktree(repo_path: Path | None, worktree_path: Path | None) -> None:
    """Force-remove a git worktree and prune git metadata cleanly."""
    if worktree_path is None:
        return

    if repo_path is not None and (repo_path / ".git").exists():
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(worktree_path)],
            cwd=str(repo_path),
            check=False,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "worktree", "prune"],
            cwd=str(repo_path),
            check=False,
            capture_output=True,
            text=True,
        )

    if worktree_path.exists():
        shutil.rmtree(worktree_path, ignore_errors=True)


def apply_search_replace_edits(
    worktree_path: Path,
    edits: list[dict[str, str]],
) -> str:
    """Apply exact search-and-replace edit blocks inside worktree_path and return unified git diff."""
    if not edits:
        raise ValueError("No edits provided by fixer")

    root = worktree_path.resolve()
    for idx, edit in enumerate(edits):
        rel_path = str(edit.get("path") or "").strip()
        search = edit.get("search")
        replace = edit.get("replace")
        if not rel_path or not isinstance(search, str) or not search or not isinstance(replace, str):
            raise ValueError(f"Edit #{idx + 1} must include non-empty 'path', 'search', and string 'replace'")

        target = (root / rel_path).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Edit path escapes worktree root: {rel_path}") from exc

        if not target.is_file():
            raise ValueError(f"Target file does not exist in worktree: {rel_path}")

        original = target.read_text(encoding="utf-8")
        if search not in original:
            raise ValueError(
                f"Search block not found in {rel_path}. Ensure exact whitespace and indentation match."
            )

        updated = original.replace(search, replace, 1)
        target.write_text(updated, encoding="utf-8")

    diff_proc = subprocess.run(
        ["git", "diff"],
        cwd=str(root),
        check=True,
        capture_output=True,
        text=True,
    )
    diff = diff_proc.stdout.strip()
    if not diff:
        raise ValueError("Applied edits produced an empty git diff")
    return diff + "\n"


def start_worktree_server(
    worktree_path: Path,
    port: int,
    db_path: Path,
) -> subprocess.Popen[bytes]:
    """Boot the patched app from worktree_path on an ephemeral localhost port with isolated SQLite DB."""
    env = {
        **os.environ,
        "DEMO_TARGET_DB_PATH": str(db_path),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(worktree_path),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


async def wait_for_server_health(
    port: int,
    *,
    proc: subprocess.Popen[bytes] | None = None,
    timeout_seconds: float = 10.0,
) -> tuple[bool, str]:
    """Poll http://127.0.0.1:<port>/health until 200 OK or timeout/early exit."""
    url = f"http://127.0.0.1:{port}/health"
    deadline = time.monotonic() + timeout_seconds
    async with httpx.AsyncClient(timeout=1.5) as client:
        while time.monotonic() < deadline:
            if proc is not None and proc.poll() is not None:
                stderr_out = ""
                if proc.stderr is not None:
                    try:
                        stderr_out = proc.stderr.read().decode("utf-8", errors="replace")[-1000:]
                    except Exception:
                        pass
                return False, f"Patched server exited early (code={proc.returncode}): {stderr_out}"
            try:
                res = await client.get(url)
                if res.status_code == 200:
                    return True, "ok"
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
    return False, f"Patched server failed to respond on {url} within {timeout_seconds:.1f}s"


def stop_server_process(proc: subprocess.Popen[bytes] | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def cleanup_sqlite_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.exists():
            try:
                candidate.unlink()
            except OSError:
                pass


async def run_repo_pytest(
    worktree_path: Path,
    *,
    timeout_seconds: float = 30.0,
) -> tuple[bool, str]:
    """Run the target repository's existing pytest suite inside worktree_path."""
    tests_dir = worktree_path / "tests"
    if not tests_dir.exists():
        return True, "No existing tests/ directory found; skipped."

    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "pytest",
        "tests",
        "--tb=short",
        "-q",
        "--no-header",
        "-o",
        "addopts=",
        cwd=str(worktree_path),
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        proc.kill()
        try:
            await asyncio.wait_for(proc.communicate(), timeout=5.0)
        except Exception:
            pass
        return False, f"Existing pytest suite timed out after {timeout_seconds:.1f}s"

    stdout = stdout_b.decode("utf-8", errors="replace")
    stderr = stderr_b.decode("utf-8", errors="replace")
    combined = (stdout + ("\n" + stderr if stderr else "")).strip()
    return proc.returncode == 0, combined
