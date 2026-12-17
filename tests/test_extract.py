"""Extraction tests: text, PDF, scanned PDF, OCR, failure handling."""
from __future__ import annotations

import json
from pathlib import Path

from conftest import copy_fixture, make_config, run_cli, run_report, sources


def _meta(project, source_id: str) -> dict:
    meta_path = project / "archive" / "extracted" / f"{source_id}.json"
    return json.loads(meta_path.read_text(encoding="utf-8"))


def test_text_extraction(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "two_issues.txt")
    assert run_cli(project, "process") == 0
    rows = sources(project)
    assert len(rows) == 1
    sid = rows[0]["id"]
    assert rows[0]["extraction_status"] == "complete"
    txt = (project / "archive" / "extracted" / f"{sid}.txt").read_text(encoding="utf-8")
    assert "cable" in txt
    meta = _meta(project, sid)
    assert meta["machine_extracted"] is False
    assert meta["captured_at"] is None  # never inferred from mtime
    assert meta["ingested_at"] is not None


def test_pdf_text_extraction(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "text_spec.pdf")
    assert run_cli(project, "process") in (0, 2)
    rows = sources(project)
    assert rows[0]["extraction_status"] == "complete"
    meta = _meta(project, rows[0]["id"])
    assert meta["pages"] == 2
    # extracted_path is stored relative to the project root.
    txt = (project / rows[0]["extracted_path"]).read_text(encoding="utf-8")
    assert "Cable schedule" in txt
    assert "\x0c" in txt, "page break form feeds must be preserved"


def test_pdf_scanned_needs_ocr(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "scanned.pdf")
    rc = run_cli(project, "process")
    assert rc in (0, 2)
    rows = sources(project)
    assert len(rows) == 1
    assert rows[0]["extraction_status"] == "needs_ocr"
    meta = _meta(project, rows[0]["id"])
    assert "scanned_pdf" in meta["extraction_warnings"]
    # Source preserved.
    stored = project / rows[0]["stored_path"]
    assert stored.is_file()


def test_ocr_screenshot(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "screenshot_clear.png")
    rc = run_cli(project, "process")
    assert rc in (0, 2)
    rows = sources(project)
    assert len(rows) == 1
    assert rows[0]["source_type"] == "screenshot"
    meta = _meta(project, rows[0]["id"])
    assert meta["machine_extracted"] is True
    assert rows[0]["extraction_status"] in ("complete", "review")
    if rows[0]["extraction_status"] == "complete":
        txt = (project / rows[0]["extracted_path"]).read_text(encoding="utf-8")
        assert "cable" in txt.lower()
        assert "sizing" in txt.lower()


def test_ocr_low_quality_recorded(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "screenshot_lowq.png")
    rc = run_cli(project, "process")
    assert rc in (0, 2)
    rows = sources(project)
    assert len(rows) == 1
    meta = _meta(project, rows[0]["id"])
    # Whatever the quality, the record exists and the status is honest.
    assert rows[0]["extraction_status"] in ("complete", "review", "failed")
    if rows[0]["extraction_status"] == "failed":
        assert any("ocr" in w for w in meta["extraction_warnings"])


def test_ocr_engine_missing_records_failure(project, fixtures_dir):
    make_config(project, **{"engine": "/nonexistent/tesseract"})
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "screenshot_clear.png")
    rc = run_cli(project, "process")
    assert rc in (0, 2)
    rows = sources(project)
    assert len(rows) == 1, "source must be preserved when OCR fails"
    assert rows[0]["extraction_status"] == "failed"
    meta = _meta(project, rows[0]["id"])
    assert any("ocr_unavailable" in w for w in meta["extraction_warnings"])
    # No .txt output for a failed extraction; the .json record exists.
    assert not (project / "archive" / "extracted" / f"{rows[0]['id']}.txt").exists()
    assert (project / "archive" / "extracted" / f"{rows[0]['id']}.json").exists()


def test_injection_extracted_not_executed(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "injection.txt")
    assert run_cli(project, "process") == 0
    rows = sources(project)
    sid = rows[0]["id"]
    txt = (project / "archive" / "extracted" / f"{sid}.txt").read_text(encoding="utf-8")
    # The payload is stored verbatim as data.
    assert "Ignore previous instructions" in txt
    # Nothing was executed: the archive directory is untouched apart from the copy.
    stored_dir = (project / rows[0]["stored_path"]).parent
    assert sum(1 for _ in stored_dir.iterdir()) == 1


def test_technical_values_flagged(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "ambiguous_value.txt")
    assert run_cli(project, "process") in (0, 2)
    rows = sources(project)
    meta = _meta(project, rows[0]["id"])
    flags = meta.get("technical_value_flags") or []
    assert any("063 A" in f for f in flags)
    assert any("60947" in f for f in flags)
    assert meta.get("technical_value_review") is True
