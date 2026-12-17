"""End-of-run report (spec 07 §4). Printed and saved to logs/reports/."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class RunReport:
    run_id: str
    dry_run: bool = False
    discovered: int = 0
    new_sources: int = 0
    duplicates: int = 0
    extracted: int = 0
    extraction_review: int = 0
    quarantined: int = 0
    skipped_unstable: int = 0
    deferred: int = 0
    failed: int = 0
    new_source_ids: list[str] = field(default_factory=list)
    duplicate_details: list[str] = field(default_factory=list)
    quarantined_details: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Milestone 2 analysis counters (zero when pi.enabled is false).
    tasks_planned: int = 0
    tasks_succeeded: int = 0
    tasks_failed: int = 0
    tasks_reused: int = 0
    tasks_skipped_no_extraction: int = 0
    llm_groups: int = 0
    cases_created: int = 0
    cases_reused: int = 0
    task_ids: list[str] = field(default_factory=list)
    case_ids: list[str] = field(default_factory=list)
    task_status_counts: dict = field(default_factory=dict)
    task_summary: dict = field(default_factory=dict)

    @property
    def has_warnings(self) -> bool:
        return bool(self.warnings or self.skipped_unstable or self.deferred)

    @property
    def has_errors(self) -> bool:
        return bool(self.errors)


def _row(label: str, value) -> str:
    return f"{label + ':':<20}{value}"


def render(report: RunReport) -> str:
    lines = ["Professional Knowledge Processor"]
    mode = " (dry run)" if report.dry_run else ""
    lines.append(f"Run: {report.run_id}{mode}")
    lines.append("")
    lines.append(_row("Discovered", report.discovered))
    lines.append(_row("New sources", report.new_sources))
    lines.append(_row("Duplicates", report.duplicates))
    lines.append(_row("Extracted", report.extracted))
    lines.append(_row("Extraction review", report.extraction_review))
    lines.append(_row("Quarantined", report.quarantined))
    lines.append(_row("Skipped unstable", report.skipped_unstable))
    lines.append(_row("Deferred", report.deferred))
    if report.new_source_ids:
        lines.append("")
        lines.append("New source IDs:")
        lines.extend(f"- {sid}" for sid in report.new_source_ids)
    if report.duplicate_details:
        lines.append("")
        lines.append("Duplicates (known content):")
        lines.extend(f"- {d}" for d in report.duplicate_details)
    if report.quarantined_details:
        lines.append("")
        lines.append("Quarantined (unsupported):")
        lines.extend(f"- {d}" for d in report.quarantined_details)
    if report.tasks_planned or report.cases_created or report.cases_reused:
        lines.append("")
        lines.append("Analysis (Pi worker):")
        lines.append(_row("Groups", report.task_summary.get("groups", 0) if report.task_summary else 0))
        lines.append(_row("LLM groups", report.llm_groups))
        lines.append(_row("Tasks planned", report.tasks_planned))
        lines.append(_row("Tasks succeeded", report.tasks_succeeded))
        lines.append(_row("Tasks failed", report.tasks_failed))
        lines.append(_row("Tasks reused (cached)", report.tasks_reused))
        lines.append(
            _row(
                "Sources skipped (no text)",
                report.tasks_skipped_no_extraction,
            )
        )
        lines.append(_row("Cases created", report.cases_created))
        lines.append(_row("Cases reused", report.cases_reused))
        if report.task_ids:
            lines.extend(f"- {t}" for t in report.task_ids)
        if report.case_ids:
            lines.append("")
            lines.append("Cases:")
            lines.extend(f"- {c}" for c in report.case_ids)
    if report.warnings:
        lines.append("")
        lines.append("Warnings:")
        lines.extend(f"- {w}" for w in report.warnings)
    if report.errors:
        lines.append("")
        lines.append("Errors:")
        lines.extend(f"- {e}" for e in report.errors)
    lines.append("")
    if report.has_errors:
        lines.append("Run completed with errors.")
    elif report.has_warnings:
        lines.append("Run completed with warnings.")
    else:
        lines.append("Run completed.")
    return "\n".join(lines)


def save_report(cfg, report: RunReport) -> Path:
    reports_dir = cfg.path("logs") / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = reports_dir / f"{report.run_id}.txt"
    path.write_text(render(report) + "\n", encoding="utf-8")
    return path
