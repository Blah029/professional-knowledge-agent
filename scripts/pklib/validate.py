"""JSON answer extraction and schema validation (design doc 11, 10).

The model is instructed to answer with a single JSON document, but model
output is untrusted: extraction tries strict JSON first, then a markdown
code fence, then the first balanced ``{...}`` block, and validates the
result against the task's JSON Schema.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from jsonschema import Draft7Validator

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json(answer: str, max_bytes: int) -> tuple[object, list[str]]:
    """Parse the model answer into a JSON value.

    Returns ``(obj, errors)``; ``errors`` is non-empty when no JSON value
    could be recovered (or the answer exceeds ``max_bytes``).
    """
    if len(answer.encode("utf-8")) > max_bytes:
        return None, [f"answer exceeds max_output_bytes ({max_bytes})"]

    try:
        return json.loads(answer.strip()), []
    except json.JSONDecodeError:
        pass

    m = _FENCE_RE.search(answer)
    if m:
        try:
            return json.loads(m.group(1).strip()), []
        except json.JSONDecodeError:
            pass

    start = answer.find("{")
    while start != -1:
        obj, end = _scan_balanced(answer, start)
        if obj is not None:
            return obj, []
        start = answer.find("{", max(end, start + 1))
    return None, ["no JSON object found in answer"]


def _scan_balanced(text: str, start: int) -> tuple[object, int]:
    """Find the first ``{...}`` block starting at ``start`` that parses."""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : i + 1]), i + 1
                except json.JSONDecodeError:
                    return None, i + 1
    return None, len(text)


def validate(obj: object, schema_path: Path) -> list[str]:
    """Validate against the task's JSON Schema; returns human-readable errors."""
    schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    validator = Draft7Validator(schema)
    errors = sorted(validator.iter_errors(obj), key=lambda e: list(e.absolute_path))
    out = []
    for err in errors:
        path = "$." + ".".join(str(p) for p in err.absolute_path)
        out.append(f"{path}: {err.message}" if err.absolute_path else err.message)
    return out
