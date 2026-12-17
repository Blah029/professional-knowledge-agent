"""Prompt template loading and rendering (design doc 11, 6.2).

Templates live in ``prompts/<task_type>.md`` and use ``{{variable}}``
placeholders. They are system prompts: fixed per task type, containing the
role, the hard rules and the target JSON schema. The task data (source
excerpts, group) is built separately by Python and passed as the user
prompt, so prompt construction and prompt data never mix.
"""
from __future__ import annotations

import re
from pathlib import Path

_TEMPLATE_RE = re.compile(r"\{\{\s*([a-z_][a-z0-9_]*)\s*\}\}")


class PromptError(Exception):
    """Raised when a template or a required variable is missing."""


def load_template(cfg, name: str) -> str:
    path: Path = cfg.root / "prompts" / name
    if not path.is_file():
        raise PromptError(f"prompt template not found: {path}")
    return path.read_text(encoding="utf-8")


def render(template: str, variables: dict[str, str]) -> str:
    def repl(match: re.Match) -> str:
        key = match.group(1)
        if key not in variables:
            raise PromptError(f"prompt variable not supplied: {key}")
        return str(variables[key])

    return _TEMPLATE_RE.sub(repl, template)
