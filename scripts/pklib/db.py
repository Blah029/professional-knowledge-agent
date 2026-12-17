"""SQLite operational state store (spec 02 §8).

SQLite is the operational state store, not the content archive. Case content
lives in Markdown; the database records state, identity and cross-references.
All state changes happen inside explicit transactions and are committed
per-source so an interrupted run keeps every completed stage.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

SCHEMA_VERSION = 2

# Incremental migrations, applied in order after the base schema.
# Each entry is (column, ddl); existing columns are skipped so an
# interrupted migration can be re-run.
MIGRATIONS: dict[int, list[tuple[str, str]]] = {
    2: [
        ("input_hash", "ALTER TABLE tasks ADD COLUMN input_hash TEXT"),
        ("prompt_path", "ALTER TABLE tasks ADD COLUMN prompt_path TEXT"),
        ("result_path", "ALTER TABLE tasks ADD COLUMN result_path TEXT"),
        ("schema_name", "ALTER TABLE tasks ADD COLUMN schema_name TEXT"),
        ("model_requested", "ALTER TABLE tasks ADD COLUMN model_requested TEXT"),
        ("model_served", "ALTER TABLE tasks ADD COLUMN model_served TEXT"),
        ("usage_json", "ALTER TABLE tasks ADD COLUMN usage_json TEXT"),
    ],
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sources (
    id                TEXT PRIMARY KEY,
    sha256            TEXT NOT NULL,
    original_name     TEXT NOT NULL,
    stored_path       TEXT NOT NULL,
    mime_type         TEXT NOT NULL,
    source_type       TEXT NOT NULL,
    captured_at       TEXT,
    ingested_at       TEXT NOT NULL,
    extraction_status TEXT NOT NULL DEFAULT 'pending',
    extracted_path    TEXT,
    metadata_json     TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sources_sha ON sources (sha256);

CREATE TABLE IF NOT EXISTS runs (
    id          TEXT PRIMARY KEY,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT NOT NULL DEFAULT 'running',
    options_json TEXT,
    summary_json TEXT,
    error       TEXT
);

CREATE TABLE IF NOT EXISTS tasks (
    id           TEXT PRIMARY KEY,
    run_id       TEXT,
    task_type    TEXT,
    input_path   TEXT,
    output_path  TEXT,
    status       TEXT NOT NULL DEFAULT 'pending',
    attempt_count INTEGER NOT NULL DEFAULT 0,
    started_at   TEXT,
    finished_at  TEXT,
    error        TEXT
);

CREATE TABLE IF NOT EXISTS source_relations (
    source_id        TEXT NOT NULL,
    related_source_id TEXT NOT NULL,
    relation_type    TEXT NOT NULL,
    confidence       TEXT,
    created_by       TEXT,
    PRIMARY KEY (source_id, related_source_id)
);

CREATE TABLE IF NOT EXISTS cases (
    id           TEXT PRIMARY KEY,
    path         TEXT,
    status       TEXT,
    content_hash TEXT,
    created_at   TEXT,
    updated_at   TEXT
);

CREATE TABLE IF NOT EXISTS case_sources (
    case_id    TEXT NOT NULL,
    source_id  TEXT NOT NULL,
    PRIMARY KEY (case_id, source_id)
);

CREATE TABLE IF NOT EXISTS index_documents (
    knowledge_id       TEXT NOT NULL,
    workspace_slug     TEXT NOT NULL,
    document_path      TEXT,
    content_hash       TEXT,
    anythingllm_doc_path TEXT,
    indexed_at         TEXT,
    status             TEXT,
    last_error         TEXT,
    PRIMARY KEY (knowledge_id, workspace_slug)
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def _table_columns(self, table: str) -> set[str]:
        return {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}

    def _migrate(self) -> None:
        with self.conn:
            self.conn.executescript(SCHEMA)
            row = self.conn.execute(
                "SELECT MAX(version) AS v FROM schema_migrations"
            ).fetchone()
            applied = row["v"] or 0
            if applied < 1:
                self.conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (1, now_iso()),
                )
                applied = 1
            for version in sorted(MIGRATIONS):
                if applied >= version:
                    continue
                columns = self._table_columns("tasks")
                for column, ddl in MIGRATIONS[version]:
                    if column not in columns:
                        self.conn.execute(ddl)
                        columns.add(column)
                self.conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                    (version, now_iso()),
                )

    # --- sources ---------------------------------------------------------
    def source_exists(self, source_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM sources WHERE id = ?", (source_id,)
        ).fetchone()
        return row is not None

    def find_source_by_hash(self, sha256: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM sources WHERE sha256 = ? ORDER BY ingested_at ASC LIMIT 1",
            (sha256,),
        ).fetchone()

    def insert_source(self, row: dict[str, Any]) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO sources (
                    id, sha256, original_name, stored_path, mime_type,
                    source_type, captured_at, ingested_at, extraction_status,
                    extracted_path, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row["id"],
                    row["sha256"],
                    row["original_name"],
                    row["stored_path"],
                    row["mime_type"],
                    row["source_type"],
                    row.get("captured_at"),
                    row["ingested_at"],
                    row.get("extraction_status", "pending"),
                    row.get("extracted_path"),
                    json.dumps(row.get("metadata_json"), ensure_ascii=False)
                    if row.get("metadata_json") is not None
                    else None,
                ),
            )

    def update_source_extraction(
        self,
        source_id: str,
        extraction_status: str,
        extracted_path: Optional[str] = None,
        metadata_json: Optional[dict] = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE sources
                SET extraction_status = ?,
                    extracted_path = COALESCE(?, extracted_path),
                    metadata_json = COALESCE(?, metadata_json)
                WHERE id = ?
                """,
                (
                    extraction_status,
                    extracted_path,
                    json.dumps(metadata_json, ensure_ascii=False)
                    if metadata_json is not None
                    else None,
                    source_id,
                ),
            )

    def source_counts_by(self, column: str) -> dict[str, int]:
        rows = self.conn.execute(
            f"SELECT {column} AS k, COUNT(*) AS n FROM sources GROUP BY {column}"  # noqa: S608
        ).fetchall()
        return {r["k"] or "NULL": r["n"] for r in rows}

    # --- runs -------------------------------------------------------------
    def start_run(self, run_id: str, options: dict) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO runs (id, started_at, status, options_json) VALUES (?, ?, 'running', ?)",
                (run_id, now_iso(), json.dumps(options, ensure_ascii=False)),
            )

    def finish_run(
        self,
        run_id: str,
        status: str,
        summary: dict,
        error: Optional[str] = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE runs
                SET finished_at = ?, status = ?, summary_json = ?, error = ?
                WHERE id = ?
                """,
                (
                    now_iso(),
                    status,
                    json.dumps(summary, ensure_ascii=False),
                    error,
                    run_id,
                ),
            )

    def run_count_for_day(self, stamp: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM runs WHERE substr(id, 5, 8) = ?", (stamp,)
        ).fetchone()
        return int(row["n"])

    def last_run(self) -> Optional[sqlite3.Row]:
        # rowid orders runs monotonically even when started_at ties on the
        # same second.
        return self.conn.execute("SELECT * FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()

    def run_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) AS n FROM runs").fetchone()["n"])

    def find_stale_runs(self):
        return self.conn.execute(
            "SELECT * FROM runs WHERE status = 'running' ORDER BY rowid"
        ).fetchall()

    def update_run(self, run_id: str, status: str, error: Optional[str] = None) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE runs
                SET finished_at = COALESCE(finished_at, ?), status = ?,
                    error = COALESCE(?, error)
                WHERE id = ?
                """,
                (now_iso(), status, error, run_id),
            )

    # --- tasks (Milestone 2) -------------------------------------------------
    def insert_task(self, t: dict[str, Any]) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO tasks (
                    id, run_id, task_type, input_path, output_path, status,
                    attempt_count, started_at, input_hash, prompt_path,
                    result_path, schema_name, model_requested
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    t["id"],
                    t.get("run_id"),
                    t.get("task_type"),
                    t.get("input_path"),
                    t.get("output_path"),
                    t.get("status", "pending"),
                    int(t.get("attempt_count", 0)),
                    t.get("started_at"),
                    t.get("input_hash"),
                    t.get("prompt_path"),
                    t.get("result_path"),
                    t.get("schema_name"),
                    t.get("model_requested"),
                ),
            )

    def update_task(self, task_id: str, **fields: Any) -> None:
        allowed = {
            "run_id", "task_type", "input_path", "output_path", "status",
            "attempt_count", "started_at", "finished_at", "error", "input_hash",
            "prompt_path", "result_path", "schema_name", "model_requested",
            "model_served", "usage_json",
        }
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown task column(s): {sorted(unknown)}")
        sets = ", ".join(f"{key} = ?" for key in fields)
        with self.conn:
            self.conn.execute(
                f"UPDATE tasks SET {sets} WHERE id = ?",  # noqa: S608
                (*fields.values(), task_id),
            )

    def get_task(self, task_id: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()

    def find_task_by_input(self, task_type: str, input_hash: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            """
            SELECT * FROM tasks
            WHERE task_type = ? AND input_hash = ?
            ORDER BY rowid DESC LIMIT 1
            """,
            (task_type, input_hash),
        ).fetchone()

    def find_stale_tasks(self):
        return self.conn.execute(
            "SELECT * FROM tasks WHERE status = 'running' ORDER BY rowid"
        ).fetchall()

    def task_count_for_day(self, stamp: str) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE substr(id, 6, 8) = ?", (stamp,)
        ).fetchone()
        return int(row["n"])

    def task_counts_by(self, column: str) -> dict[str, int]:
        rows = self.conn.execute(
            f"SELECT {column} AS k, COUNT(*) AS n FROM tasks GROUP BY {column}"  # noqa: S608
        ).fetchall()
        return {r["k"] or "NULL": r["n"] for r in rows}

    # --- cases (Milestone 2 writer) -------------------------------------------
    def source_count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) AS n FROM sources").fetchone()["n"])

    def case_exists(self, case_id: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM cases WHERE id = ?", (case_id,)
        ).fetchone() is not None

    def upsert_case(
        self,
        case_id: str,
        path: str,
        status: str,
        content_hash: str,
        when: str,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO cases (id, path, status, content_hash, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    path = excluded.path,
                    status = excluded.status,
                    content_hash = excluded.content_hash,
                    updated_at = excluded.updated_at
                """,
                (case_id, path, status, content_hash, when, when),
            )

    def insert_case_source(self, case_id: str, source_id: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO case_sources (case_id, source_id) VALUES (?, ?)",
                (case_id, source_id),
            )

    def find_case_for_sources(self, source_ids: list[str]) -> Optional[str]:
        """Case whose source set exactly equals `source_ids`, if any."""
        if not source_ids:
            return None
        marks = ", ".join("?" for _ in source_ids)
        row = self.conn.execute(
            f"""
            SELECT c.id AS id FROM cases c
            JOIN case_sources cs ON cs.case_id = c.id
            WHERE cs.source_id IN ({marks})
            GROUP BY c.id
            HAVING COUNT(DISTINCT cs.source_id) = ?
            ORDER BY c.created_at ASC
            LIMIT 1
            """,
            (*source_ids, len(source_ids)),
        ).fetchone()
        return row["id"] if row else None

    def add_related_case(self, source_id: str, case_id: str) -> None:
        row = self.conn.execute(
            "SELECT metadata_json FROM sources WHERE id = ?", (source_id,)
        ).fetchone()
        if row is None:
            return
        meta = json.loads(row["metadata_json"]) if row["metadata_json"] else {}
        related = meta.setdefault("related_case_ids", [])
        if case_id not in related:
            related.append(case_id)
        with self.conn:
            self.conn.execute(
                "UPDATE sources SET metadata_json = ? WHERE id = ?",
                (json.dumps(meta, ensure_ascii=False), source_id),
            )

    def close(self) -> None:
        self.conn.close()
