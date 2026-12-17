"""Shared fixtures for the Milestone 1 test suite."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
FIXTURES = REPO / "fixtures" / "out"
VENV_PY = REPO / ".venv" / "bin" / "python"

sys.path.insert(0, str(SCRIPTS))

import pk_cli  # noqa: E402

CONFIG_TEMPLATE = """
paths:
  inbox: inbox/incoming
  processing: inbox/processing
  rejected: inbox/rejected
  processed: inbox/processed
  sources: archive/sources
  extracted: archive/extracted
  cases: knowledge/cases
  patterns: knowledge/patterns
  playbook: knowledge/playbook
  projects: knowledge/projects
  issues: knowledge/issues
  review: review
  staging: staging
  logs: logs
  database: state/processing.sqlite3

processing:
  manual_only: true
  leave_inbox_files_after_success: true
  max_file_size_mb: 100
  stable_file_seconds: 0.2
  max_sources_per_run: 50
  max_sources_per_group: 8
  max_chars_per_source: 20000
  max_chars_per_task: 60000
  max_related_cases: 5
  max_patterns_to_compare: 8
  task_timeout_seconds: 900
  max_output_bytes: 200000
  retry_invalid_json_once: true
  allow_web_by_default: false
  parallel_pi_tasks: 1
  retry_interrupted: false

ocr:
  enabled: true
  engine: tesseract
  languages: eng
  low_confidence_threshold: 60
  flag_low_confidence: true
  technical_value_review_required: true

pi:
  enabled: false
  execution: container
  container_name: pi-sandbox
  project_mount: /workspace
  endpoint: http://127.0.0.1:8080/v1
  endpoint_env: PK_PI_ENDPOINT
  model: null
  instruct_endpoint: http://127.0.0.1:8000/v1
  instruct_model_suffix: "-instruct"
  model_policy: local_only
  invocation_mode: print_json
  timeout_seconds: 900
  max_retries: 1
  log_served_model: false
  thinking_level: "off"
  agent_overlay: state/pi-agent-overlay
  agent_dir: /nonexistent-pi-agent-dir
  executable: pi

anythingllm:
  enabled: false
  base_url_env: ANYTHINGLLM_BASE_URL
  api_key_env: ANYTHINGLLM_API_KEY
  workspaces:
    cases: workplace-cases
    patterns: professional-patterns
    playbook: professional-playbook
  index_cases_status: [analyzed, reviewed]
  index_patterns_status: [reviewed, active]
  index_playbook_only_if_approved: true
  verify_after_upload: true
  destructive_reconciliation_requires_confirmation: true

publication:
  cases:
    auto_publish_after_validation: true
  patterns:
    require_user_approval: true
  playbook:
    require_user_approval: true
  merges:
    require_review_below_confidence: high
  destructive_operations:
    allowed: false
"""


def make_config(root: Path, **overrides) -> Path:
    """Write a config.yaml into root, applying text-level overrides."""
    text = CONFIG_TEMPLATE
    for key, value in overrides.items():
        # keys like "stable_file_seconds": 0.2 replace "key: <old>"
        import re

        text = re.sub(rf"(?m)^(\s*{re.escape(key)}:).*", rf"\1 {value}", text, count=1)
    cfg = root / "config.yaml"
    cfg.write_text(text, encoding="utf-8")
    (root / "inbox" / "incoming").mkdir(parents=True, exist_ok=True)
    return cfg


FAKE_PI = Path(__file__).resolve().parent / "fake_pi.py"


def enable_pi(
    root: Path,
    *,
    executable: str | None = None,
    timeout_seconds: float | None = None,
    max_retries: int | None = None,
) -> Path:
    """Rewrite the pi section of root/config.yaml for worker tests.

    By default the pi executable is pointed at tests/fake_pi.py, so no real
    model or network is involved.
    """
    cfg_file = root / "config.yaml"
    text = cfg_file.read_text(encoding="utf-8")
    text = text.replace(
        "pi:\n  enabled: false\n  execution: container",
        "pi:\n  enabled: true\n  execution: container",
    )
    if executable is None:
        executable = str(FAKE_PI)
    text = text.replace("  executable: pi\n", f"  executable: {executable}\n")
    if timeout_seconds is not None:
        text = text.replace("  timeout_seconds: 900\n", f"  timeout_seconds: {timeout_seconds}\n")
    if max_retries is not None:
        text = text.replace("  max_retries: 1\n", f"  max_retries: {max_retries}\n")
    cfg_file.write_text(text, encoding="utf-8")
    return cfg_file


@pytest.fixture
def project(tmp_path: Path) -> Path:
    make_config(tmp_path)
    return tmp_path


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    marker = FIXTURES / "screenshot_clear.png"
    if not marker.exists():
        python = VENV_PY if VENV_PY.exists() else Path(sys.executable)
        subprocess.run(
            [str(python), str(REPO / "fixtures" / "generate.py")],
            check=True,
        )
    return FIXTURES


def copy_fixture(fixtures_dir: Path, inbox: Path, name: str, as_name: str | None = None) -> Path:
    src = fixtures_dir / name
    dst = inbox / (as_name or name)
    shutil.copyfile(src, dst)
    return dst


def copy_repo_assets(root: Path) -> None:
    """Copy schemas/ and prompts/ from the repository into a test project."""
    for name in ("schemas", "prompts"):
        src = REPO / name
        dst = root / name
        dst.mkdir(exist_ok=True)
        for f in src.iterdir():
            if f.is_file():
                shutil.copyfile(f, dst / f.name)


def run_cli(root: Path, *args: str) -> int:
    import os

    old = os.environ.get("PK_ROOT")
    os.environ["PK_ROOT"] = str(root)
    try:
        return pk_cli.main(list(args))
    finally:
        if old is None:
            os.environ.pop("PK_ROOT", None)
        else:
            os.environ["PK_ROOT"] = old


def open_db(root: Path):
    import sqlite3

    db = root / "state" / "processing.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    return conn


def task_rows(root: Path) -> list[dict]:
    conn = open_db(root)
    rows = conn.execute("SELECT * FROM tasks ORDER BY rowid ASC").fetchall()
    conn.close()
    return [dict(r) for r in rows]


def run_report(root: Path) -> dict:
    """Summary of the last completed run from the database."""
    import json
    import sqlite3

    db = root / "state" / "processing.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
    conn.close()
    if row is None:
        return {}
    summary = json.loads(row["summary_json"]) if row["summary_json"] else {}
    summary["_id"] = row["id"]
    summary["_status"] = row["status"]
    return summary


def sources(root: Path) -> list[dict]:
    import sqlite3

    db = root / "state" / "processing.sqlite3"
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM sources ORDER BY ingested_at ASC").fetchall()
    conn.close()
    return [dict(r) for r in rows]
