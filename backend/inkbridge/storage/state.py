"""SQLite sync state and history (SY-01..SY-03). One file, no server."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    sync_key           TEXT PRIMARY KEY,
    notebook_file_id   TEXT NOT NULL,
    page_id            TEXT NOT NULL,
    notebook_rel_path  TEXT NOT NULL,
    page_index         INTEGER NOT NULL,
    content_hash       TEXT NOT NULL,
    notion_page_id     TEXT NOT NULL,
    notion_last_edited TEXT,
    transcript_source  TEXT,
    synced_at          TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    created     INTEGER DEFAULT 0,
    updated     INTEGER DEFAULT 0,
    skipped     INTEGER DEFAULT 0,
    conflicts   INTEGER DEFAULT 0,
    errors      INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id   INTEGER NOT NULL REFERENCES runs(id),
    at       TEXT NOT NULL,
    sync_key TEXT NOT NULL,
    action   TEXT NOT NULL,
    detail   TEXT
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class PageState:
    sync_key: str
    content_hash: str
    notion_page_id: str
    notion_last_edited: str | None


class StateStore:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def get(self, sync_key: str) -> PageState | None:
        row = self.db.execute(
            "SELECT sync_key, content_hash, notion_page_id, notion_last_edited"
            " FROM pages WHERE sync_key = ?",
            (sync_key,),
        ).fetchone()
        return PageState(**dict(row)) if row else None

    def upsert(self, page, notion_page_id: str, notion_last_edited: str | None, source: str):
        self.db.execute(
            """INSERT INTO pages VALUES (?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(sync_key) DO UPDATE SET
                 notebook_rel_path=excluded.notebook_rel_path,
                 page_index=excluded.page_index,
                 content_hash=excluded.content_hash,
                 notion_page_id=excluded.notion_page_id,
                 notion_last_edited=excluded.notion_last_edited,
                 transcript_source=excluded.transcript_source,
                 synced_at=excluded.synced_at""",
            (
                page.sync_key,
                page.notebook_file_id,
                page.page_id,
                page.notebook_rel_path,
                page.page_index,
                page.content_hash,
                notion_page_id,
                notion_last_edited,
                source,
                _now(),
            ),
        )
        self.db.commit()

    def count_pages(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM pages").fetchone()[0]

    def start_run(self) -> int:
        cur = self.db.execute("INSERT INTO runs (started_at) VALUES (?)", (_now(),))
        self.db.commit()
        return cur.lastrowid

    def log(self, run_id: int, sync_key: str, action: str, detail: str | None = None) -> None:
        self.db.execute(
            "INSERT INTO events (run_id, at, sync_key, action, detail) VALUES (?,?,?,?,?)",
            (run_id, _now(), sync_key, action, detail),
        )
        self.db.commit()

    def finish_run(self, run_id: int, summary) -> None:
        self.db.execute(
            "UPDATE runs SET finished_at=?, created=?, updated=?, skipped=?, conflicts=?, errors=?"
            " WHERE id=?",
            (
                _now(),
                summary.created,
                summary.updated,
                summary.skipped,
                summary.conflicts,
                summary.errors,
                run_id,
            ),
        )
        self.db.commit()

    def recent_runs(self, limit: int = 20) -> list[dict]:
        rows = self.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
