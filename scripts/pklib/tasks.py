"""Task artifact protocol and task lifecycle (design doc 11, 6 and 8).

Every model invocation is bounded by a task directory:

    staging/tasks/TASK-YYYYMMDD-NNN/
        input.json   written before the invocation (status -> running)
        prompt.md    exact system + user prompt as sent
        stdout.log   raw NDJSON stream (Python writes it while running)
        stderr.log   raw stderr
        output.json  raw answer + invocation facts (after the invocation)
        result.json  final verdict (status -> succeeded | failed)

Task status is persisted before and after every model invocation, so a
crashed process leaves a ``running`` row that the recovery sweep (next run
or ``pk tasks retry``) can reconcile.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from .db import DB, now_iso
from .ids import next_task_id
from .pi_worker import (
    WorkerResult,
    agent_overlay,
    effective_endpoint,
    invoke_pi,
    pi_version,
    probe_served_model,
    resolve_model,
)
from .validate import extract_json, validate as validate_obj

PROMPT_SEP_SYSTEM = "--- SYSTEM ---\n"
PROMPT_SEP_USER = "\n--- USER ---\n"

#: Error markers that make a model_error transient (worth one re-attempt).
_TRANSIENT_MARKERS = (
    "connection",
    "econnrefused",
    "econnreset",
    "etimedout",
    "bad port",
    "fetch failed",
    "network",
)


class TaskError(Exception):
    """Raised for invalid task operations (unknown task, bad state)."""


@dataclass
class TaskOutcome:
    ok: bool
    obj: Optional[object]
    worker: WorkerResult
    validation_errors: list[str]
    task: dict


def tasks_dir(cfg) -> Path:
    return cfg.path("staging") / "tasks"


def input_hash_of(task_type: str, payload: dict) -> str:
    """Stable content hash of (task_type, input payload) for caching."""
    canon = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(f"{task_type}\x00{canon}".encode("utf-8")).hexdigest()


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def create_task(
    cfg,
    db: DB,
    *,
    task_type: str,
    run_id: Optional[str],
    input_payload: dict,
    system_prompt: str,
    user_prompt: str,
    schema_name: str,
    model_requested: Optional[str],
) -> tuple[dict, bool]:
    """Register a task (or reuse one with identical input).

    Returns ``(task_row, created_now)``. A previously **succeeded** task with
    the same ``input_hash`` is reused without a new invocation (idempotency
    across runs). Failed or interrupted tasks are re-attempted in place:
    same directory, ``attempt_count`` incremented.
    """
    ih = input_hash_of(task_type, input_payload)
    existing = db.find_task_by_input(task_type, ih)
    if existing is not None and existing["status"] == "succeeded":
        return dict(existing), False

    task_id = existing["id"] if existing is not None else next_task_id(db)
    tdir = tasks_dir(cfg) / task_id

    _atomic_write(
        tdir / "input.json",
        json.dumps(
            {
                "task_id": task_id,
                "task_type": task_type,
                "run_id": run_id,
                "created_at": now_iso(),
                "input_hash": ih,
                "model_requested": model_requested,
                "input": input_payload,
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n",
    )
    _atomic_write(
        tdir / "prompt.md",
        PROMPT_SEP_SYSTEM + system_prompt + PROMPT_SEP_USER + user_prompt,
    )

    rel = lambda p: p.relative_to(cfg.root).as_posix()  # noqa: E731
    if existing is None:
        db.insert_task(
            {
                "id": task_id,
                "run_id": run_id,
                "task_type": task_type,
                "input_path": rel(tdir / "input.json"),
                "output_path": rel(tdir / "output.json"),
                "prompt_path": rel(tdir / "prompt.md"),
                "result_path": rel(tdir / "result.json"),
                "schema_name": schema_name,
                "model_requested": model_requested,
                "input_hash": ih,
                "status": "running",
                "attempt_count": 1,
                "started_at": now_iso(),
            }
        )
    else:
        db.update_task(
            task_id,
            run_id=run_id,
            status="running",
            started_at=now_iso(),
            attempt_count=existing["attempt_count"] + 1,
            error=None,
            finished_at=None,
            model_served=None,
            usage_json=None,
        )
    return dict(db.get_task(task_id)), True


def _is_transient(result: WorkerResult) -> bool:
    if result.category == "timeout":
        return True
    if result.category == "model_error" and result.error:
        low = result.error.lower()
        return any(marker in low for marker in _TRANSIENT_MARKERS)
    return False


def run_task(
    cfg,
    db: DB,
    *,
    task: dict,
    system_prompt: str,
    user_prompt: str,
    instruct: bool,
    model_served: Optional[str],
) -> TaskOutcome:
    """Invoke Pi for a registered task, applying the retry strategy.

    Retries (design doc 11, 7):
    - up to ``pi.max_retries`` extra attempts on transient failures
      (watchdog timeout, connection-class model errors);
    - exactly one extra attempt with the validation errors appended when the
      answer fails validation and ``processing.retry_invalid_json_once``
      is set.
    """
    pi = cfg.raw["pi"]
    proc_cfg = cfg.raw["processing"]
    overlay = agent_overlay(cfg)
    model_id = resolve_model(cfg, overlay, instruct=instruct)
    timeout_s = float(pi["timeout_seconds"])
    executable = pi["executable"]
    tdir = tasks_dir(cfg) / task["id"]

    result = invoke_pi(
        cfg,
        tdir,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        model_id=model_id,
        overlay_dir=overlay,
        timeout_s=timeout_s,
        executable=executable,
    )
    extra_attempts = 0
    while not result.ok and _is_transient(result) and extra_attempts < int(pi["max_retries"]):
        extra_attempts += 1
        result = invoke_pi(
            cfg,
            tdir,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model_id=model_id,
            overlay_dir=overlay,
            timeout_s=timeout_s,
            executable=executable,
        )

    validation_errors: list[str] = []
    obj: Optional[object] = None
    if result.ok:
        obj, errors = extract_json(result.answer, int(proc_cfg["max_output_bytes"]))
        validation_errors = errors or validate_obj(
            obj, cfg.root / "schemas" / f"{task['task_type']}.json"
        )
        if validation_errors:
            obj = None
            if proc_cfg["retry_invalid_json_once"]:
                retried_prompt = (
                    user_prompt
                    + "\n\nYour previous output failed validation: "
                    + "; ".join(validation_errors[:5])
                    + "\nReturn only corrected JSON."
                )
                result = invoke_pi(
                    cfg,
                    tdir,
                    system_prompt=system_prompt,
                    user_prompt=retried_prompt,
                    model_id=model_id,
                    overlay_dir=overlay,
                    timeout_s=timeout_s,
                    executable=executable,
                )
                if result.ok:
                    obj, errors = extract_json(result.answer, int(proc_cfg["max_output_bytes"]))
                    validation_errors = errors or validate_obj(
                        obj, cfg.root / "schemas" / f"{task['task_type']}.json"
                    )
                    if validation_errors:
                        obj = None
    ok = obj is not None

    finished_at = now_iso()
    _atomic_write(
        tdir / "output.json",
        json.dumps(
            {
                "task_id": task["id"],
                "attempt": task["attempt_count"],
                "finished_at": finished_at,
                "duration_ms": result.duration_ms,
                "exit_code": result.exit_code,
                "status": result.status,
                "category": result.category,
                "answer": result.answer,
                "usage": result.usage,
                "thinking": result.thinking,
                "stop_reason": result.stop_reason,
                "provider": result.provider,
                "model_requested": result.model_requested or model_id,
                "error": result.error,
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n",
    )

    status = "succeeded" if ok else "failed"
    error = None
    if not ok:
        if result.error:
            error = result.error
        else:
            error = "validation: " + "; ".join(validation_errors[:5])
    _atomic_write(
        tdir / "result.json",
        json.dumps(
            {
                "task_id": task["id"],
                "status": status,
                "attempts": task["attempt_count"],
                "category": result.category,
                "validated": ok,
                "schema": task["schema_name"],
                "validation_errors": validation_errors,
                "model_served": model_served,
                "pi_version": pi_version(executable),
                "started_at": task["started_at"],
                "finished_at": finished_at,
                "error": error,
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n",
    )

    db.update_task(
        task["id"],
        status=status,
        finished_at=finished_at,
        error=error,
        model_served=model_served,
        usage_json=json.dumps(result.usage) if result.usage else None,
    )
    task = dict(db.get_task(task["id"]))
    return TaskOutcome(ok=ok, obj=obj, worker=result, validation_errors=validation_errors, task=task)


def task_success_obj(cfg, task: dict) -> Optional[object]:
    """Recover the validated JSON object of a previously succeeded task."""
    out_file = tasks_dir(cfg) / task["id"] / "output.json"
    if not out_file.is_file():
        return None
    try:
        data = json.loads(out_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if data.get("status") != "succeeded":
        return None
    max_bytes = int(cfg.raw["processing"]["max_output_bytes"])
    obj, errors = extract_json(data.get("answer", ""), max_bytes)
    if errors:
        return None
    schema = task["schema_name"] or f"{task['task_type']}.json"
    if validate_obj(obj, cfg.root / "schemas" / schema):
        return None
    return obj


def load_task_prompts(cfg, task_id: str) -> tuple[str, str]:
    prompt_file = tasks_dir(cfg) / task_id / "prompt.md"
    if not prompt_file.is_file():
        raise TaskError(f"prompt.md missing for task {task_id}")
    text = prompt_file.read_text(encoding="utf-8")
    if not text.startswith(PROMPT_SEP_SYSTEM) or PROMPT_SEP_USER not in text:
        raise TaskError(f"malformed prompt.md for task {task_id}")
    body = text[len(PROMPT_SEP_SYSTEM):]
    system, user = body.split(PROMPT_SEP_USER, 1)
    return system, user


def rerun_task(cfg, db: DB, task_id: str) -> TaskOutcome:
    """Standalone retry of a failed/interrupted task (``pk tasks retry``)."""
    task = db.get_task(task_id)
    if task is None:
        raise TaskError(f"unknown task: {task_id}")
    if task["status"] not in ("failed", "interrupted"):
        raise TaskError(
            f"task {task_id} is {task['status']}; only failed or interrupted tasks can be retried"
        )
    input_file = tasks_dir(cfg) / task_id / "input.json"
    if not input_file.is_file():
        raise TaskError(f"input.json missing for task {task_id}")
    payload = json.loads(input_file.read_text(encoding="utf-8")).get("input") or {}
    system_prompt, user_prompt = load_task_prompts(cfg, task_id)

    # Re-registration reuses the row (attempt_count++, status -> running).
    task, _created = create_task(
        cfg,
        db,
        task_type=task["task_type"],
        run_id=None,
        input_payload=payload,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        schema_name=task["schema_name"] or f"{task['task_type']}.json",
        model_requested=task["model_requested"],
    )
    overlay = agent_overlay(cfg)
    served = (
        probe_served_model(effective_endpoint(cfg))
        if cfg.raw["pi"]["log_served_model"]
        else None
    )
    return run_task(
        cfg,
        db,
        task=task,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        instruct=task["task_type"] == "grouping",
        model_served=served,
    )


def recovery_sweep(cfg, db: DB) -> dict:
    """Reconcile crash-orphaned state (design doc 11, 8).

    - task ``running`` without ``result.json``  -> ``interrupted``
    - task ``running`` with ``result.json``     -> the recorded status
    - run ``running`` with no finish            -> ``interrupted``
    """
    counts = {"tasks_interrupted": 0, "tasks_reconciled": 0, "runs_interrupted": 0}
    for task in db.find_stale_tasks():
        result_file = tasks_dir(cfg) / task["id"] / "result.json"
        if result_file.is_file():
            try:
                res = json.loads(result_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                res = None
            if res and res.get("status") in ("succeeded", "failed"):
                db.update_task(
                    task["id"],
                    status=res["status"],
                    finished_at=res.get("finished_at") or now_iso(),
                    error=res.get("error"),
                )
                counts["tasks_reconciled"] += 1
                continue
        db.update_task(
            task["id"],
            status="interrupted",
            error="interrupted: no result.json at recovery sweep",
        )
        counts["tasks_interrupted"] += 1
    for run in db.find_stale_runs():
        db.update_run(run["id"], status="interrupted",
                      error="interrupted: no finish at recovery sweep")
        counts["runs_interrupted"] += 1
    return counts
