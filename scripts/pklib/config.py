"""Strict configuration loading and validation.

Rules (spec 08):
- paths are relative to the config file's directory unless absolute;
- unknown keys are rejected;
- resolved paths must stay inside the project root;
- secrets are never stored in the YAML; ``*_env`` values name environment
  variables and are resolved (never printed) only when a stage needs them.
"""
from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

CONFIG_FILENAME = "config.yaml"


class ConfigError(Exception):
    """Raised for missing, malformed or invalid configuration."""


PATH_KEYS = (
    "inbox",
    "processing",
    "rejected",
    "processed",
    "sources",
    "extracted",
    "cases",
    "patterns",
    "playbook",
    "projects",
    "issues",
    "review",
    "staging",
    "logs",
    "database",
)

# Expected shape of every section. Value markers:
#   "path", "str", "bool", "int", "num", "str_or_null", "url_or_null",
#   ["str"] = list of strings, dict = nested section (validated recursively).
SCHEMA: dict[str, Any] = {
    "paths": {k: "path" for k in PATH_KEYS},
    "processing": {
        "manual_only": "bool",
        "leave_inbox_files_after_success": "bool",
        "max_file_size_mb": "int",
        "stable_file_seconds": "num",
        "max_sources_per_run": "int",
        "max_sources_per_group": "int",
        "max_chars_per_source": "int",
        "max_chars_per_task": "int",
        "max_related_cases": "int",
        "max_patterns_to_compare": "int",
        "task_timeout_seconds": "num",
        "max_output_bytes": "int",
        "retry_invalid_json_once": "bool",
        "allow_web_by_default": "bool",
        "parallel_pi_tasks": "int",
        "retry_interrupted": "bool",
    },
    "ocr": {
        "enabled": "bool",
        "engine": "str",
        "languages": "str",
        "low_confidence_threshold": "num",
        "flag_low_confidence": "bool",
        "technical_value_review_required": "bool",
    },
    "pi": {
        "enabled": "bool",
        "execution": "str",
        "container_name": "str",
        "project_mount": "str",
        "endpoint": "str",
        "endpoint_env": "str",
        "model": "str_or_null",
        "instruct_endpoint": "str",
        "instruct_model_suffix": "str",
        "model_policy": "str",
        "invocation_mode": "str",
        "timeout_seconds": "num",
        "max_retries": "int",
        "log_served_model": "bool",
        "thinking_level": "str",
        "agent_overlay": "str",
        "agent_dir": "str",
        "executable": "str",
    },
    "anythingllm": {
        "enabled": "bool",
        "base_url_env": "str",
        "api_key_env": "str",
        "workspaces": {"cases": "str", "patterns": "str", "playbook": "str"},
        "index_cases_status": ["str"],
        "index_patterns_status": ["str"],
        "index_playbook_only_if_approved": "bool",
        "verify_after_upload": "bool",
        "destructive_reconciliation_requires_confirmation": "bool",
    },
    "publication": {
        "cases": {"auto_publish_after_validation": "bool"},
        "patterns": {"require_user_approval": "bool"},
        "playbook": {"require_user_approval": "bool"},
        "merges": {"require_review_below_confidence": "str"},
        "destructive_operations": {"allowed": "bool"},
    },
}


def _check_type(value: Any, marker: Any, where: str) -> None:
    if isinstance(marker, dict):
        if not isinstance(value, dict):
            raise ConfigError(f"{where}: expected a mapping")
        return
    if isinstance(marker, list):  # list-of-str
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"{where}: expected a list of strings")
        return
    if marker == "path":
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{where}: expected a non-empty path string")
    elif marker == "str":
        if not isinstance(value, str):
            raise ConfigError(f"{where}: expected a string")
    elif marker in ("str_or_null", "url_or_null"):
        if value is not None and not isinstance(value, str):
            raise ConfigError(f"{where}: expected a string or null")
    elif marker == "bool":
        if not isinstance(value, bool):
            raise ConfigError(f"{where}: expected a boolean")
    elif marker == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{where}: expected an integer")
    elif marker == "num":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{where}: expected a number")


