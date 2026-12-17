"""Recovery sweep, task retry and `pk tasks` CLI (design doc 11, 8)."""
from __future__ import annotations

import json

from conftest import SCRIPTS, copy_repo_assets, copy_fixture, enable_pi, make_config, open_db, run_cli, task_rows

import sys

sys.path.insert(0, str(SCRIPTS))

from pklib.config import load_config  # noqa: E402
from pklib.db import DB, now_iso  # noqa: E402
from pklib.tasks import TaskError, recovery_sweep, rerun_task, tasks_dir  # noqa: E402


def test_sweep_marks_orphaned_running_task_interrupted(tmp_path):
    root = tmp_path
    make_config(root)
    cfg = load_config(root)
    db = DB(cfg.path("database"))
    db.insert_task(
        {
            "id": "TASK-20260101-901",
            "task_type": "case_analysis",
            "status": "running",
            "attempt_count": 1,
            "started_at": now_iso(),
        }
    )
    counts = recovery_sweep(cfg, db)
    assert counts["tasks_interrupted"] == 1
    row = db.get_task("TASK-20260101-901")
    assert row["status"] == "interrupted"
    assert "interrupted" in row["error"]
    db.close()


def test_sweep_reconciles_task_with_result_file(tmp_path):
    root = tmp_path
    make_config(root)
    cfg = load_config(root)
    db = DB(cfg.path("database"))
    db.insert_task(
        {
            "id": "TASK-20260101-902",
            "task_type": "grouping",
            "status": "running",
            "attempt_count": 1,
            "started_at": now_iso(),
        }
    )
    tdir = tasks_dir(cfg) / "TASK-20260101-902"
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "result.json").write_text(
        json.dumps({"status": "succeeded", "finished_at": now_iso(), "error": None}),
        encoding="utf-8",
    )
    counts = recovery_sweep(cfg, db)
    assert counts["tasks_reconciled"] == 1
    assert counts["tasks_interrupted"] == 0
    assert db.get_task("TASK-20260101-902")["status"] == "succeeded"
    db.close()


def test_sweep_interrupts_orphaned_run(tmp_path):
    root = tmp_path
    make_config(root)
    cfg = load_config(root)
    db = DB(cfg.path("database"))
    db.start_run("RUN-20260101-901", {"dry_run": False})
    counts = recovery_sweep(cfg, db)
    assert counts["runs_interrupted"] == 1
    row = db.conn.execute(
        "SELECT * FROM runs WHERE id = ?", ("RUN-20260101-901",)
    ).fetchone()
    assert row["status"] == "interrupted"
    db.close()


def test_rerun_requires_failed_or_interrupted(tmp_path):
    root = tmp_path
    make_config(root)
    cfg = load_config(root)
    db = DB(cfg.path("database"))
    db.insert_task(
        {
            "id": "TASK-20260101-903",
            "task_type": "grouping",
            "status": "succeeded",
            "attempt_count": 1,
            "started_at": now_iso(),
        }
    )
    try:
        rerun_task(cfg, db, "TASK-20260101-903")
        assert False, "expected TaskError"
    except TaskError:
        pass
    db.close()


def test_cli_tasks_list_and_retry(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "two_issues.txt")
    copy_repo_assets(project)
    enable_pi(project)

    # First run: the single text source becomes a singleton group -> one case task.
    assert run_cli(project, "process") in (0, 2)
    rows = task_rows(project)
    assert len(rows) == 1
    assert rows[0]["status"] == "succeeded"

    # Force the task into a failed state, then retry it through the CLI.
    db = DB(project / "state" / "processing.sqlite3")
    db.update_task(rows[0]["id"], status="failed", error="simulated crash")
    db.close()
    assert run_cli(project, "tasks", "retry", rows[0]["id"]) == 0
    rows = task_rows(project)
    assert rows[0]["status"] == "succeeded"
    assert rows[0]["attempt_count"] == 2

    # Listing works and shows the task (through the CLI entry point).
    from pk_cli import main

    import os

    old = os.environ.get("PK_ROOT")
    os.environ["PK_ROOT"] = str(project)
    try:
        code = main(["tasks", "list"])
    finally:
        if old is None:
            os.environ.pop("PK_ROOT", None)
        else:
            os.environ["PK_ROOT"] = old
    assert code == 0


def test_sigkill_mid_task_recovery(project, fixtures_dir):
    """A hard kill of the pipeline mid-task leaves a running task row; the
    next run reconciles it and resumes (design doc 11, 8)."""
    import os
    import signal
    import subprocess
    import time

    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "two_issues.txt")
    copy_repo_assets(project)
    enable_pi(project, timeout_seconds=300)

    env = {
        **os.environ,
        "PK_ROOT": str(project),
        "FAKE_PI_CASE_SCENARIO": "timeout",  # hangs inside the worker
    }
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPTS / "pk_cli.py"), "process"],
        env=env,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # Wait until the case task is registered as running.
    row = None
    db_file = project / "state" / "processing.sqlite3"
    deadline = time.time() + 60
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        time.sleep(0.2)
        if not db_file.is_file():
            continue  # the subprocess has not created its state yet
        conn = open_db(project)
        row = conn.execute(
            "SELECT * FROM tasks WHERE task_type = 'case_analysis'"
        ).fetchone()
        conn.close()
        if row is not None and row["status"] == "running":
            break
    assert row is not None and row["status"] == "running"
    task_id = row["id"]

    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    proc.wait()

    # After the crash: no result.json for the orphaned task.
    assert not (project / "staging" / "tasks" / task_id / "result.json").is_file()

    # The next run recovers: task interrupted -> re-attempted in place ->
    # succeeds with the default (non-hanging) scenario, case written.
    assert run_cli(project, "process") in (0, 2)
    rows = [r for r in task_rows(project) if r["id"] == task_id]
    assert len(rows) == 1
    assert rows[0]["status"] == "succeeded"
    assert rows[0]["attempt_count"] == 2
    assert list((project / "knowledge" / "cases").glob("CASE-*.md"))


def test_cli_retry_unknown_task(tmp_path):
    root = tmp_path
    make_config(root)
    # Create an (empty) database so the CLI proceeds to task lookup.
    cfg = load_config(root)
    db = DB(cfg.path("database"))
    db.close()
    assert run_cli(root, "tasks", "retry", "TASK-20260101-001") == 1


def test_cli_retry_refuses_succeeded(tmp_path):
    root = tmp_path
    make_config(root)
    copy_repo_assets(root)
    cfg = load_config(root)
    db = DB(cfg.path("database"))
    db.insert_task(
        {
            "id": "TASK-20260101-904",
            "task_type": "grouping",
            "status": "succeeded",
            "attempt_count": 1,
            "started_at": now_iso(),
        }
    )
    db.close()
    assert run_cli(root, "tasks", "retry", "TASK-20260101-904") == 1
