from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Literal
from urllib.parse import urlparse

import httpx

ReproClassification = Literal["repro_verified", "passed_no_bug", "script_error", "timeout"]

_SCRIPT_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bSyntaxError\b"),
    re.compile(r"\bIndentationError\b"),
    re.compile(r"\bImportError\b"),
    re.compile(r"\bModuleNotFoundError\b"),
    re.compile(r"\bNameError\b"),
    re.compile(r"ERROR collecting"),
    re.compile(r"collected 0 items"),
    re.compile(r"no tests ran"),
    re.compile(r"strict mode violation"),
    re.compile(r"playwright\._impl\._errors\.TimeoutError"),
    re.compile(r"playwright\._impl\._errors\.Error"),
    re.compile(r"TargetClosedError"),
    re.compile(r"Locator\.(click|fill|press|select_option|text_content|inner_text): Timeout"),
    re.compile(r"Page\.goto: net::ERR_"),
    re.compile(r"TypeError: .*(got an unexpected keyword argument|missing \d+ required|takes \d+ positional)"),
    re.compile(r"AttributeError: .*has no attribute"),
)

_ASSERTION_FAILURE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bAssertionError\b"),
    re.compile(r"^E\s+assert\b", re.MULTILINE),
    re.compile(r"^E\s+AssertionError:", re.MULTILINE),
    re.compile(r"pytest\.fail\("),
    re.compile(r"\bFailed:"),
)


@dataclass
class ReproOutcome:
    classification: ReproClassification
    exit_code: int
    stdout: str
    stderr: str
    combined_output: str
    duration_seconds: float
    summary: str


def is_managed_demo_target(target_url: str, demo_target_port: int = 8081) -> bool:
    """Return True if target_url points to the locally managed demo_target server."""
    parsed = urlparse(target_url)
    host = (parsed.hostname or "").lower()
    if host not in {"127.0.0.1", "localhost"}:
        return False
    return parsed.port == demo_target_port


async def reset_demo_target(target_url: str, timeout_seconds: float = 5.0) -> bool:
    """Call POST /reset on the target origin to clear server-side demo_target SQLite state."""
    parsed = urlparse(target_url)
    if not parsed.scheme or not parsed.netloc:
        return False
    reset_url = f"{parsed.scheme}://{parsed.netloc}/reset"
    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            res = await client.post(reset_url)
            return res.status_code == 200
    except httpx.HTTPError:
        return False


def classify_pytest_result(exit_code: int, output: str) -> ReproClassification:
    """Classify a pytest repro run into repro_verified (RED), passed_no_bug (GREEN), or script_error."""
    if exit_code == 0:
        return "passed_no_bug"

    # Pytest exit codes: 2=usage/interrupted, 3=internal, 4=CLI error, 5=no tests collected
    if exit_code in (2, 3, 4, 5):
        return "script_error"

    for pattern in _SCRIPT_ERROR_PATTERNS:
        if pattern.search(output):
            return "script_error"

    for pattern in _ASSERTION_FAILURE_PATTERNS:
        if pattern.search(output):
            return "repro_verified"

    return "script_error"


def _summarize_output(classification: ReproClassification, output: str) -> str:
    if classification == "passed_no_bug":
        return "Repro script passed (GREEN); no failure reproduced."
    if classification == "timeout":
        return "Repro script timed out before completing."

    lines = [line.strip() for line in output.splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith(("E ", "FAILED ", "AssertionError", "SyntaxError", "ERROR ")):
            return line[:300]
    if lines:
        return lines[-1][:300]
    return f"Repro run finished with classification={classification}"


async def run_repro_script(
    script_code: str,
    target_url: str,
    *,
    timeout_seconds: float = 30.0,
    reset_if_demo_target: bool = True,
    demo_target_port: int = 8081,
) -> ReproOutcome:
    """Execute a standalone Playwright pytest repro script in an isolated subprocess."""
    if reset_if_demo_target and is_managed_demo_target(target_url, demo_target_port):
        await reset_demo_target(target_url)

    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="chaosqa_repro_") as tmp_dir:
        test_file = Path(tmp_dir) / "test_repro.py"
        test_file.write_text(script_code, encoding="utf-8")

        env = {
            **os.environ,
            "TARGET_URL": target_url,
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "pytest",
            str(test_file),
            "--tb=short",
            "-q",
            "--no-header",
            "-p",
            "no:asyncio",
            "-o",
            "addopts=",
            cwd=tmp_dir,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(),
                timeout=timeout_seconds,
            )
        except asyncio.TimeoutError:
            proc.kill()
            try:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            except Exception:
                stdout_bytes, stderr_bytes = b"", b""
            duration = time.monotonic() - started
            stdout_str = stdout_bytes.decode("utf-8", errors="replace")
            stderr_str = stderr_bytes.decode("utf-8", errors="replace")
            combined = (stdout_str + "\n" + stderr_str).strip()
            return ReproOutcome(
                classification="timeout",
                exit_code=-1,
                stdout=stdout_str,
                stderr=stderr_str,
                combined_output=combined or f"Timed out after {timeout_seconds:.1f}s",
                duration_seconds=duration,
                summary=f"Repro script timed out after {timeout_seconds:.1f}s.",
            )

        duration = time.monotonic() - started
        stdout_str = stdout_bytes.decode("utf-8", errors="replace")
        stderr_str = stderr_bytes.decode("utf-8", errors="replace")
        combined = (stdout_str + ("\n" + stderr_str if stderr_str else "")).strip()
        exit_code = proc.returncode if proc.returncode is not None else 1
        classification = classify_pytest_result(exit_code, combined)
        return ReproOutcome(
            classification=classification,
            exit_code=exit_code,
            stdout=stdout_str,
            stderr=stderr_str,
            combined_output=combined,
            duration_seconds=duration,
            summary=_summarize_output(classification, combined),
        )
