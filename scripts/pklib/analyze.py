"""Milestone 2 analysis stage: grouping + case analysis (design doc 11, 5.2).

Runs inside the normal ``process`` run, under the same lock, between
extraction and the manifest. Only sources whose extraction produced usable
text are eligible; everything the stage persists goes through the task
protocol (staging/tasks) and the case writer (knowledge/cases).
"""
from __future__ import annotations

import json

from .db import DB
from .grouping import deterministic_groups, filter_llm_groups, singleton_group
from .knowledge import write_case
from .pi_worker import (
    agent_overlay,
    effective_endpoint,
    probe_served_model,
    resolve_model,
)
from .prompts import load_template, render
from .report import RunReport
from .tasks import create_task, run_task, task_success_obj
from .validate import extract_json

#: Extraction statuses whose text may feed an analysis task.
ELIGIBLE_STATUSES = ("complete", "review")


def eligible_sources(cfg, db: DB) -> tuple[list[dict], int]:
    """Sources with usable extracted text.

    Returns ``(eligible, skipped_no_extraction)``.
    """
    max_chars = int(cfg.raw["processing"]["max_chars_per_source"])
    rows = db.conn.execute(
        f"""
        SELECT * FROM sources
        WHERE extraction_status IN ({', '.join('?' for _ in ELIGIBLE_STATUSES)})
        ORDER BY ingested_at ASC
        """,
        ELIGIBLE_STATUSES,
    ).fetchall()
    eligible = []
    for row in rows:
        text = ""
        if row["extracted_path"]:
            p = cfg.root / row["extracted_path"]
            if p.is_file():
                text = p.read_text(encoding="utf-8", errors="replace")[:max_chars]
        if not text.strip():
            continue
        eligible.append(
            {
                "id": row["id"],
                "original_name": row["original_name"],
                "source_type": row["source_type"],
                "text": text,
            }
        )
    skipped = max(0, db.source_count() - len(rows))
    return eligible, skipped


def _format_sources(sources: list[dict], max_chars: int) -> str:
    parts = []
    for s in sources:
        parts.append(
            f"### source_id: {s['id']}\n"
            f"name: {s['original_name']}\n"
            f"type: {s['source_type']}\n\n"
            f"```\n{s['text'][:max_chars]}\n```"
        )
    return "\n\n".join(parts)


def _fit_to_budget(cfg, sources: list[dict]) -> list[dict]:
    """Shrink per-source excerpts so the whole task fits max_chars_per_task."""
    proc = cfg.raw["processing"]
    budget = int(proc["max_chars_per_task"])
    per_source = int(proc["max_chars_per_source"])
    while True:
        fitted = [
            {**s, "text": s["text"][:per_source]} for s in sources
        ]
        if len(_format_sources(fitted, per_source).encode("utf-8")) <= budget:
            return fitted
        per_source //= 2
        if per_source < 400:
            # Still over: drop lowest-value tail sources until it fits.
            keep = [dict(s) for s in sources]
            while keep and len(_format_sources(keep, per_source).encode("utf-8")) > budget:
                keep.pop()
            return keep


def _llm_grouping(
    cfg,
    db: DB,
    report: RunReport,
    sources: list[dict],
    served: str | None,
    overlay,
) -> list[dict]:
    """Group ambiguous sources with the cheap instruct model; [] on failure."""
    allowed = {s["id"] for s in sources}
    schema = (cfg.root / "schemas" / "grouping.json").read_text(encoding="utf-8")
    system_prompt = render(load_template(cfg, "grouping.md"), {"schema": schema})
    user_prompt = "Group these source excerpts into work episodes.\n\n" + _format_sources(
        sources, int(cfg.raw["processing"]["max_chars_per_source"])
    )
    payload = {
        "kind": "grouping",
        "sources": [
            {"id": s["id"], "name": s["original_name"], "type": s["source_type"]}
            for s in sorted(sources, key=lambda s: s["id"])
        ],
    }
    model_requested = resolve_model(cfg, overlay, instruct=True)
    report.tasks_planned += 1
    task, created = create_task(
        cfg,
        db,
        task_type="grouping",
        run_id=report.run_id,
        input_payload=payload,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        schema_name="grouping.json",
        model_requested=model_requested,
    )
    report.task_ids.append(task["id"])
    if not created:
        report.tasks_reused += 1
        obj = task_success_obj(cfg, task)
        if obj is None:
            return []
    else:
        outcome = run_task(
            cfg, db, task=task, system_prompt=system_prompt,
            user_prompt=user_prompt, instruct=True, model_served=served,
        )
        if not outcome.ok:
            report.tasks_failed += 1
            report.warnings.append(
                f"grouping task {task['id']} failed: "
                f"{outcome.worker.error or 'validation: ' + '; '.join(outcome.validation_errors[:3])}"
            )
            return []
        obj = outcome.obj
        report.tasks_succeeded += 1
    groups = filter_llm_groups(obj, allowed)
    report.llm_groups += len(groups)
    return groups


