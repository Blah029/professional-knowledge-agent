"""Report, manifest, exit codes and Milestone 1 guardrails."""
from __future__ import annotations

import json
from pathlib import Path

from conftest import copy_fixture, run_cli, run_report, sources


def test_report_file_written(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "two_issues.txt")
    assert run_cli(project, "process") == 0
    summary = run_report(project)
    run_id = summary["_id"]
    report_path = project / "logs" / "reports" / f"{run_id}.txt"
    assert report_path.is_file()
    content = report_path.read_text(encoding="utf-8")
    assert run_id in content
    assert "New sources: " in content
    assert "Run completed" in content


def test_manifest_written(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    for name in ("two_issues.txt", "no_date.txt"):
        copy_fixture(fixtures_dir, inbox, name)
    assert run_cli(project, "process") == 0
    summary = run_report(project)
    run_id = summary["_id"]
    manifest_path = project / "staging" / "manifests" / f"{run_id}.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["run_id"] == run_id
    assert set(manifest["source_ids"]) == {r["id"] for r in sources(project)}
    assert len(manifest["extracted_text_paths"]) == 2
    assert all(p.endswith(".txt") for p in manifest["extracted_text_paths"])
    # Manifest fields exist per spec 03 §5.
    for key in ("unprocessed_source_ids", "known_duplicate_source_ids", "warnings"):
        assert key in manifest


def test_exit_code_zero_clean(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "two_issues.txt")
    assert run_cli(project, "process") == 0


def test_exit_code_two_on_warnings(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "scanned.pdf")
    assert run_cli(project, "process") == 2


def test_exit_code_one_on_config_error(tmp_path):
    from conftest import make_config

    make_config(tmp_path)
    (tmp_path / "config.yaml").write_text("bogus: [unclosed")
    assert run_cli(tmp_path, "process") == 1


def test_status_command(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "two_issues.txt")
    assert run_cli(project, "process") == 0
    assert run_cli(project, "status") == 0


def test_worker_guardrails():
    """M1/M2 guardrails: no external network, no stray subprocess, no
    AnythingLLM usage, no hardcoded URLs in the pipeline code."""
    import re

    pklib = Path(__file__).resolve().parents[1] / "scripts" / "pklib"
    forbidden_import = re.compile(
        r"^\s*(import|from)\s+(requests|http\.client|socket|aiohttp)",
        re.MULTILINE,
    )
    urllib_import = re.compile(r"^\s*(import|from)\s+urllib", re.MULTILINE)
    url_literal = re.compile(r"[\"'](https?|wss?)://[^\"']+")
    for py in pklib.glob("*.py"):
        source = py.read_text(encoding="utf-8")
        assert not forbidden_import.search(source), f"{py.name} imports a network module"
        assert not url_literal.search(source), (
            f"{py.name} contains a hardcoded URL (endpoints come from config only)"
        )
        # config.py holds the strict schema keys; db.py holds the reserved
        # index_documents column for Milestone 5. No other module may
        # reference AnythingLLM.
        if py.name not in ("config.py", "db.py"):
            assert "anythingllm" not in source.lower(), (
                f"{py.name} references AnythingLLM before Milestone 5"
            )
        # urllib (local-endpoint probe) lives in the worker module only.
        if py.name != "pi_worker.py":
            assert not urllib_import.search(source), (
                f"{py.name} imports urllib outside pi_worker"
            )
        # subprocess is allowed only where deterministic extractors run and in
        # the worker that supervises pi.
        if py.name not in ("extract.py", "pi_worker.py"):
            assert "subprocess" not in source, (
                f"{py.name} uses subprocess outside extraction/worker"
            )
    # pi is invoked through a configurable executable, never a hardcoded path.
    worker = (pklib / "pi_worker.py").read_text(encoding="utf-8")
    assert 'cfg.raw["pi"]["executable"]' in worker
    assert "/usr/local/bin/pi" not in worker
