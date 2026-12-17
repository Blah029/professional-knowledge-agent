#!/usr/bin/env python3
"""pk — Professional Knowledge System CLI.

Commands:
    pk process [--dry-run] [--limit N]   run the pipeline (ingest + analysis)
    pk status                            show config, environment and DB summary
    pk tasks list                        list analysis tasks with status
    pk tasks retry <task-id>             re-run a failed/interrupted task

Exit codes: 0 = clean, 1 = fatal (lock held, configuration error),
2 = completed with warnings or extraction/analysis failures.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pklib import __version__  # noqa: E402
from pklib.config import CONFIG_FILENAME, ConfigError, find_root, load_config  # noqa: E402
from pklib.lock import LockHeld, RunLock  # noqa: E402
from pklib.pipeline import run_process  # noqa: E402
from pklib.report import render  # noqa: E402


def _probe_tool(cmd: list[str]) -> str:
    exe = shutil.which(cmd[0])
    if not exe:
        return "not installed"
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=15)
        first = (out.stderr.decode(errors="replace") or out.stdout.decode(errors="replace")).strip().splitlines()
        return first[0] if first else "installed"
    except (subprocess.TimeoutExpired, OSError):
        return "installed (probe failed)"


def cmd_process(args: argparse.Namespace) -> int:
    try:
        root = find_root()
        cfg = load_config(root)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 1
    try:
        report = run_process(cfg, dry_run=args.dry_run, limit=args.limit)
    except LockHeld as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 1
    print(render(report))
    if report.has_errors:
        return 1
    if report.has_warnings:
        return 2
    return 0


def cmd_tasks(args: argparse.Namespace) -> int:
    try:
        root = find_root()
        cfg = load_config(root)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 1

    import sqlite3

    db_path = cfg.path("database")
    if not db_path.is_file():
        print("no database yet (no run has completed)")
        return 0

    if args.tasks_command == "list":
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT id, task_type, status, attempt_count, model_served,
                   started_at, finished_at, error
            FROM tasks ORDER BY rowid DESC
            """
        ).fetchall()
        conn.close()
        if not rows:
            print("no analysis tasks yet")
            return 0
        for r in rows:
            error = f"  error: {r['error'][:120]}" if r["error"] else ""
            print(
                f"{r['id']}  {r['task_type']:<14} {r['status']:<12} "
                f"attempt={r['attempt_count']}  served={r['model_served'] or '-'}  "
                f"started={r['started_at']}  finished={r['finished_at'] or '-'}{error}"
            )
        return 0

    if args.tasks_command == "retry":
        from pklib.db import DB
        from pklib.tasks import TaskError, rerun_task

        db = DB(db_path)
        try:
            try:
                outcome = rerun_task(cfg, db, args.task_id)
            except TaskError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            task = outcome.task
            print(
                f"{task['id']} {task['status']} "
                f"(attempt {task['attempt_count']}, "
                f"served: {task['model_served'] or 'not probed'})"
            )
            if not outcome.ok:
                print(
                    f"retry failed: {outcome.worker.error or outcome.validation_errors}",
                    file=sys.stderr,
                )
                return 2
            return 0
        finally:
            db.close()

    print(f"unknown tasks command: {args.tasks_command}", file=sys.stderr)
    return 1


def cmd_status(args: argparse.Namespace) -> int:
    try:
        root = find_root()
        cfg = load_config(root)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 1

    import sqlite3

    print("Professional Knowledge System — status")
    print(f"version:        {__version__}")
    print(f"project root:   {cfg.root}")
    print(f"python:         {sys.version.split()[0]} ({sys.executable})")
    print(f"sqlite:         {sqlite3.sqlite_version}")
    print(f"tesseract:      {_probe_tool(['tesseract', '--version'])}")
    print(f"pdftotext:      {_probe_tool(['pdftotext', '-v'])}")
    print()

    lock = RunLock(cfg.path("database").parent)
    try:
        lock.acquire()
        lock_state = "free"
    except LockHeld:
        lock_state = f"HELD ({lock.path})"
    finally:
        lock.release()
    print(f"run lock:       {lock_state}")
    print()

    print("Effective configuration (secrets redacted):")
    print(json.dumps(cfg.effective(), indent=2, ensure_ascii=False))
    print()

    db_path = cfg.path("database")
    if not db_path.is_file():
        print("Database: not created yet (no run has completed)")
        return 0
    from pklib.db import DB

    db = DB(db_path)
    try:
        print(f"Database: {db_path}")
        print(f"runs:             {db.run_count()}")
        counts = db.source_counts_by("source_type")
        print(f"sources by type:  {counts or '{}'}")
        counts = db.source_counts_by("extraction_status")
        print(f"extraction state: {counts or '{}'}")
        last = db.last_run()
        if last:
            print(
                f"last run:         {last['id']} status={last['status']} "
                f"started={last['started_at']} finished={last['finished_at']}"
            )
            if last["summary_json"]:
                summary = json.loads(last["summary_json"])
                for key in (
                    "discovered",
                    "new_sources",
                    "duplicates",
                    "extracted",
                    "extraction_review",
                    "quarantined",
                    "skipped_unstable",
                    "deferred",
                    "failed",
                ):
                    if key in summary:
                        print(f"  {key}: {summary[key]}")
                if "analysis" in summary:
                    a = summary["analysis"]
                    print(
                        f"  analysis:       groups={a['groups']} tasks={a['tasks_planned']} "
                        f"ok={a['tasks_succeeded']} failed={a['tasks_failed']} "
                        f"cases={a['cases_created']}"
                    )
        task_counts = db.task_counts_by("status")
    finally:
        db.close()
    if task_counts:
        print(f"tasks by status:  {task_counts}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pk",
        description="Professional Knowledge System pipeline",
    )
    parser.add_argument("--version", action="version", version=f"pk {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_proc = sub.add_parser("process", help="run the ingestion pipeline")
    p_proc.add_argument("--dry-run", action="store_true", help="preview actions; write nothing")
    p_proc.add_argument("--limit", type=int, default=None, help="process at most N new sources")
    p_proc.set_defaults(func=cmd_process)

    p_status = sub.add_parser("status", help="show configuration, environment and state")
    p_status.set_defaults(func=cmd_status)

    p_tasks = sub.add_parser("tasks", help="inspect and retry analysis tasks")
    tasks_sub = p_tasks.add_subparsers(dest="tasks_command", required=True)
    tasks_sub.add_parser("list", help="list all analysis tasks")
    p_retry = tasks_sub.add_parser("retry", help="re-run a failed or interrupted task")
    p_retry.add_argument("task_id", help="task id, e.g. TASK-20261217-001")
    p_tasks.set_defaults(func=cmd_tasks)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
