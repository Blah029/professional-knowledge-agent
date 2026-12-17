"""Case knowledge writer — the only M2 writer into knowledge/ (design 11, 6/10).

The model never writes files. Python renders the validated case JSON into
``knowledge/cases/<case-id>.md`` with a machine header that traces every
knowledge file to its task, model and content hash.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .db import DB, now_iso
from .ids import new_case_id


def case_markdown(
    *,
    case_id: str,
    case: dict,
    group: dict,
    sources_by_id: dict,
    task_id: str,
    model_served: str | None,
    created_at: str,
    content_hash: str,
) -> str:
    c = case
    ctx = c.get("context", {})
    lines = [f"# {c.get('title', 'Untitled case')}", ""]
    lines += [
        "| | |",
        "|---|---|",
        f"| case_id | {case_id} |",
        "| status | draft |",
        f"| episode | {group.get('episode', 'other')} |",
        f"| grouping | {group.get('group_id')} (confidence: {group.get('confidence', 'n/a')}) |",
        f"| sources | {', '.join(group.get('source_ids', []))} |",
        f"| task | {task_id} |",
        f"| model_served | {model_served or 'not probed'} |",
        f"| content_sha256 | {content_hash} |",
        f"| created | {created_at} |",
        "",
        "## Summary",
        "",
        c.get("summary", ""),
        "",
        "## Context",
        "",
        f"- location: {ctx.get('location') or 'unknown'}",
        f"- date: {ctx.get('date') or 'unknown'}",
        f"- people: {', '.join(ctx.get('people', [])) or 'unknown'}",
        "",
        "## Observations",
        "",
    ]
    observations = c.get("observations", [])
    lines += (
        [f"- {o.get('fact')} (source: {o.get('source_id')}, {o.get('confidence')})" for o in observations]
        if observations
        else ["- (none recorded)"]
    )
    lines += ["", "## Technical values", ""]
    values = c.get("technical_values", [])
    if values:
        lines += ["| value | source | verified |", "|---|---|---|"]
        lines += [
            f"| {v.get('value')} | {v.get('source_id')} | {'yes' if v.get('verified') else 'NO — unverified'} |"
            for v in values
        ]
    else:
        lines.append("- (none recorded)")
    lines += ["", "## Issues", ""]
    issues = c.get("issues", [])
    lines += (
        [f"- [{i.get('severity')}] {i.get('issue')} (source: {i.get('source_id')})" for i in issues]
        if issues
        else ["- (none recorded)"]
    )
    lines += [
        "",
        "## Source excerpts (as provided to the analysis task)",
        "",
    ]
    for sid in group.get("source_ids", []):
        s = sources_by_id.get(sid)
        if s is None:
            continue
        excerpt = s.get("text", "").strip()
        if len(excerpt) > 2000:
            excerpt = excerpt[:2000] + "\n[truncated]"
        lines += [f"### {sid} — {s.get('original_name')}", "", "```", excerpt, "```", ""]
    return "\n".join(lines).rstrip() + "\n"


def write_case(
    cfg,
    db: DB,
    *,
    case: dict,
    group: dict,
    sources_by_id: dict,
    task_id: str,
    model_served: str | None,
) -> str:
    """Render and persist a draft case. Returns the case ID."""
    case_id = new_case_id(db)
    created_at = now_iso()
    # The hash covers the final file body; compute markdown in two passes so
    # the header can contain its own hash.
    placeholder = case_markdown(
        case_id=case_id,
        case=case,
        group=group,
        sources_by_id=sources_by_id,
        task_id=task_id,
        model_served=model_served,
        created_at=created_at,
        content_hash="",
    )
    body = placeholder.split("## Source excerpts", 1)[0]
    content_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    markdown = placeholder.replace("| content_sha256 |  |", f"| content_sha256 | {content_hash} |")

    path: Path = cfg.path("cases") / f"{case_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(markdown, encoding="utf-8")
    db.upsert_case(case_id, path.relative_to(cfg.root).as_posix(), "draft", content_hash, created_at)
    for sid in group.get("source_ids", []):
        db.insert_case_source(case_id, sid)
        db.add_related_case(sid, case_id)
    return case_id
