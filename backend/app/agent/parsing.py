from __future__ import annotations

import json
import re
from typing import Any

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)
_FENCED_CODE_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract the first valid JSON object from an LLM response, tolerating markdown fences."""
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("LLM returned empty content when JSON object was expected")

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    match = _FENCED_JSON_RE.search(cleaned)
    if match:
        parsed = json.loads(match.group(1))
        if isinstance(parsed, dict):
            return parsed

    decoder = json.JSONDecoder()
    for idx, ch in enumerate(cleaned):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(cleaned, idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue

    raise ValueError(f"Could not parse JSON object from LLM output: {cleaned[:240]!r}")


def extract_python_code(text: str) -> str:
    """Extract raw Python source code from an LLM response, stripping markdown code fences."""
    cleaned = text.strip()
    match = _FENCED_CODE_RE.search(cleaned)
    if match:
        return match.group(1).strip() + "\n"
    if cleaned.startswith("```") and cleaned.endswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 2:
            return "\n".join(lines[1:-1]).strip() + "\n"
    return cleaned + "\n"
