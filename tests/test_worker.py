"""Worker core: classification, artifact protocol, retries (design doc 11, 5-7)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from conftest import REPO, copy_repo_assets, enable_pi, make_config

import sys

sys.path.insert(0, str(REPO / "scripts"))

from pklib.config import load_config  # noqa: E402
from pklib.db import DB  # noqa: E402
from pklib.pi_worker import (  # noqa: E402
    agent_overlay,
    invoke_pi,
    probe_served_model,
    resolve_model,
)
from pklib.tasks import create_task, run_task, tasks_dir  # noqa: E402
from pklib.validate import extract_json, validate  # noqa: E402

GROUPING_PAYLOAD = {"kind": "grouping", "sources": [{"id": "SRC-20260101-abcdef"}]}


@pytest.fixture
def worker_project(tmp_path: Path):
    root = tmp_path
    make_config(root)
    copy_repo_assets(root)
    enable_pi(root)
    cfg = load_config(root)
    db = DB(cfg.path("database"))
    yield root, cfg, db
    db.close()


SYSTEM_PROMPT = "task_type: grouping\nRules: emit one JSON document.\nSchema: {...}"
USER_PROMPT = "Group these excerpts.\n### source_id: SRC-20260101-abcdef\n"


def _run_grouping(cfg, db, monkeypatch, **env):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    task, created = create_task(
        cfg,
        db,
        task_type="grouping",
        run_id=None,
        input_payload=GROUPING_PAYLOAD,
        system_prompt=SYSTEM_PROMPT,
        user_prompt=USER_PROMPT,
        schema_name="grouping.json",
        model_requested=None,
    )
    assert created
    return run_task(
        cfg, db, task=task,
        system_prompt=SYSTEM_PROMPT,
        user_prompt=USER_PROMPT,
        instruct=True,
        model_served=None,
    ), task


def test_success_writes_all_artifacts(worker_project, monkeypatch):
    root, cfg, db = worker_project
    outcome, task = _run_grouping(cfg, db, monkeypatch)
    assert outcome.ok

    tdir = tasks_dir(cfg) / task["id"]
    for name in ("input.json", "prompt.md", "stdout.log", "stderr.log",
                 "output.json", "result.json"):
        assert (tdir / name).is_file(), f"missing artifact: {name}"

    result = json.loads((tdir / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "succeeded"
    assert result["validated"] is True
    assert result["category"] == "ok"
    assert result["model_served"] is None
    assert result["pi_version"].startswith("fake-pi")

    output = json.loads((tdir / "output.json").read_text(encoding="utf-8"))
    assert output["status"] == "succeeded"
    answer = json.loads(output["answer"])
    assert answer["task_type"] == "grouping"
    assert output["usage"]["input"] == 100
    assert output["thinking"] is False

    # stdout.log is strict NDJSON
    lines = (tdir / "stdout.log").read_text(encoding="utf-8").splitlines()
    events = [json.loads(line) for line in lines if line.strip()]
    assert [e["type"] for e in events][:1] == ["session"]
    assert events[-1]["type"] == "agent_settled"

    # prompt.md is exactly the sent prompts
    prompt = (tdir / "prompt.md").read_text(encoding="utf-8")
    assert prompt.startswith("--- SYSTEM ---\ntask_type: grouping")
    assert "\n--- USER ---\n" in prompt

    # input.json carries the payload and hash
    inp = json.loads((tdir / "input.json").read_text(encoding="utf-8"))
    assert inp["input"] == GROUPING_PAYLOAD
    assert len(inp["input_hash"]) == 64

    row = db.get_task(task["id"])
    assert row["status"] == "succeeded"
    assert row["attempt_count"] == 1
    assert row["model_served"] is None


def test_model_error_is_classified(worker_project, monkeypatch):
    _, cfg, db = worker_project
    outcome, task = _run_grouping(cfg, db, monkeypatch,
                                  FAKE_PI_GROUPING_SCENARIO="model_error")
    assert not outcome.ok
    assert outcome.worker.category == "model_error"
    assert "Connection error" in outcome.worker.error
    result = json.loads((tasks_dir(cfg) / task["id"] / "result.json").read_text())
    assert result["status"] == "failed"
    assert result["category"] == "model_error"
    assert db.get_task(task["id"])["status"] == "failed"


def test_transient_error_is_retried_once(worker_project, monkeypatch, tmp_path):
    _, cfg, db = worker_project
    state = tmp_path / "attempts"
    outcome, task = _run_grouping(
        cfg, db, monkeypatch,
        FAKE_PI_SEQUENCE="model_error:ok_grouping",
        FAKE_PI_STATE_FILE=str(state),
    )
    assert outcome.ok, outcome.worker.error
    assert state.read_text() == "2"  # two invocations: fail, then succeed
    assert db.get_task(task["id"])["status"] == "succeeded"


def test_non_transient_error_is_not_retried(worker_project, monkeypatch, tmp_path):
    _, cfg, db = worker_project
    state = tmp_path / "attempts"
    outcome, task = _run_grouping(
        cfg, db, monkeypatch,
        FAKE_PI_SEQUENCE="no_answer:ok_grouping",
        FAKE_PI_STATE_FILE=str(state),
    )
    assert not outcome.ok
    assert state.read_text() == "1"  # no retry for non-connection model errors
    assert db.get_task(task["id"])["status"] == "failed"


def test_timeout_kills_process_group(worker_project, tmp_path):
    root = tmp_path
    # fresh project with a 1s watchdog
    make_config(root)
    copy_repo_assets(root)
    enable_pi(root, timeout_seconds=1)
    cfg = load_config(root)
    db = DB(cfg.path("database"))
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setenv("FAKE_PI_GROUPING_SCENARIO", "timeout")
        outcome, task = _run_grouping(cfg, db, monkeypatch)
    finally:
        monkeypatch.undo()
        db.close()
    assert not outcome.ok
    assert outcome.worker.category == "timeout"
    assert outcome.worker.duration_ms < 60_000  # actually killed, not slept out
    assert "watchdog timeout" in outcome.worker.error


def test_exit_code_means_invocation_error(worker_project, monkeypatch):
    _, cfg, db = worker_project
    outcome, _task = _run_grouping(cfg, db, monkeypatch,
                                   FAKE_PI_GROUPING_SCENARIO="exit_error")
    assert not outcome.ok
    assert outcome.worker.category == "invocation"
    assert outcome.worker.exit_code == 3


def test_missing_session_header_means_invocation_error(worker_project, monkeypatch):
    _, cfg, db = worker_project
    outcome, _task = _run_grouping(cfg, db, monkeypatch,
                                   FAKE_PI_GROUPING_SCENARIO="no_session")
    assert not outcome.ok
    assert outcome.worker.category == "invocation"
    assert "session header" in outcome.worker.error


def test_thinking_is_recorded(worker_project, monkeypatch):
    _, cfg, db = worker_project
    outcome, task = _run_grouping(cfg, db, monkeypatch, FAKE_PI_THINKING="1")
    assert outcome.ok
    output = json.loads((tasks_dir(cfg) / task["id"] / "output.json").read_text())
    assert output["thinking"] is True


def test_invalid_json_is_retried_once_with_errors(worker_project, monkeypatch, tmp_path):
    _, cfg, db = worker_project
    state = tmp_path / "attempts"
    outcome, task = _run_grouping(
        cfg, db, monkeypatch,
        FAKE_PI_SEQUENCE="bad_json:ok_grouping",
        FAKE_PI_STATE_FILE=str(state),
    )
    assert outcome.ok
    assert state.read_text() == "2"  # validation retry consumed the second attempt
    result = json.loads((tasks_dir(cfg) / task["id"] / "result.json").read_text())
    assert result["status"] == "succeeded"


def test_persistent_validation_failure_fails_task(worker_project, monkeypatch, tmp_path):
    _, cfg, db = worker_project
    outcome, task = _run_grouping(
        cfg, db, monkeypatch,
        FAKE_PI_SEQUENCE="bad_json:bad_json",
        FAKE_PI_STATE_FILE=str(tmp_path / "attempts"),
    )
    assert not outcome.ok
    assert outcome.worker.ok  # the model answered; validation is what failed
    assert outcome.validation_errors
    result = json.loads((tasks_dir(cfg) / task["id"] / "result.json").read_text())
    assert result["status"] == "failed"
    assert result["validated"] is False
    assert result["validation_errors"]
    assert db.get_task(task["id"])["status"] == "failed"


def test_input_hash_cache_skips_succeeded_tasks(worker_project, monkeypatch):
    _, cfg, db = worker_project
    kwargs = dict(
        task_type="grouping", run_id=None, input_payload=GROUPING_PAYLOAD,
        system_prompt=SYSTEM_PROMPT, user_prompt=USER_PROMPT,
        schema_name="grouping.json", model_requested=None,
    )
    task1, created1 = create_task(cfg, db, **kwargs)
    assert created1
    # A running task with identical input is re-attempted in place (same id,
    # attempt count grows).
    task2, created2 = create_task(cfg, db, **kwargs)
    assert created2
    assert task2["id"] == task1["id"]
    assert task2["attempt_count"] == 2

    # After success, the identical input is cache-reused without a new attempt.
    # (_run_grouping re-registers the task in place: attempt 3, then succeeds.)
    outcome, _ = _run_grouping(cfg, db, monkeypatch)
    assert outcome.ok
    task3, created3 = create_task(cfg, db, **kwargs)
    assert not created3
    assert task3["id"] == task1["id"]
    assert task3["status"] == "succeeded"
    assert task3["attempt_count"] == 3


def test_probe_served_model_dead_endpoint_returns_none():
    assert probe_served_model("http://127.0.0.1:9/v1", timeout=2.0) is None


def test_agent_overlay_without_shared_models_is_identity(worker_project):
    _root, cfg, _db = worker_project
    overlay = agent_overlay(cfg)
    assert str(overlay) == str(Path(cfg.raw["pi"]["agent_dir"]))


def test_resolve_model_instruct_suffix(worker_project, tmp_path):
    _root, cfg, _db = worker_project
    assert resolve_model(cfg, Path(cfg.raw["pi"]["agent_dir"]), instruct=False) is None
    cfg.raw["pi"]["model"] = "llama.cpp-local/qwen3.8-27b-unsloth"
    assert (
        resolve_model(cfg, Path(cfg.raw["pi"]["agent_dir"]), instruct=False)
        == "llama.cpp-local/qwen3.8-27b-unsloth"
    )
    assert (
        resolve_model(cfg, Path(cfg.raw["pi"]["agent_dir"]), instruct=True)
        == "llama.cpp-local/qwen3.8-27b-unsloth-instruct"
    )


def test_extract_json_variants():
    obj, errs = extract_json('{"a": 1}', 10_000)
    assert not errs and obj == {"a": 1}

    obj, errs = extract_json('here:\n```json\n{"a": 2}\n```\ndone', 10_000)
    assert not errs and obj == {"a": 2}

    obj, errs = extract_json('noise before {"a": 3} noise after', 10_000)
    assert not errs and obj == {"a": 3}

    obj, errs = extract_json("no json here", 10_000)
    assert obj is None and errs

    obj, errs = extract_json("x" * 100, 10)
    assert obj is None and "max_output_bytes" in errs[0]


def test_validate_reports_paths():
    schema = REPO / "schemas" / "grouping.json"
    errors = validate(
        {
            "task_type": "grouping",
            "groups": [
                {
                    "group_id": "BAD",
                    "title": "t",
                    "source_ids": [],
                    "episode": "nope",
                    "confidence": "medium",
                    "rationale": "r",
                }
            ],
            "unassigned_source_ids": [],
        },
        schema,
    )
    joined = " ".join(errors)
    assert "group_id" in joined
    assert "source_ids" in joined
    assert "episode" in joined
