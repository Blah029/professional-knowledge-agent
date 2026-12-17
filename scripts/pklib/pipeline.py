"""Processing pipeline: discovery → ingest → extract → [analyze] → report.

The analyze stage (Milestone 2) runs only when ``pi.enabled`` is true; with
the Milestone 1 configuration (pi disabled) the pipeline behaves exactly as
before. Every stage result is persisted before the next stage starts, and one
failed item never blocks the independent items (spec 01 §8).

Dry-run semantics: the dry run performs discovery, sniffing, hashing and
dedup lookup only. It writes nothing — no database rows, no archive copies,
no manifest, no log file, and it never invokes the analysis worker.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from .config import Config
from .db import DB, now_iso
from .discovery import Candidate, discover
from .extract import extract_source, verify_archive
from .ids import next_run_id, new_source_id
from .ingest import (
    ALLOWED_MIMES,
    MIME_SOURCE_TYPE,
    archive_copy,
    archive_target,
    hash_file,
    quarantine,
    sniff_mime,
)
from .lock import LockHeld, RunLock
from .manifest import write_manifest
from .report import RunReport, save_report
from .tasks import recovery_sweep


def ensure_dirs(cfg: Config) -> None:
    for key in (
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
    ):
        cfg.path(key).mkdir(parents=True, exist_ok=True)
    (cfg.path("logs") / "reports").mkdir(parents=True, exist_ok=True)
    (cfg.path("staging") / "manifests").mkdir(parents=True, exist_ok=True)
    (cfg.path("staging") / "tasks").mkdir(parents=True, exist_ok=True)
    cfg.path("database").parent.mkdir(parents=True, exist_ok=True)


class _ROView:
    """Read-only access for dry-run dedup lookups (creates nothing)."""

    def __init__(self, path: Path):
        self._conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self._conn.row_factory = sqlite3.Row

    def find_source_by_hash(self, sha256: str):
        return self._conn.execute(
            "SELECT * FROM sources WHERE sha256 = ? ORDER BY ingested_at ASC LIMIT 1",
            (sha256,),
        ).fetchone()

    def close(self) -> None:
        self._conn.close()


def _dedup_lookup(cfg: Config, dry_run: bool):
    db_path = cfg.path("database")
    if dry_run:
        if db_path.is_file():
            return _ROView(db_path)
        return None
    return DB(db_path)


def _process_one(
    cfg: Config, store, cand: Candidate, report: RunReport, dry_run: bool, run_state: dict
) -> None:
    """Ingest one stable inbox file. Updates the report in place.

    ``run_state`` carries the intra-run hash→source-id map so two identical
    files in one batch produce a single source, and a dry-run counter for
    placeholder IDs.
    """
    proc = cfg.raw["processing"]
    max_bytes = int(proc["max_file_size_mb"]) << 20
    if cand.size > max_bytes:
        if dry_run:
            report.quarantined += 1
            report.quarantined_details.append(
                f"{cand.name} (would quarantine: too_large)"
            )
        else:
            dst = quarantine(cand.path, cfg.path("rejected"))
            report.quarantined += 1
            report.quarantined_details.append(f"{cand.name} -> {dst.name} (too_large)")
        return

    mime, sniff_warnings = sniff_mime(cand.path)
    for w in sniff_warnings:
        report.warnings.append(f"{cand.name}: {w}")
    if mime not in ALLOWED_MIMES:
        if dry_run:
            report.quarantined += 1
            report.quarantined_details.append(
                f"{cand.name} (would quarantine: unsupported:{mime})"
            )
        else:
            dst = quarantine(cand.path, cfg.path("rejected"))
            report.quarantined += 1
            report.quarantined_details.append(
                f"{cand.name} -> {dst.name} (unsupported:{mime})"
            )
        return

    source_type = MIME_SOURCE_TYPE[mime]
    sha = hash_file(cand.path)

    existing = store.find_source_by_hash(sha) if store is not None else None
    if existing is None and sha in run_state["seen"]:
        existing = {"id": run_state["seen"][sha]}
    if existing is not None:
        report.duplicates += 1
        report.duplicate_details.append(
            f"{cand.name} == {existing['id']} (sha256 {sha[:12]}…)"
        )
        run_state["dup_ids"].append(existing["id"])
        return

    if dry_run:
        run_state["dry_seq"] += 1
        source_id = f"SRC-dryrun-{run_state['dry_seq']:06d}"
    else:
        source_id = new_source_id(store)
    stored = archive_target(cfg, source_id, cand.name)
    stored_rel = stored.relative_to(cfg.root).as_posix()

    if not dry_run:
        try:
            archive_copy(cand.path, stored)
        except OSError as exc:
            report.failed += 1
            report.errors.append(f"{cand.name}: archive copy failed: {exc}")
            return
        if not verify_archive(stored, sha):
            report.failed += 1
            report.errors.append(f"{cand.name}: archived hash mismatch")
            return

    metadata = {
        "source_id": source_id,
        "original_name": cand.name,
        "stored_path": stored_rel,
        "sha256": sha,
        "mime_type": mime,
        "source_type": source_type,
        "captured_at": None,  # never inferred from mtime (spec 02 §3)
        "file_size_bytes": cand.size,
        "file_mtime_ns": cand.mtime_ns,
        "ingested_at": now_iso(),
        "related_case_ids": [],
    }
    row = {
        "id": source_id,
        "sha256": sha,
        "original_name": cand.name,
        "stored_path": stored_rel,
        "mime_type": mime,
        "source_type": source_type,
        "captured_at": None,
        "ingested_at": metadata["ingested_at"],
        "extraction_status": "pending",
        "extracted_path": None,
        "metadata_json": metadata,
    }
    if not dry_run:
        store.insert_source(row)
    run_state["seen"][sha] = source_id

    report.new_sources += 1
    report.new_source_ids.append(source_id)

    if dry_run:
        return

    result = extract_source(cfg, row, cand.path)
    store.update_source_extraction(
        source_id,
        result["status"],
        result["extracted_path"],
        result["metadata"],
    )
    if result["extracted_path"]:
        run_state["extracted_paths"].append(result["extracted_path"])
    if result["status"] == "complete":
        report.extracted += 1
    elif result["status"] in ("review", "needs_ocr"):
        report.extraction_review += 1
        report.warnings.append(f"{source_id} ({cand.name}): extraction {result['status']}")
    else:
        report.failed += 1
        report.warnings.append(
            f"{source_id} ({cand.name}): extraction failed: "
            + "; ".join(result["metadata"].get("extraction_warnings") or [])
        )


def run_process(cfg: Config, dry_run: bool = False, limit: int | None = None) -> RunReport:
    """Execute the Milestone 1 pipeline and return the report.

    Raises LockHeld if another run holds the lock, and ConfigError for
    configuration problems (checked by the caller).

    The lock protects state changes, so a dry run (which writes nothing, not
    even a lock file) does not take it.
    """
    report = RunReport(run_id="DRYRUN" if dry_run else "RUN-pending")
    if dry_run:
        return _run(cfg, report, dry_run, limit)
    lock = RunLock(cfg.path("database").parent)
    lock.acquire()
    try:
        return _run(cfg, report, dry_run, limit)
    finally:
        lock.release()


def _run(cfg: Config, report: RunReport, dry_run: bool, limit: int | None) -> RunReport:
    proc = cfg.raw["processing"]
    if not dry_run:
        ensure_dirs(cfg)
    store = None
    try:
        store = _dedup_lookup(cfg, dry_run)
        run_state: dict = {
            "seen": {},
            "dry_seq": 0,
            "extracted_paths": [],
            "dup_ids": [],
        }

        result = discover(cfg.path("inbox"), float(proc["stable_file_seconds"]))
        report.discovered = len(result.ready)
        report.skipped_unstable = len(result.unstable)
        for cand in result.unstable:
            report.warnings.append(f"{cand.name}: skipped (unstable during check)")

        ready = result.ready
        effective_limit = limit if limit is not None else int(proc["max_sources_per_run"])
        if len(ready) > effective_limit:
            report.deferred = len(ready) - effective_limit
            ready = ready[:effective_limit]
            report.warnings.append(
                f"{report.deferred} file(s) deferred to next run (limit {effective_limit})"
            )

        db: DB | None = store if isinstance(store, DB) else None
        if not dry_run and db is not None:
            # Reconcile crash-orphaned state before doing new work (design 8).
            # Must happen before start_run so the current run is not treated
            # as an orphan.
            swept = recovery_sweep(cfg, db)
            if swept["tasks_interrupted"] or swept["runs_interrupted"] or swept["tasks_reconciled"]:
                report.warnings.append(
                    "recovery: "
                    f"{swept['tasks_interrupted']} task(s) interrupted, "
                    f"{swept['tasks_reconciled']} reconciled, "
                    f"{swept['runs_interrupted']} run(s) interrupted from previous crash"
                )
            report.run_id = next_run_id(db)
            db.start_run(report.run_id, {"dry_run": dry_run, "limit": limit})

        for cand in ready:
            try:
                _process_one(cfg, store, cand, report, dry_run, run_state)
            except Exception as exc:  # noqa: BLE001 - one failure must not block others
                report.failed += 1
                report.errors.append(f"{cand.name}: {type(exc).__name__}: {exc}")

        if not dry_run and db is not None:
            from .analyze import run_analysis

            if cfg.raw["pi"]["enabled"]:
                try:
                    analysis = run_analysis(cfg, db, report)
                    report.task_summary = analysis
                except Exception as exc:  # noqa: BLE001 - stage must not kill the run
                    report.failed += 1
                    report.errors.append(f"analysis stage: {type(exc).__name__}: {exc}")

            write_manifest(
                cfg,
                report.run_id,
                source_ids=list(report.new_source_ids),
                extracted_text_paths=list(run_state["extracted_paths"]),
                unprocessed_source_ids=[c.name for c in result.unstable],
                known_duplicate_source_ids=list(run_state["dup_ids"]),
                warnings=list(report.warnings),
                task_ids=list(report.task_ids),
                task_status_counts=dict(report.task_status_counts),
            )
            status = (
                "failed"
                if report.has_errors
                else "completed_with_warnings" if report.has_warnings else "completed"
            )
            summary = {
                "discovered": report.discovered,
                "new_sources": report.new_sources,
                "duplicates": report.duplicates,
                "extracted": report.extracted,
                "extraction_review": report.extraction_review,
                "quarantined": report.quarantined,
                "skipped_unstable": report.skipped_unstable,
                "deferred": report.deferred,
                "failed": report.failed,
                "new_source_ids": report.new_source_ids,
                "warnings": report.warnings,
                "errors": report.errors,
            }
            if cfg.raw["pi"]["enabled"]:
                summary["analysis"] = {
                    "groups": report.task_summary.get("groups") if report.task_summary else 0,
                    "llm_groups": report.llm_groups,
                    "tasks_planned": report.tasks_planned,
                    "tasks_succeeded": report.tasks_succeeded,
                    "tasks_failed": report.tasks_failed,
                    "tasks_reused": report.tasks_reused,
                    "tasks_skipped_no_extraction": report.tasks_skipped_no_extraction,
                    "cases_created": report.cases_created,
                    "cases_reused": report.cases_reused,
                }
            db.finish_run(report.run_id, status, summary)

        if not dry_run:
            save_report(cfg, report)
        return report
    finally:
        if store is not None:
            store.close()