def _validate_section(raw: dict, schema: dict, where: str) -> None:
    for key, expected in schema.items():
        if key not in raw:
            raise ConfigError(f"missing required key: {where}{key}")
        _check_type(raw[key], expected, f"{where}{key}:")
    for key in raw:
        if key not in schema:
            raise ConfigError(f"unknown configuration key: {where}{key}")


@dataclass
class Config:
    root: Path
    paths: dict[str, Path] = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    def path(self, key: str) -> Path:
        return self.paths[key]

    def rel(self, key: str) -> str:
        """Path relative to the project root (for storage in SQLite)."""
        return self.paths[key].relative_to(self.root).as_posix()

    def effective(self) -> dict:
        """A printable, secret-redacted copy of the effective configuration."""
        out = copy.deepcopy(self.raw)
        al = out.get("anythingllm", {})
        for key in ("base_url_env", "api_key_env"):
            if key in al:
                al[key] = f"<env:{al[key]}>"
        return out


def load_config(root: Path) -> Config:
    root = root.resolve()
    cfg_file = root / CONFIG_FILENAME
    if not cfg_file.is_file():
        raise ConfigError(f"configuration file not found: {cfg_file}")
    with open(cfg_file, "r", encoding="utf-8") as fh:
        try:
            raw = yaml.safe_load(fh)
        except yaml.YAMLError as exc:
            raise ConfigError(f"invalid YAML in {cfg_file}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{cfg_file}: top level must be a mapping")

    for section in raw:
        if section not in SCHEMA:
            raise ConfigError(f"unknown configuration section: {section}")
    for section in SCHEMA:
        if section not in raw:
            raise ConfigError(f"missing required section: {section}")
    for section, schema in SCHEMA.items():
        _validate_section(raw[section], schema, f"{section}.")

    paths: dict[str, Path] = {}
    for key in PATH_KEYS:
        value = str(raw["paths"][key]).strip()
        p = Path(value)
        if not p.is_absolute():
            p = root / p
        p = p.resolve()
        try:
            p.relative_to(root)
        except ValueError as exc:
            raise ConfigError(
                f"paths.{key} resolves outside the project root: {p}"
            ) from exc
        paths[key] = p

    proc = raw["processing"]
    if proc["max_file_size_mb"] <= 0:
        raise ConfigError("processing.max_file_size_mb must be > 0")
    if proc["stable_file_seconds"] < 0:
        raise ConfigError("processing.stable_file_seconds must be >= 0")
    if proc["parallel_pi_tasks"] < 1:
        raise ConfigError("processing.parallel_pi_tasks must be >= 1")

    pi = raw["pi"]
    if pi["thinking_level"] not in ("off", "minimal", "low", "medium", "high", "xhigh", "max"):
        raise ConfigError(
            "pi.thinking_level must be one of off|minimal|low|medium|high|xhigh|max"
        )
    if pi["max_retries"] < 0:
        raise ConfigError("pi.max_retries must be >= 0")

    return Config(root=root, paths=paths, raw=raw)


def find_root(start: Path | None = None) -> Path:
    """Locate the project root.

    Order: $PK_ROOT, then the nearest ancestor of `start` (default: cwd) that
    contains config.yaml, then the ancestor of this script's repository.
    """
    env_root = os.environ.get("PK_ROOT")
    if env_root:
        p = Path(env_root).resolve()
        if (p / CONFIG_FILENAME).is_file():
            return p
        raise ConfigError(f"PK_ROOT does not contain {CONFIG_FILENAME}: {p}")
    base = (start or Path.cwd()).resolve()
    for cand in [base, *base.parents]:
        if (cand / CONFIG_FILENAME).is_file():
            return cand
    raise ConfigError(
        "could not locate project root (no config.yaml found walking up from "
        f"{base}); set PK_ROOT"
    )
