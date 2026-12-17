"""Grouping: deterministic pass, LLM pass fallback, pipeline idempotency
(design doc 11, 5.2 and 12 M2.2)."""
from __future__ import annotations

import json

from conftest import SCRIPTS, copy_repo_assets, copy_fixture, enable_pi, make_config, run_cli, run_report, sources, task_rows

import sys

sys.path.insert(0, str(SCRIPTS))

from pklib.grouping import deterministic_groups, singleton_group  # noqa: E402


def _src(sid: str, name: str) -> dict:
    return {"id": sid, "original_name": name, "source_type": "screenshot"}


def test_deterministic_series_rule():
    sources_ = [
        _src("SRC-20260101-aaaaaa", "conversation_a_part1.png"),
        _src("SRC-20260101-bbbbbb", "conversation_a_part2.png"),
        _src("SRC-20260101-cccccc", "conversation_b1.png"),
        _src("SRC-20260101-dddddd", "conversation_b2.png"),
        _src("SRC-20260101-eeeeee", "screenshot_clear.png"),
        _src("SRC-20260101-ffffff", "two_issues.txt"),
    ]
    groups, unassigned = deterministic_groups(sources_)
    by_id = {g["group_id"]: g for g in groups}
    assert set(by_id) == {"GRP-a", "GRP-b"}
    assert by_id["GRP-a"]["source_ids"] == ["SRC-20260101-aaaaaa", "SRC-20260101-bbbbbb"]
    assert by_id["GRP-a"]["episode"] == "conversation"
    assert by_id["GRP-a"]["confidence"] == "high"
    assert by_id["GRP-b"]["source_ids"] == ["SRC-20260101-cccccc", "SRC-20260101-dddddd"]
    assert [s["id"] for s in unassigned] == ["SRC-20260101-eeeeee", "SRC-20260101-ffffff"]


def test_deterministic_repeated_base_rule():
    sources_ = [
        _src("SRC-20260101-111111", "visit_notes_1.txt"),
        _src("SRC-20260101-222222", "visit_notes_2.txt"),
        _src("SRC-20260101-333333", "lone_note.txt"),
    ]
    groups, unassigned = deterministic_groups(sources_)
    assert len(groups) == 1
    assert groups[0]["source_ids"] == ["SRC-20260101-111111", "SRC-20260101-222222"]
    assert [s["id"] for s in unassigned] == ["SRC-20260101-333333"]


def test_singleton_group_shape():
    g = singleton_group(_src("SRC-20260101-555555", "x.png"))
    assert g["source_ids"] == ["SRC-20260101-555555"]
    assert g["confidence"] == "low"


ALL_FIXTURES = (
    "conversation_a_part1.png",
    "conversation_a_part2.png",
    "conversation_b1.png",
    "conversation_b2.png",
    "screenshot_clear.png",
    "screenshot_clear_copy.png",
    "two_issues.txt",
    "no_date.txt",
    "ambiguous_value.txt",
    "injection.txt",
    "text_spec.pdf",
    "scanned.pdf",
)


def test_pipeline_first_run_groups_and_writes_cases(project, fixtures_dir, monkeypatch):
    inbox = project / "inbox" / "incoming"
    for name in ALL_FIXTURES:
        copy_fixture(fixtures_dir, inbox, name)
    copy_repo_assets(project)
    enable_pi(project)

    assert run_cli(project, "process") == 2  # scanned.pdf extraction review warning

    summary = run_report(project)
    # 12 files: screenshot_clear.png and screenshot_clear_copy.png are
    # byte-identical to conversation_a_part1.png -> 10 unique sources.
    assert summary["new_sources"] == 10
    assert summary["duplicates"] == 2
    analysis = summary["analysis"]
    # Deterministic: GRP-a, GRP-b. LLM: the 6 unassigned (fake pi groups all).
    assert analysis["groups"] == 3
    assert analysis["llm_groups"] == 1
    assert analysis["tasks_planned"] == 4  # 1 grouping + 3 case tasks
    assert analysis["tasks_succeeded"] == 4
    assert analysis["tasks_failed"] == 0
    assert analysis["tasks_skipped_no_extraction"] == 1  # scanned.pdf
    assert analysis["cases_created"] == 3

    tasks = task_rows(project)
    assert [t["task_type"] for t in tasks].count("grouping") == 1
    assert [t["task_type"] for t in tasks].count("case_analysis") == 3
    assert all(t["status"] == "succeeded" for t in tasks)

    case_files = sorted((project / "knowledge" / "cases").glob("CASE-*.md"))
    assert len(case_files) == 3
    for f in case_files:
        text = f.read_text(encoding="utf-8")
        assert "| case_id |" in text
        assert "task | TASK-" in text
        assert "## Observations" in text

    # The LLM group case must cite the unassigned sources, including injection.
    joined = " ".join(f.read_text(encoding="utf-8") for f in case_files)
    assert "injection.txt" in joined

    # Manifest lists the tasks and their final statuses.
    manifest = json.loads(
        (project / "staging" / "manifests" / f"{summary['_id']}.json").read_text()
    )
    assert set(manifest["task_ids"]) == {t["id"] for t in tasks}
    assert manifest["task_status_counts"] == {"succeeded": 4}


def test_pipeline_second_run_is_idempotent(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    for name in ALL_FIXTURES:
        copy_fixture(fixtures_dir, inbox, name)
    copy_repo_assets(project)
    enable_pi(project)

    assert run_cli(project, "process") == 2
    first_tasks = task_rows(project)
    first_cases = sorted(f.name for f in (project / "knowledge" / "cases").glob("CASE-*.md"))

    # Second run with the same (now deduplicated) inbox: no new work.
    # Grouping task is cache-reused; cases are found by source set.
    # (Clean exit: no warnings on a no-op run.)
    assert run_cli(project, "process") == 0
    summary = run_report(project)
    assert summary["new_sources"] == 0
    analysis = summary["analysis"]
    assert analysis["tasks_planned"] == 1  # only the grouping task
    assert analysis["tasks_reused"] == 1  # cache hit, no pi invocation
    assert analysis["cases_created"] == 0
    assert analysis["cases_reused"] == 3

    second_tasks = task_rows(project)
    assert len(second_tasks) == len(first_tasks)  # no new task rows
    assert sorted(f.name for f in (project / "knowledge" / "cases").glob("CASE-*.md")) == first_cases


def test_grouping_failure_falls_back_to_singletons(project, fixtures_dir, monkeypatch):
    monkeypatch.setenv("FAKE_PI_GROUPING_SCENARIO", "bad_json")
    inbox = project / "inbox" / "incoming"
    for name in ("two_issues.txt", "no_date.txt", "injection.txt"):
        copy_fixture(fixtures_dir, inbox, name)
    copy_repo_assets(project)
    enable_pi(project)

    assert run_cli(project, "process") in (0, 2)
    summary = run_report(project)
    analysis = summary["analysis"]
    # 3 single-source groups (no deterministic evidence) + 1 failed grouping task.
    assert analysis["tasks_planned"] == 4  # 1 grouping (failed) + 3 cases
    assert analysis["tasks_failed"] == 1
    assert analysis["cases_created"] == 3
    cases = sorted((project / "knowledge" / "cases").glob("CASE-*.md"))
    assert len(cases) == 3
