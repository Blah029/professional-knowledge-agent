"""Daily run manifest (spec 03 §5).

The manifest is the boundary of the run: files that arrive after discovery
are left for the next run.
"""
from __future__ import annotations

import json
from pathlib import Path

from .db import now_iso


def write_manifest(
    cfg,
    run_id: str,
    source_ids: list[str],
    extracted_text_paths: list[str],
    unprocessed_source_ids: list[str],
    known_duplicate_source_ids: list[str],
    warnings: list[str],
    task_ids: list[str] | None = None,
    task_status_counts: dict | None = None,
) -> Path:
    manifest_dir = cfg.path("staging") / "manifests"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    path = manifest_dir / f"{run_id}.json"
    payload = {
        "run_id": run_id,
        "created_at": now_iso(),
        "source_ids": source_ids,
        "extracted_text_paths": extracted_text_paths,
        "unprocessed_source_ids": unprocessed_source_ids,
        "known_duplicate_source_ids": known_duplicate_source_ids,
        "warnings": warnings,
    }
    if task_ids is not None:
        payload["task_ids"] = task_ids
    if task_status_counts is not None:
        payload["task_status_counts"] = task_status_counts
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