def _run_case_task(
    cfg,
    db: DB,
    report: RunReport,
    group: dict,
    sources: list[dict],
    served: str | None,
    overlay,
) -> None:
    if not sources:
        return
    existing_case = db.find_case_for_sources(group["source_ids"])
    if existing_case:
        report.cases_reused += 1
        return

    fitted = _fit_to_budget(cfg, sources)
    if not fitted:
        report.warnings.append(f"group {group['group_id']}: no source fits the task budget")
        return
    payload = {
        "kind": "case",
        "group_id": group["group_id"],
        "episode": group["episode"],
        "source_ids": [s["id"] for s in fitted],
        "source_texts": {s["id"]: s["text"][: int(cfg.raw["processing"]["max_chars_per_source"])] for s in fitted},
    }
    schema = (cfg.root / "schemas" / "case_analysis.json").read_text(encoding="utf-8")
    system_prompt = render(load_template(cfg, "case_analysis.md"), {"schema": schema})
    group_lines = [
        f"group_id: {group['group_id']}",
        f"episode: {group['episode']}",
        f"confidence: {group.get('confidence', 'n/a')}",
        f"rationale: {group.get('rationale', '')}",
    ]
    user_prompt = (
        "Analyze this work episode.\n\n"
        + "\n".join(group_lines)
        + "\n\nSources:\n\n"
        + _format_sources(fitted, int(cfg.raw["processing"]["max_chars_per_source"]))
    )
    model_requested = resolve_model(cfg, overlay, instruct=False)
    sources_by_id = {s["id"]: s for s in fitted}

    report.tasks_planned += 1
    task, created = create_task(
        cfg,
        db,
        task_type="case_analysis",
        run_id=report.run_id,
        input_payload=payload,
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        schema_name="case_analysis.json",
        model_requested=model_requested,
    )
    report.task_ids.append(task["id"])

    case_obj = None
    if created:
        outcome = run_task(
            cfg, db, task=task, system_prompt=system_prompt,
            user_prompt=user_prompt, instruct=False, model_served=served,
        )
        if outcome.ok:
            case_obj = outcome.obj
            report.tasks_succeeded += 1
        else:
            report.tasks_failed += 1
            report.warnings.append(
                f"case task {task['id']} (group {group['group_id']}) failed: "
                f"{outcome.worker.error or 'validation: ' + '; '.join(outcome.validation_errors[:3])}"
            )
            return
    else:
        report.tasks_reused += 1
        case_obj = task_success_obj(cfg, task)
        if case_obj is None:
            report.warnings.append(f"case task {task['id']}: cached output no longer usable")
            return

    # The case covers exactly the sources that fit the task budget.
    write_group = {**group, "source_ids": [s["id"] for s in fitted]}
    case_id = write_case(
        cfg,
        db,
        case=case_obj["case"],
        group=write_group,
        sources_by_id=sources_by_id,
        task_id=task["id"],
        model_served=served,
    )
    report.cases_created += 1
    report.case_ids.append(f"{case_id} (group {group['group_id']}, task {task['id']})")


def run_analysis(cfg, db: DB, report: RunReport) -> dict:
    """The full M2 analysis stage. Returns a summary dict for the run summary."""
    pi = cfg.raw["pi"]
    eligible, skipped = eligible_sources(cfg, db)
    report.tasks_skipped_no_extraction += skipped

    if not eligible:
        return {"groups": 0, "llm_groups": 0, "cases": 0, "cases_reused": 0}

    overlay = agent_overlay(cfg)
    served = probe_served_model(effective_endpoint(cfg)) if pi["log_served_model"] else None

    groups, unassigned = deterministic_groups(eligible)
    by_id = {s["id"]: s for s in eligible}

    if len(unassigned) >= 2:
        llm_groups = _llm_grouping(cfg, db, report, unassigned, served, overlay)
        placed = {sid for g in llm_groups for sid in g["source_ids"]}
        groups.extend(llm_groups)
        groups.extend(singleton_group(by_id[sid]) for sid in sorted(set(s["id"] for s in unassigned) - placed))
    else:
        groups.extend(singleton_group(s) for s in unassigned)

    for group in groups:
        members = [by_id[sid] for sid in group["source_ids"] if sid in by_id]
        _run_case_task(cfg, db, report, group, members, served, overlay)

    report.task_status_counts = db.task_counts_by("status")
    return {
        "groups": len(groups),
        "llm_groups": report.llm_groups,
        "cases": report.cases_created,
        "cases_reused": report.cases_reused,
    }
