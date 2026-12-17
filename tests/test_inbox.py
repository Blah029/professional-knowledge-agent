"""Inbox, dedup, stability, dry-run, idempotency and lock tests."""
from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
from pathlib import Path

from conftest import copy_fixture, make_config, run_cli, run_report, sources


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_stable_file_ingested(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "two_issues.txt")
    before = _sha(inbox / "two_issues.txt")

    rc = run_cli(project, "process")
    assert rc == 0, "clean run must exit 0"

    rows = sources(project)
    assert len(rows) == 1
    assert rows[0]["source_type"] == "text"
    assert rows[0]["extraction_status"] == "complete"
    # Inbox original untouched.
    assert _sha(inbox / "two_issues.txt") == before
    # Immutable archive copy exists and matches.
    stored = project / rows[0]["stored_path"]
    assert stored.is_file()
    assert _sha(stored) == before


def test_unstable_file_skipped(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "two_issues.txt", as_name="unstable.txt")

    def grow():
        time.sleep(0.05)  # after the first stat, before the second
        with open(inbox / "unstable.txt", "ab") as fh:
            fh.write(b"extra line appended during copy\n")

    t = threading.Thread(target=grow)
    t.start()
    rc = run_cli(project, "process")
    t.join()

    assert rc == 2, "skipped unstable file is a warning, not an error"
    assert len(sources(project)) == 0
    summary = run_report(project)
    assert summary.get("skipped_unstable") == 1


def test_identical_bytes_same_run_single_source(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "screenshot_clear.png")
    copy_fixture(fixtures_dir, inbox, "screenshot_clear_copy.png")
    rc = run_cli(project, "process")
    assert rc in (0, 2)
    rows = sources(project)
    assert len(rows) == 1, "identical bytes in one batch must yield one source"


def test_duplicate_not_recreated(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "two_issues.txt")
    run_cli(project, "process")
    count_after_first = len(sources(project))
    assert count_after_first == 1

    # Same bytes, different name.
    copy_fixture(fixtures_dir, inbox, "two_issues.txt", as_name="copy_of_it.txt")
    rc = run_cli(project, "process")
    assert rc == 0

    rows = sources(project)
    assert len(rows) == 1
    assert rows[0]["sha256"] == _sha(inbox / "copy_of_it.txt")
    summary = run_report(project)
    # Both inbox files now match the archived content.
    assert summary["duplicates"] == 2
    assert summary["new_sources"] == 0


def test_unsupported_quarantined(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    # A minimal zip (not a valid docx, but the MIME will not be on the allowlist).
    (inbox / "notes.docx").write_bytes(
        b"PK\x03\x04" + b"\x00" * 20
    )
    rc = run_cli(project, "process")
    assert rc == 0

    assert not (inbox / "notes.docx").exists()
    rejected = project / "inbox" / "rejected"
    assert any(p.name.startswith("notes.docx") for p in rejected.iterdir())
    assert len(sources(project)) == 0


def test_too_large_quarantined(project):
    inbox = project / "inbox" / "incoming"
    big = inbox / "big.pdf"
    with open(big, "wb") as fh:
        fh.write(b"%PDF-1.4\n")
        fh.seek(101 * 1024 * 1024)
        fh.write(b"\x00")
    rc = run_cli(project, "process")
    assert rc == 0
    assert not big.exists()
    assert len(sources(project)) == 0


def test_limit_defers(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    for name in ("two_issues.txt", "no_date.txt", "ambiguous_value.txt"):
        copy_fixture(fixtures_dir, inbox, name)
    rc = run_cli(project, "process", "--limit", "1")
    assert rc == 2, "deferral is reported as a warning"
    assert len(sources(project)) == 1
    summary = run_report(project)
    assert summary["deferred"] == 2
    # Remaining files still in inbox for the next run.
    assert (inbox / "no_date.txt").exists()


def test_dry_run_zero_writes(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "two_issues.txt")
    rc = run_cli(project, "process", "--dry-run")
    assert rc in (0, 2)

    assert not (project / "state").exists(), "dry run must not create state/"
    assert not (project / "archive" / "sources").exists()
    assert not (project / "staging").exists()
    assert not (project / "logs").exists()
    # Inbox intact.
    assert (inbox / "two_issues.txt").exists()


def test_dry_run_reports_duplicates(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "two_issues.txt")
    run_cli(project, "process")
    # New inbox file identical to the already-archived one.
    copy_fixture(fixtures_dir, inbox, "two_issues.txt", as_name="again.txt")
    rc = run_cli(project, "process", "--dry-run")
    assert rc in (0, 2)
    # Nothing written; DB unchanged.
    assert len(sources(project)) == 1


def test_rerun_idempotent(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    for name in ("two_issues.txt", "no_date.txt", "text_spec.pdf"):
        copy_fixture(fixtures_dir, inbox, name)
    assert run_cli(project, "process") == 0
    first = len(sources(project))
    assert first == 3
    archive_files = [str(p) for p in (project / "archive").rglob("*") if p.is_file()]

    # Second run with the same inbox (files remain by configuration).
    assert run_cli(project, "process") == 0
    assert len(sources(project)) == first
    archive_files_after = [str(p) for p in (project / "archive").rglob("*") if p.is_file()]
    assert sorted(archive_files) == sorted(archive_files_after)

    runs = []
    conn = sqlite3.connect(str(project / "state" / "processing.sqlite3"))
    for row in conn.execute("SELECT id FROM runs"):
        runs.append(row[0])
    conn.close()
    assert len(runs) == 2
    summary = run_report(project)
    assert summary["duplicates"] == 3
    assert summary["new_sources"] == 0


def test_originals_unchanged(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    for name in ("two_issues.txt", "screenshot_clear.png", "text_spec.pdf"):
        copy_fixture(fixtures_dir, inbox, name)
    before = {p.name: _sha(p) for p in inbox.iterdir()}
    assert run_cli(project, "process") == 0
    after = {p.name: _sha(p) for p in inbox.iterdir()}
    assert before == after


def test_concurrent_run_blocked(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "two_issues.txt")
    assert run_cli(project, "process") == 0  # creates state/

    from pklib.lock import RunLock

    lock = RunLock(project / "state")
    lock.acquire()
    try:
        assert run_cli(project, "process") == 1
    finally:
        lock.release()


def test_hidden_and_tmp_ignored(project, fixtures_dir):
    inbox = project / "inbox" / "incoming"
    copy_fixture(fixtures_dir, inbox, "two_issues.txt")
    (inbox / ".DS_Store").write_bytes(b"x")
    (inbox / "two_issues.txt.swp").write_bytes(b"y")
    rc = run_cli(project, "process")
    assert rc == 0
    rows = sources(project)
    assert len(rows) == 1
    # Ignored files remain in the inbox.
    assert (inbox / ".DS_Store").exists()
    assert (inbox / "two_issues.txt.swp").exists()
