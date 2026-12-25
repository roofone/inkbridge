"""SQLite sync state and history (SY-01..SY-03). One file, no server."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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
CREATE TABLE IF NOT EXISTS files (
    source_id   TEXT PRIMARY KEY,
    rel_path    TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    complete    INTEGER NOT NULL DEFAULT 0,
    attempts    INTEGER NOT NULL DEFAULT 0,
    retry_at    TEXT,
    last_error  TEXT,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notebooks (
    file_id        TEXT PRIMARY KEY,
    notion_page_id TEXT NOT NULL,
    meta_hash      TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sent_pages (
    notion_page_id     TEXT PRIMARY KEY,
    title              TEXT NOT NULL,
    via                TEXT NOT NULL,
    status             TEXT NOT NULL,          -- active | removed | released
    drive_file_id      TEXT,
    file_name          TEXT,
    version            INTEGER NOT NULL DEFAULT 0,
    content_hash       TEXT,
    notion_last_edited TEXT,
    sent_at            TEXT,
    last_error         TEXT,
    updated_at         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sent_files (
    drive_file_id  TEXT PRIMARY KEY,
    notion_page_id TEXT NOT NULL,
    file_name      TEXT NOT NULL,
    version        INTEGER NOT NULL,
    content_hash   TEXT NOT NULL,
    notion_edited  TEXT NOT NULL,
    pdf_pages      INTEGER NOT NULL,
    page_map       TEXT NOT NULL,              -- JSON {pdf page: [[block id, y pt], ...]}
    snapshot       TEXT NOT NULL,              -- JSON [[block id, type, text], ...]
    sent_at        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id        TEXT PRIMARY KEY,
    sync_key       TEXT NOT NULL,
    notion_page_id TEXT NOT NULL,
    done           INTEGER NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transcripts (
    sync_key     TEXT PRIMARY KEY,
    content_hash TEXT NOT NULL,
    markdown     TEXT NOT NULL,
    source       TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mark_files (
    drive_file_id  TEXT PRIMARY KEY,           -- the PDF this annotation file belongs to
    mark_file_id   TEXT,
    fingerprint    TEXT NOT NULL,              -- md5 of the .mark last read in full
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mark_pages (
    drive_file_id  TEXT NOT NULL,
    pdf_page       INTEGER NOT NULL,
    ink_png        BLOB NOT NULL,              -- ink already turned into proposals
    updated_at     TEXT NOT NULL,
    PRIMARY KEY (drive_file_id, pdf_page)
);
CREATE TABLE IF NOT EXISTS proposals (
    row_id         TEXT PRIMARY KEY,           -- the Proposed edits row in Notion
    drive_file_id  TEXT NOT NULL,
    pdf_page       INTEGER NOT NULL,
    notion_page_id TEXT NOT NULL,
    block_id       TEXT,
    action         TEXT NOT NULL,
    printed        TEXT NOT NULL,
    status         TEXT NOT NULL,              -- New | Applied | Auto-applied | Dismissed | Undone | Conflict | Failed
    result         TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cleanups (
    sync_key       TEXT PRIMARY KEY,           -- the page to rewrite in the font (ADR 0013)
    content_hash   TEXT NOT NULL,              -- the page version that was asked for
    via            TEXT NOT NULL,              -- mark (circled c on the page) | notion (box)
    status         TEXT NOT NULL,              -- pending | done | failed
    detail         TEXT,
    requested_at   TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cleaned (
    out_key      TEXT PRIMARY KEY,             -- the clean page: the page itself, or the page added
    original_key TEXT NOT NULL,                -- the page that was marked
    mode         TEXT NOT NULL,                -- replaced (in place) | added (after the original)
    archive      TEXT,                         -- name of the archived notebook in "Original"
    status       TEXT NOT NULL,                -- live | undone
    cleaned_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS undos (
    sync_key     TEXT PRIMARY KEY,             -- the page whose clean-up to undo
    via          TEXT NOT NULL,                -- mark (circled u on the page) | notion (box)
    status       TEXT NOT NULL,                -- pending | done | failed
    detail       TEXT,
    requested_at TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS page_texts (
    sync_key     TEXT PRIMARY KEY,             -- last transcript of a per-page record
    content_hash TEXT NOT NULL,
    markdown     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS filed_pages (
    file_key           TEXT NOT NULL,          -- the sent_files row: "filed:<Drive id>:<PAGEID>"
    pdf_page           INTEGER NOT NULL,       -- printed page it shows (1-based)
    notebook_source_id TEXT NOT NULL,          -- the notebook's Drive file ID
    notebook_file_id   TEXT NOT NULL,          -- its FILE_ID (what pages.notebook_file_id holds)
    page_id            TEXT NOT NULL,          -- the PAGEID InkBridge added (ADR 0014)
    filed_at           TEXT NOT NULL,
    PRIMARY KEY (file_key, pdf_page)
);
CREATE TABLE IF NOT EXISTS split_pages (
    sync_key           TEXT PRIMARY KEY,       -- a page of a notebook split by heading
    section_key        TEXT NOT NULL,          -- the section record it is kept on (the first)
    notebook_file_id   TEXT NOT NULL,
    page_id            TEXT NOT NULL,
    notebook_rel_path  TEXT NOT NULL,
    page_index         INTEGER NOT NULL,
    content_hash       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS calendar_pages (
    sync_key  TEXT PRIMARY KEY,                -- a page already looked at for appointments
    text_hash TEXT NOT NULL                    -- of the transcript that was read (ADR 0016)
);
CREATE TABLE IF NOT EXISTS calendar_events (
    event_id   TEXT NOT NULL,                  -- Google Calendar event ID
    sync_key   TEXT NOT NULL,                  -- the page it is written on
    title      TEXT NOT NULL,
    start      TEXT NOT NULL,                  -- as InkBridge last wrote or found it
    end        TEXT NOT NULL,
    all_day    INTEGER NOT NULL,
    status     TEXT NOT NULL,                  -- added | existing (not ours) | deleted
    updated_at TEXT NOT NULL,
    PRIMARY KEY (event_id, sync_key)
);
-- Weekly review pages (ADR 0017), and what each of their lines stands for: `sources` is a
-- JSON list of Tasks rows (actions) or synced pages; `original` the line as first printed;
-- `text` and `done` how it read when last carried back.
CREATE TABLE IF NOT EXISTS weekly_pages (
  page_id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS weekly_items (
  block_id TEXT PRIMARY KEY,
  page_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  sources TEXT NOT NULL,
  original TEXT NOT NULL,
  text TEXT NOT NULL,
  done INTEGER NOT NULL DEFAULT 0
);
-- Claude's notes (ADR 0018): the version of each record already looked at, whether its page
-- asks for notes with a circled ?, and the notes last written with a hash of the text they
-- were written for.
CREATE TABLE IF NOT EXISTS note_pages (
  sync_key TEXT PRIMARY KEY,
  seen_hash TEXT,
  asked INTEGER NOT NULL DEFAULT 0,
  text_hash TEXT,
  notes TEXT NOT NULL DEFAULT '[]'
);
-- A page's hash once Claude's notes were added to it on the tablet, and the hash it had.
CREATE TABLE IF NOT EXISTS page_aliases (
  page_hash TEXT PRIMARY KEY,
  same_as TEXT NOT NULL
);
-- Record texts read back from Notion, for records whose transcript isn't kept here.
CREATE TABLE IF NOT EXISTS record_texts (
  sync_key TEXT PRIMARY KEY,
  content_hash TEXT NOT NULL,
  markdown TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

# Columns added after the first release, applied to existing state DBs on open.
MIGRATIONS = {
    # Claude's notes on the tablet (ADR 0018): NULL (to do) | done | failed: <why>, and the PAGEID
    # of the page with the circled ? (a section record can span pages).
    "note_pages": {"tablet": "TEXT", "tablet_page": "TEXT"},
    # Clean-up style (ADR 0013): layout (keep the page's layout) | restructure (reorganise).
    "cleanups": {"style": "TEXT NOT NULL DEFAULT 'layout'",
                 "retranscribe": "INTEGER NOT NULL DEFAULT 0"},
    "pages": {"meta_hash": "TEXT"},
    # 1 when the saved transcript ends with the page's clean-up mark lines (split notebooks).
    "transcripts": {"marks_kept": "INTEGER NOT NULL DEFAULT 0"},
    "files": {"meta_version": "INTEGER NOT NULL DEFAULT 0"},
    # Todoist (see sync/todoist.py). created_at is NULL for rows saved before it existed.
    "tasks": {
        "created_at": "TEXT",
        "text": "TEXT",  # the checkbox's words, to know it again when they are read differently
        "todoist_id": "TEXT",
        "todoist_status": "TEXT",  # open | done (last state both sides agreed) | skipped | gone
    },
    # Filing into notebooks (ADR 0014): the notebook's rel_path, "" or NULL for the PDF folder.
    "sent_pages": {"target": "TEXT"},
    # Auto-apply and undo (ADR 0012).
    "proposals": {
        "undo": "TEXT",          # JSON: how to put the block back (ReviewBoard.undo)
        "applied_text": "TEXT",  # the Proposed text the page now carries
    },
}

# Bump when PageRecord gains a tag column. Files synced under an older version are re-read once
# (a download and parse, no transcription) so their Notion tag columns get backfilled.
META_VERSION = 4  # 1: Keywords/Folder/Starred. 2: link to the Notebooks database.
# 3: Page number kept current, and pages removed from a notebook found on the first pass.
# 4: clean-up marks on pages of notebooks split by heading.

# Failed files are retried after BASE * 2**(attempts-1) seconds, capped.
RETRY_BASE_SECONDS = 300
RETRY_MAX_SECONDS = 6 * 3600


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class PageState:
    sync_key: str
    content_hash: str
    notion_page_id: str
    notion_last_edited: str | None
    meta_hash: str | None = None


@dataclass(frozen=True)
class FileState:
    source_id: str
    fingerprint: str
    complete: bool
    attempts: int
    retry_at: str | None
    meta_version: int = 0
    rel_path: str = ""


@dataclass(frozen=True)
class SentPage:
    notion_page_id: str
    title: str
    via: str
    status: str
    drive_file_id: str | None
    file_name: str | None
    version: int
    content_hash: str | None
    notion_last_edited: str | None
    sent_at: str | None
    last_error: str | None
    target: str | None = None  # notebook rel_path it was filed into; None = the PDF folder


class StateStore:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # The watcher writes while the HTTP status endpoint reads from another connection.
        self.db = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        for table, columns in MIGRATIONS.items():
            have = {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for name, decl in columns.items():
                if name not in have:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        self.db.commit()

    def get(self, sync_key: str) -> PageState | None:
        row = self.db.execute(
            "SELECT sync_key, content_hash, notion_page_id, notion_last_edited, meta_hash"
            " FROM pages WHERE sync_key = ?",
            (sync_key,),
        ).fetchone()
        return PageState(**dict(row)) if row else None

    def upsert(
        self,
        page,
        notion_page_id: str,
        notion_last_edited: str | None,
        source: str,
        tag_hash: str | None = None,
    ):
        self.db.execute(
            """INSERT INTO pages (sync_key, notebook_file_id, page_id, notebook_rel_path,
                 page_index, content_hash, notion_page_id, notion_last_edited,
                 transcript_source, synced_at, meta_hash)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(sync_key) DO UPDATE SET
                 meta_hash=excluded.meta_hash,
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
                tag_hash or page.meta_hash,
            ),
        )
        # A page with a record of its own isn't kept on a section's (its notebook was split).
        self.db.execute("DELETE FROM split_pages WHERE sync_key = ?", (page.sync_key,))
        self.db.commit()

    def tags_updated(
        self, page, notion_last_edited: str | None, tag_hash: str | None = None
    ) -> None:
        """Record a tag-only Notion write (content and transcript unchanged)."""
        self.db.execute(
            "UPDATE pages SET meta_hash=?, notion_last_edited=?, notebook_rel_path=?, synced_at=?"
            " WHERE sync_key=?",
            (
                tag_hash or page.meta_hash,
                notion_last_edited,
                page.notebook_rel_path,
                _now(),
                page.sync_key,
            ),
        )
        self.db.commit()

    # --- notebooks (rows in the Notion Notebooks database) ---------------------------
    def get_notebook(self, file_id: str) -> tuple[str, str] | None:
        """(notion_page_id, meta_hash) of the notebook's Notion row, if InkBridge made one."""
        row = self.db.execute(
            "SELECT notion_page_id, meta_hash FROM notebooks WHERE file_id = ?", (file_id,)
        ).fetchone()
        return (row["notion_page_id"], row["meta_hash"]) if row else None

    def save_notebook(self, file_id: str, notion_page_id: str, meta_hash: str) -> None:
        self.db.execute(
            """INSERT INTO notebooks VALUES (?,?,?,?)
               ON CONFLICT(file_id) DO UPDATE SET notion_page_id=excluded.notion_page_id,
                 meta_hash=excluded.meta_hash, updated_at=excluded.updated_at""",
            (file_id, notion_page_id, meta_hash, _now()),
        )
        self.db.commit()

    # --- page transcripts (kept for notebooks split by heading) -----------------------
    def get_transcript(self, sync_key: str, content_hash: str) -> tuple[str, str] | None:
        """(markdown, source) if this exact page version was transcribed before."""
        row = self.db.execute(
            "SELECT markdown, source FROM transcripts WHERE sync_key = ? AND content_hash = ?",
            (sync_key, content_hash),
        ).fetchone()
        return (row[0], row[1]) if row else None

    def save_transcript(self, sync_key: str, content_hash: str, markdown: str, source: str,
                        marks_kept: bool = False):
        self.db.execute(
            """INSERT INTO transcripts (sync_key, content_hash, markdown, source, updated_at,
                                        marks_kept)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(sync_key) DO UPDATE SET content_hash=excluded.content_hash,
                 markdown=excluded.markdown, source=excluded.source,
                 updated_at=excluded.updated_at, marks_kept=excluded.marks_kept""",
            (sync_key, content_hash, markdown, source, _now(), int(marks_kept)),
        )
        self.db.commit()

    def transcript_lacks_marks(self, sync_key: str, since: str) -> bool:
        """True for a transcript saved at or after `since` without its clean-up marks (saved
        before split notebooks kept them): it is read again once, in case it has one."""
        row = self.db.execute(
            "SELECT marks_kept, updated_at FROM transcripts WHERE sync_key = ?", (sync_key,)
        ).fetchone()
        return bool(row) and not row["marks_kept"] and row["updated_at"] >= since

    def save_split_page(self, page, section_key: str) -> None:
        """A page of a split notebook and the section record that holds it, so a clean-up of
        the page can archive its original there."""
        self.db.execute(
            """INSERT INTO split_pages VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(sync_key) DO UPDATE SET section_key=excluded.section_key,
                 notebook_rel_path=excluded.notebook_rel_path,
                 page_index=excluded.page_index, content_hash=excluded.content_hash""",
            (page.sync_key, section_key, page.notebook_file_id, page.page_id,
             page.notebook_rel_path, page.page_index, page.content_hash),
        )
        self.db.commit()

    def record_key(self, sync_key: str) -> str:
        """The record a page is kept on: its own, or its section's in a split notebook."""
        row = self.db.execute(
            "SELECT section_key FROM split_pages WHERE sync_key = ?", (sync_key,)
        ).fetchone()
        return row[0] if row else sync_key

    def delete_page(self, sync_key: str) -> None:
        self.db.execute("DELETE FROM pages WHERE sync_key = ?", (sync_key,))
        self.db.execute("DELETE FROM split_pages WHERE section_key = ?", (sync_key,))
        self.db.commit()

    def moved_page(self, page) -> dict | None:
        """The record of this tablet page under another notebook, if there is one. The tablet
        keeps a page's PAGEID when it is moved to another notebook, so this finds a move."""
        if page.page_id.startswith("index-"):  # no PAGEID: can't tell pages apart
            return None
        row = self.db.execute(
            "SELECT sync_key, notebook_file_id, notebook_rel_path, notion_page_id,"
            " notion_last_edited FROM pages WHERE page_id = ? AND notebook_file_id != ?"
            " ORDER BY synced_at DESC LIMIT 1",
            (page.page_id, page.notebook_file_id),
        ).fetchone()
        return dict(row) if row else None

    def rekey(self, old_key: str, page) -> None:
        """Hand a record (and its stored transcript and task rows) to the page's new notebook.
        The tag hash is cleared so the next step rewrites the Notion columns."""
        new_key = page.sync_key
        with self.db:  # all of it or nothing
            self.db.execute(
                "UPDATE pages SET sync_key=?, notebook_file_id=?, notebook_rel_path=?,"
                " page_index=?, meta_hash='' WHERE sync_key=?",
                (new_key, page.notebook_file_id, page.notebook_rel_path, page.page_index, old_key),
            )
            for table in ("transcripts", "cleanups", "page_texts", "undos", "calendar_pages",
                          "calendar_events", "note_pages", "record_texts"):
                self.db.execute(f"UPDATE OR REPLACE {table} SET sync_key=? WHERE sync_key=?",
                                (new_key, old_key))
            for column in ("out_key", "original_key"):  # so its clean-up can still be undone
                self.db.execute(f"UPDATE OR REPLACE cleaned SET {column}=? WHERE {column}=?",
                                (new_key, old_key))
            self.db.execute(
                "UPDATE tasks SET task_id = ? || substr(task_id, ?), sync_key = ?"
                " WHERE sync_key = ?",
                (new_key, len(old_key) + 1, new_key, old_key),
            )

    def page_files(self) -> list[tuple[str, str, str]]:
        """(sync key, notebook FILE_ID, notebook path) of every record."""
        rows = self.db.execute(
            "SELECT sync_key, notebook_file_id, notebook_rel_path FROM pages"
        ).fetchall()
        return [tuple(r) for r in rows]

    def set_file_path(self, file_id: str, rel_path: str) -> None:
        """Where the notebook is now, on all its records (also ones left alone in a conflict)."""
        self.db.execute(
            "UPDATE pages SET notebook_rel_path = ? WHERE notebook_file_id = ?", (rel_path, file_id)
        )
        self.db.execute(
            "UPDATE split_pages SET notebook_rel_path = ? WHERE notebook_file_id = ?",
            (rel_path, file_id),
        )
        self.db.commit()

    def forget_page(self, sync_key: str) -> None:
        """Stop tracking a record (it stays in Notion), with its transcript and task rows."""
        for table in ("pages", "transcripts", "tasks", "cleanups", "page_texts", "undos",
                      "split_pages", "calendar_pages", "note_pages", "record_texts"):
            self.db.execute(f"DELETE FROM {table} WHERE sync_key = ?", (sync_key,))
        self.db.execute("DELETE FROM split_pages WHERE section_key = ?", (sync_key,))
        self.db.commit()

    def keys_for_file(self, file_id: str) -> list[str]:
        rows = self.db.execute(
            "SELECT sync_key FROM pages WHERE notebook_file_id = ?", (file_id,)
        ).fetchall()
        return [r[0] for r in rows]

    # --- tasks (rows in the Notion Tasks database) ------------------------------------
    def task_texts(self, sync_key: str) -> dict[str, str | None]:
        """task_id -> its words (None for rows from before they were kept)."""
        return {r["task_id"]: r["text"] for r in self.db.execute(
            "SELECT task_id, text FROM tasks WHERE sync_key = ?", (sync_key,))}

    def reword_task(self, old_id: str, new_id: str, text: str) -> None:
        """The same checkbox, read with other words: it keeps its row and Todoist task."""
        self.db.execute("UPDATE tasks SET task_id = ?, text = ? WHERE task_id = ?",
                        (new_id, text, old_id))
        self.db.commit()

    def get_tasks(self, sync_key: str) -> dict[str, tuple[str, bool]]:
        """task_id -> (notion_page_id, done as last written from the tablet)."""
        rows = self.db.execute(
            "SELECT task_id, notion_page_id, done FROM tasks WHERE sync_key = ?", (sync_key,)
        ).fetchall()
        return {r["task_id"]: (r["notion_page_id"], bool(r["done"])) for r in rows}

    def save_task(self, task_id: str, sync_key: str, notion_page_id: str, done: bool,
                  text: str | None = None) -> None:
        now = _now()
        self.db.execute(
            """INSERT INTO tasks (task_id, sync_key, notion_page_id, done, updated_at, created_at,
                                  text)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(task_id) DO UPDATE SET notion_page_id=excluded.notion_page_id,
                 done=excluded.done, updated_at=excluded.updated_at,
                 text=COALESCE(excluded.text, text)""",
            (task_id, sync_key, notion_page_id, int(done), now, now, text),
        )
        self.db.commit()

    def todoist_tasks(self) -> list[sqlite3.Row]:
        """Every Tasks row with its Todoist link, oldest first."""
        return self.db.execute(
            """SELECT task_id, notion_page_id, created_at, todoist_id, todoist_status
               FROM tasks ORDER BY COALESCE(created_at, updated_at), task_id"""
        ).fetchall()

    def set_todoist(self, task_id: str, todoist_id: str | None, status: str) -> None:
        self.db.execute(
            "UPDATE tasks SET todoist_id = ?, todoist_status = ? WHERE task_id = ?",
            (todoist_id, status, task_id),
        )
        self.db.commit()

    def synced_pages(self) -> list[tuple[str, str, str | None]]:
        rows = self.db.execute(
            "SELECT sync_key, notion_page_id, notion_last_edited FROM pages ORDER BY sync_key"
        ).fetchall()
        return [(r[0], r[1], r[2]) for r in rows]

    def set_last_edited(self, sync_key: str, notion_last_edited: str | None) -> None:
        self.db.execute(
            "UPDATE pages SET notion_last_edited=? WHERE sync_key=?", (notion_last_edited, sync_key)
        )
        self.db.commit()

    def count_pages(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM pages").fetchone()[0]

    def start_run(self) -> int:
        cur = self.db.execute("INSERT INTO runs (started_at) VALUES (?)", (_now(),))
        self.db.commit()
        if cur.lastrowid % 500 == 0:
            self.prune()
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

    def prune(self, now: datetime | None = None) -> None:
        """Drop old history: runs after a month, events after half a year."""
        now = now or datetime.now(UTC)
        for table, column, days in (("runs", "started_at", 30), ("events", "at", 180)):
            self.db.execute(f"DELETE FROM {table} WHERE {column} < ?",
                            ((now - timedelta(days=days)).isoformat(),))
        self.db.commit()

    def last_progress(self) -> str | None:
        """When InkBridge last got something done (each page read, written or cleaned counts)."""
        row = self.db.execute(
            "SELECT at FROM events WHERE action != 'error' ORDER BY id DESC LIMIT 1").fetchone()
        return row[0] if row else None

    def recent_runs(self, limit: int = 20) -> list[dict]:
        rows = self.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # --- per-file progress (skip unchanged files without downloading them) ------
    def get_file(self, source_id: str) -> FileState | None:
        row = self.db.execute(
            "SELECT source_id, fingerprint, complete, attempts, retry_at, meta_version, rel_path"
            " FROM files"
            " WHERE source_id = ?",
            (source_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["complete"] = bool(d["complete"])
        return FileState(**d)

    def invalidate_files(self) -> None:
        """Make the next run read every file again (pages with unchanged ink still skip)."""
        self.db.execute("UPDATE files SET fingerprint = ''")
        self.db.commit()

    def file_done(self, nb) -> None:
        self.db.execute(
            """INSERT INTO files (source_id, rel_path, fingerprint, complete, attempts, updated_at,
                 meta_version)
               VALUES (?,?,?,1,0,?,?)
               ON CONFLICT(source_id) DO UPDATE SET rel_path=excluded.rel_path,
                 fingerprint=excluded.fingerprint, complete=1, attempts=0, retry_at=NULL,
                 last_error=NULL, updated_at=excluded.updated_at,
                 meta_version=excluded.meta_version""",
            (nb.key, nb.rel_path, nb.fingerprint, _now(), META_VERSION),
        )
        self.db.commit()

    def file_failed(self, nb, error: str, now: datetime | None = None) -> None:
        prev = self.get_file(nb.key)
        attempts = (prev.attempts if prev and prev.fingerprint == nb.fingerprint else 0) + 1
        delay = min(RETRY_BASE_SECONDS * 2 ** (attempts - 1), RETRY_MAX_SECONDS)
        retry_at = ((now or datetime.now(UTC)) + timedelta(seconds=delay)).isoformat()
        self.db.execute(
            """INSERT INTO files (source_id, rel_path, fingerprint, complete, attempts, retry_at,
                 last_error, updated_at)
               VALUES (?,?,?,0,?,?,?,?)
               ON CONFLICT(source_id) DO UPDATE SET rel_path=excluded.rel_path,
                 fingerprint=excluded.fingerprint, complete=0, attempts=excluded.attempts,
                 retry_at=excluded.retry_at, last_error=excluded.last_error,
                 updated_at=excluded.updated_at""",
            (nb.key, nb.rel_path, nb.fingerprint, attempts, retry_at, error[:1000], _now()),
        )
        self.db.commit()

    def keep_files(self, source_ids: set[str]) -> None:
        """Forget files no longer on Drive (deleted, or replaced by another of the same name)."""
        gone = [(r[0],) for r in self.db.execute("SELECT source_id FROM files")
                if r[0] not in source_ids]
        if gone:
            self.db.executemany("DELETE FROM files WHERE source_id = ?", gone)
            self.db.commit()

    def failing_files(self) -> list[dict]:
        rows = self.db.execute(
            "SELECT rel_path, attempts, retry_at, last_error FROM files WHERE complete = 0"
            " ORDER BY updated_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    # --- Notion -> Supernote (Phase 3) ---------------------------------------------
    _SENT_COLS = (
        "notion_page_id, title, via, status, drive_file_id, file_name, version, content_hash,"
        " notion_last_edited, sent_at, last_error, target"
    )

    def get_sent(self, notion_page_id: str) -> SentPage | None:
        row = self.db.execute(
            f"SELECT {self._SENT_COLS} FROM sent_pages WHERE notion_page_id = ?",
            (notion_page_id,),
        ).fetchone()
        return SentPage(**dict(row)) if row else None

    def sent_pages(self, status: str | None = None) -> list[SentPage]:
        q = f"SELECT {self._SENT_COLS} FROM sent_pages"
        args: tuple = ()
        if status:
            q, args = q + " WHERE status = ?", (status,)
        return [SentPage(**dict(r)) for r in self.db.execute(q + " ORDER BY updated_at DESC", args)]

    def save_sent(self, p: SentPage) -> None:
        values = (*(getattr(p, c.strip()) for c in self._SENT_COLS.split(",")), _now())
        self.db.execute(
            f"INSERT OR REPLACE INTO sent_pages ({self._SENT_COLS}, updated_at)"
            f" VALUES ({','.join('?' * len(values))})",
            values,
        )
        self.db.commit()

    def record_file(
        self, drive_file_id: str, notion_page_id: str, file_name: str, version: int,
        content_hash: str, notion_edited: str, pdf_pages: int, page_map: dict, snapshot: list,
    ) -> None:
        """Keep every version's block map: older, annotated copies stay on the tablet."""
        import json

        self.db.execute(
            "INSERT OR REPLACE INTO sent_files VALUES (?,?,?,?,?,?,?,?,?,?)",
            (drive_file_id, notion_page_id, file_name, version, content_hash, notion_edited,
             pdf_pages, json.dumps(page_map), json.dumps(snapshot), _now()),
        )
        self.db.commit()

    def sent_file(self, drive_file_id: str) -> dict | None:
        row = self.db.execute(
            "SELECT * FROM sent_files WHERE drive_file_id = ?", (drive_file_id,)
        ).fetchone()
        return dict(row) if row else None

    def sent_files(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM sent_files ORDER BY sent_at")]

    # --- filing into notebooks (ADR 0014) ------------------------------------------
    def notebook_files(self) -> list[dict]:
        """Notebooks InkBridge has read: Drive file ID and path."""
        rows = self.db.execute(
            "SELECT source_id, rel_path FROM files WHERE rel_path LIKE '%.note' ORDER BY rel_path"
        ).fetchall()
        return [dict(r) for r in rows]

    def record_filed(self, file_key: str, source_id: str, file_id: str,
                     page_ids: list[str]) -> None:
        now = _now()
        self.db.executemany(
            "INSERT OR REPLACE INTO filed_pages VALUES (?,?,?,?,?,?)",
            [(file_key, n, source_id, file_id, pid, now) for n, pid in enumerate(page_ids, 1)],
        )
        self.db.commit()

    def filed_page_ids(self, file_id: str) -> set[str]:
        """PAGEIDs InkBridge filed into this notebook (by FILE_ID): not synced as notes."""
        rows = self.db.execute(
            "SELECT page_id FROM filed_pages WHERE notebook_file_id = ?", (file_id,)
        ).fetchall()
        return {r["page_id"] for r in rows}

    def filed_pages(self, file_key: str) -> list[tuple[int, str]]:
        rows = self.db.execute(
            "SELECT pdf_page, page_id FROM filed_pages WHERE file_key = ? ORDER BY pdf_page",
            (file_key,),
        ).fetchall()
        return [(r["pdf_page"], r["page_id"]) for r in rows]

    def filed_notebooks(self) -> dict[str, list[str]]:
        """Drive file ID of each notebook holding filed pages -> its sent_files keys."""
        out: dict[str, list[str]] = {}
        for r in self.db.execute(
            "SELECT DISTINCT notebook_source_id, file_key FROM filed_pages ORDER BY filed_at"
        ):
            out.setdefault(r["notebook_source_id"], []).append(r["file_key"])
        return out

    def weekly_notebooks(self) -> set[str]:
        """Drive file IDs of the notebooks made for weekly review pages."""
        return {r["notebook_source_id"] for r in self.db.execute(
            "SELECT DISTINCT f.notebook_source_id FROM filed_pages f"
            " JOIN sent_files s ON s.drive_file_id = f.file_key"
            " JOIN weekly_pages w ON w.page_id = s.notion_page_id")}

    # --- annotations (Phase 4) -----------------------------------------------------
    def mark_fingerprint(self, drive_file_id: str) -> str | None:
        row = self.db.execute(
            "SELECT fingerprint FROM mark_files WHERE drive_file_id = ?", (drive_file_id,)
        ).fetchone()
        return row["fingerprint"] if row else None

    def save_mark(self, drive_file_id: str, mark_file_id: str, fingerprint: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO mark_files VALUES (?,?,?,?)",
            (drive_file_id, mark_file_id, fingerprint, _now()),
        )
        self.db.commit()

    def mark_ink(self, drive_file_id: str, pdf_page: int) -> bytes | None:
        row = self.db.execute(
            "SELECT ink_png FROM mark_pages WHERE drive_file_id = ? AND pdf_page = ?",
            (drive_file_id, pdf_page),
        ).fetchone()
        return row["ink_png"] if row else None

    def save_mark_ink(self, drive_file_id: str, pdf_page: int, png: bytes) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO mark_pages VALUES (?,?,?,?)",
            (drive_file_id, pdf_page, png, _now()),
        )
        self.db.commit()

    def add_proposal(
        self, row_id: str, drive_file_id: str, pdf_page: int, notion_page_id: str,
        block_id: str | None, action: str, printed: str,
    ) -> None:
        now = _now()
        self.db.execute(
            "INSERT OR REPLACE INTO proposals (row_id, drive_file_id, pdf_page, notion_page_id, "
            "block_id, action, printed, status, result, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (row_id, drive_file_id, pdf_page, notion_page_id, block_id, action, printed,
             "New", None, now, now),
        )
        self.db.commit()

    def set_applied(self, row_id: str, status: str, result: str, undo: dict, text: str) -> None:
        """A proposal the page now carries, with how to revert it."""
        self.db.execute(
            "UPDATE proposals SET status = ?, result = ?, undo = ?, applied_text = ?, "
            "updated_at = ? WHERE row_id = ?",
            (status, result, json.dumps(undo), text, _now(), row_id),
        )
        self.db.commit()

    def get_proposal(self, row_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM proposals WHERE row_id = ?", (row_id,)).fetchone()
        return dict(row) if row else None

    def set_proposal(self, row_id: str, status: str, result: str | None = None) -> None:
        self.db.execute(
            "UPDATE proposals SET status = ?, result = ?, updated_at = ? WHERE row_id = ?",
            (status, result, _now(), row_id),
        )
        self.db.commit()

    def proposal_counts(self) -> dict[str, int]:
        rows = self.db.execute("SELECT status, COUNT(*) n FROM proposals GROUP BY status")
        return {r["status"]: r["n"] for r in rows}

    def event(self, sync_key: str, action: str, detail: str | None = None) -> None:
        """An event outside a notebook sync run (run 0), e.g. a Phase 4 conflict."""
        self.db.execute(
            "INSERT INTO events (run_id, at, sync_key, action, detail) VALUES (0,?,?,?,?)",
            (_now(), sync_key, action, detail),
        )
        self.db.commit()

    # --- weekly review pages (ADR 0017) -----------------------------------------------
    def save_weekly_page(
        self, page_id: str, title: str, items: list[tuple[str, str, list[str], str]]
    ) -> None:
        """`items`: (block ID, kind, source IDs, text) for each line that stands for something."""
        self.db.execute("INSERT OR REPLACE INTO weekly_pages VALUES (?,?,?)",
                        (page_id, title, _now()))
        self.db.executemany(
            "INSERT OR REPLACE INTO weekly_items VALUES (?,?,?,?,?,?,0)",
            [(bid, page_id, kind, json.dumps(src), text, text) for bid, kind, src, text in items],
        )
        self.db.commit()

    def weekly_pages(self, limit: int) -> list[dict]:
        """Newest first."""
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM weekly_pages ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))]

    def weekly_items(self, page_id: str) -> list[dict]:
        rows = self.db.execute("SELECT * FROM weekly_items WHERE page_id = ?", (page_id,))
        return [dict(r, sources=json.loads(r["sources"])) for r in rows]

    def add_weekly_item(self, block_id: str, page_id: str, kind: str, sources: list[str],
                        text: str, done: bool) -> None:
        self.db.execute("INSERT OR REPLACE INTO weekly_items VALUES (?,?,?,?,?,?,?)",
                        (block_id, page_id, kind, json.dumps(sources), text, text, int(done)))
        self.db.commit()

    def save_weekly_item(self, block_id: str, text: str, done: bool) -> None:
        self.db.execute("UPDATE weekly_items SET text = ?, done = ? WHERE block_id = ?",
                        (text, int(done), block_id))
        self.db.commit()

    def weekly_seen(self, kind: str, done: bool = False) -> set[tuple[str, str]]:
        """(source ID, normalised line) of items already on a weekly page; with `done`, only
        those closed there. A line re-read from the tablet still matches."""
        from inkbridge.sync.weekly import same

        out = set()
        for r in self.db.execute(
            "SELECT sources, original, text FROM weekly_items WHERE kind = ? AND done >= ?",
            (kind, int(done)),
        ):
            for source in json.loads(r["sources"]):
                out |= {(source, same(r["original"])), (source, same(r["text"]))}
        return out

    def pen_deleted(self, notion_page_id: str) -> set[str]:
        """Blocks of a page crossed out by pen, unless that was undone."""
        return {r[0] for r in self.db.execute(
            "SELECT block_id FROM proposals WHERE notion_page_id = ? AND action = 'delete_block'"
            " AND status IN ('Applied', 'Auto-applied')", (notion_page_id,))}

    # --- clean-up requests (ADR 0013) -------------------------------------------------
    def request_cleanup(self, sync_key: str, content_hash: str, via: str,
                        style: str = "layout", redo: bool = False) -> bool:
        """Ask for this page version to be rewritten in the font. False when it already was
        asked for (or done) for this exact version, unless `redo` asks again for a done one:
        then the page is transcribed afresh before it is rewritten."""
        row = self.db.execute(
            "SELECT content_hash, status FROM cleanups WHERE sync_key = ?", (sync_key,)
        ).fetchone()
        again = bool(row) and row["content_hash"] == content_hash and row["status"] == "done"
        if row and row["content_hash"] == content_hash and row["status"] != "failed" \
                and not (redo and again):
            return False
        self.db.execute(
            """INSERT INTO cleanups (sync_key, content_hash, via, status, detail, requested_at,
                                     updated_at, style, retranscribe)
               VALUES (?,?,?,'pending',NULL,?,?,?,?)
               ON CONFLICT(sync_key) DO UPDATE SET content_hash=excluded.content_hash,
                 via=excluded.via, status='pending', detail=NULL, style=excluded.style,
                 requested_at=excluded.requested_at, updated_at=excluded.updated_at,
                 retranscribe=excluded.retranscribe""",
            (sync_key, content_hash, via, _now(), _now(), style, int(redo and again)),
        )
        self.db.commit()
        return True

    def save_page_text(self, sync_key: str, content_hash: str, markdown: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO page_texts VALUES (?,?,?)", (sync_key, content_hash, markdown)
        )
        self.db.commit()

    def page_text(self, sync_key: str, content_hash: str) -> str | None:
        row = self.db.execute(
            "SELECT markdown FROM page_texts WHERE sync_key = ? AND content_hash = ?",
            (sync_key, content_hash),
        ).fetchone()
        return row[0] if row else None

    def last_page_text(self, sync_key: str) -> str | None:
        row = self.db.execute(
            "SELECT markdown FROM page_texts WHERE sync_key = ?", (sync_key,)
        ).fetchone()
        return row[0] if row else None

    def pending_cleanups(self) -> list[dict]:
        """Pending requests with what the clean-up needs: the page's record, its notebook's
        Drive file and the fingerprint InkBridge last synced it at."""
        rows = self.db.execute(
            """WITH pg AS (
                 SELECT sync_key, sync_key AS record_key, content_hash, notion_page_id,
                        notion_last_edited, page_id, notebook_file_id, notebook_rel_path,
                        page_index
                 FROM pages WHERE sync_key NOT IN (SELECT sync_key FROM split_pages)
                 UNION ALL
                 SELECT s.sync_key, s.section_key, s.content_hash, p.notion_page_id,
                        p.notion_last_edited, s.page_id, s.notebook_file_id,
                        s.notebook_rel_path, s.page_index
                 FROM split_pages s JOIN pages p ON p.sync_key = s.section_key)
               SELECT c.sync_key, c.content_hash AS wanted_hash, c.via, c.requested_at, c.style,
                      c.retranscribe, p.content_hash, p.notion_page_id, p.notion_last_edited, p.page_id,
                      p.notebook_file_id, p.notebook_rel_path, p.page_index, p.record_key,
                      f.source_id, f.fingerprint, f.complete
               FROM cleanups c
               JOIN pg p ON p.sync_key = c.sync_key
               LEFT JOIN files f ON f.rel_path = p.notebook_rel_path
                 AND f.source_id = (SELECT source_id FROM files
                                    WHERE rel_path = p.notebook_rel_path
                                    ORDER BY updated_at DESC LIMIT 1)
               WHERE c.status = 'pending'
               ORDER BY p.notebook_rel_path, p.page_index"""
        ).fetchall()
        return [dict(r) for r in rows]

    def finish_cleanup(self, sync_key: str, status: str, detail: str | None = None) -> None:
        self.db.execute(
            "UPDATE cleanups SET status=?, detail=?, updated_at=? WHERE sync_key=?",
            (status, detail, _now(), sync_key),
        )
        self.db.commit()

    def cleanup_counts(self) -> dict[str, int]:
        rows = self.db.execute("SELECT status, COUNT(*) FROM cleanups GROUP BY status")
        return {r[0]: r[1] for r in rows}

    # --- undoing a clean-up -------------------------------------------------------------
    def record_cleaned(self, out_key: str, original_key: str, mode: str,
                       archive: str | None) -> None:
        self.db.execute(
            """INSERT INTO cleaned VALUES (?,?,?,?,'live',?)
               ON CONFLICT(out_key) DO UPDATE SET original_key=excluded.original_key,
                 mode=excluded.mode, archive=excluded.archive, status='live',
                 cleaned_at=excluded.cleaned_at""",
            (out_key, original_key, mode, archive, _now()),
        )
        self.db.execute("DELETE FROM undos WHERE sync_key IN (?,?)", (out_key, original_key))
        self.db.commit()

    def undone_mark(self, original_key: str) -> bool:
        """True when this page's clean-up was undone and its circled c hasn't been taken off
        since: the old mark doesn't ask again, even when the page is edited."""
        row = self.db.execute(
            "SELECT status FROM cleaned WHERE original_key = ? ORDER BY cleaned_at DESC LIMIT 1",
            (original_key,),
        ).fetchone()
        return bool(row) and row["status"] == "undone"

    def drop_mark_request(self, sync_key: str) -> None:
        """A clean-up asked for by the page's mark and not yet done is dropped (it was undone)."""
        self.db.execute(
            "DELETE FROM cleanups WHERE sync_key = ? AND via = 'mark' AND status = 'pending'",
            (sync_key,),
        )
        self.db.commit()

    def cleanup_via(self, sync_key: str) -> str | None:
        """What last asked for the page's clean-up: its mark, or a box in Notion."""
        row = self.db.execute(
            "SELECT via FROM cleanups WHERE sync_key = ?", (sync_key,)).fetchone()
        return row[0] if row else None

    def forget_cleanup(self, sync_key: str) -> None:
        """The page's clean-up request is forgotten, so its mark asks again (a redo)."""
        self.db.execute("DELETE FROM cleanups WHERE sync_key = ?", (sync_key,))
        self.db.commit()

    def retry_cleanup(self, sync_key: str) -> bool:
        """A failed clean-up is asked for again, with the page read afresh. False if none."""
        cur = self.db.execute(
            "UPDATE cleanups SET status='pending', detail=NULL, retranscribe=1, updated_at=? "
            "WHERE sync_key = ? AND status = 'failed'", (_now(), sync_key))
        self.db.commit()
        return cur.rowcount > 0

    def page_on_record(self, notion_page_id: str, page_number: int) -> str | None:
        """The sync key of page `page_number` (1-based) of a record: the record's own page, or
        in a split notebook the page kept on that section record."""
        key = self.sync_key_for(notion_page_id)
        if key is None:
            return None
        row = self.db.execute(
            "SELECT sync_key FROM split_pages WHERE section_key = ? AND page_index = ?",
            (key, page_number - 1),
        ).fetchone()
        if row:
            return row[0]
        row = self.db.execute(
            "SELECT sync_key FROM pages WHERE sync_key = ? AND page_index = ?",
            (key, page_number - 1),
        ).fetchone()
        return row[0] if row else None

    def mark_taken_off(self, original_key: str) -> None:
        """The page was read without its circled c: a new c asks for a clean-up again."""
        self.db.execute(
            "UPDATE cleaned SET status='undone-cleared' WHERE original_key = ? AND status='undone'",
            (original_key,),
        )
        # The plugin draws its mark in one fixed place, so the page can look just as it did
        # when it was cleaned before: that request must not count as this one, done.
        self.db.execute("DELETE FROM cleanups WHERE sync_key = ? AND status = 'done'",
                        (original_key,))
        self.db.commit()

    def cleaned_for(self, sync_key: str) -> dict | None:
        """The live clean-up a page is part of: as the clean page itself, or as the original
        a clean page was added after (newest first)."""
        row = self.db.execute(
            """SELECT * FROM cleaned WHERE status = 'live'
                 AND (out_key = ? OR (original_key = ? AND mode = 'added'))
               ORDER BY out_key = ? DESC, cleaned_at DESC LIMIT 1""",
            (sync_key, sync_key, sync_key),
        ).fetchone()
        return dict(row) if row else None

    def set_cleaned_status(self, out_key: str, status: str) -> None:
        self.db.execute("UPDATE cleaned SET status=? WHERE out_key=?", (status, out_key))
        self.db.commit()

    def request_undo(self, sync_key: str, via: str) -> bool:
        """Ask for the page's clean-up to be undone. False when already asked for."""
        row = self.db.execute("SELECT status FROM undos WHERE sync_key = ?", (sync_key,)).fetchone()
        if row and row["status"] != "failed":
            return False
        self.db.execute(
            """INSERT INTO undos VALUES (?,?,'pending',NULL,?,?)
               ON CONFLICT(sync_key) DO UPDATE SET via=excluded.via, status='pending',
                 detail=NULL, requested_at=excluded.requested_at, updated_at=excluded.updated_at""",
            (sync_key, via, _now(), _now()),
        )
        self.db.commit()
        return True

    def pending_undos(self) -> list[dict]:
        rows = self.db.execute(
            """WITH pg AS (
                 SELECT sync_key, sync_key AS record_key, content_hash, notion_page_id,
                        notion_last_edited, page_id, notebook_file_id, notebook_rel_path,
                        page_index
                 FROM pages WHERE sync_key NOT IN (SELECT sync_key FROM split_pages)
                 UNION ALL
                 SELECT s.sync_key, s.section_key, s.content_hash, p.notion_page_id,
                        p.notion_last_edited, s.page_id, s.notebook_file_id,
                        s.notebook_rel_path, s.page_index
                 FROM split_pages s JOIN pages p ON p.sync_key = s.section_key)
               SELECT u.sync_key, u.via, p.notion_page_id, p.page_id, p.notebook_file_id,
                      p.notebook_rel_path, p.page_index, p.record_key, f.source_id,
                      f.fingerprint, f.complete
               FROM undos u
               JOIN pg p ON p.sync_key = u.sync_key
               LEFT JOIN files f ON f.rel_path = p.notebook_rel_path
                 AND f.source_id = (SELECT source_id FROM files
                                    WHERE rel_path = p.notebook_rel_path
                                    ORDER BY updated_at DESC LIMIT 1)
               WHERE u.status = 'pending'
               ORDER BY p.notebook_rel_path, p.page_index"""
        ).fetchall()
        return [dict(r) for r in rows]

    def finish_undo(self, sync_key: str, status: str, detail: str | None = None) -> None:
        self.db.execute(
            "UPDATE undos SET status=?, detail=?, updated_at=? WHERE sync_key=?",
            (status, detail, _now(), sync_key),
        )
        self.db.commit()

    def undo_counts(self) -> dict[str, int]:
        rows = self.db.execute("SELECT status, COUNT(*) FROM undos GROUP BY status")
        return {r[0]: r[1] for r in rows}

    def sync_key_for(self, notion_page_id: str) -> str | None:
        row = self.db.execute(
            "SELECT sync_key FROM pages WHERE replace(notion_page_id, '-', '') = ?",
            (notion_page_id.replace("-", ""),),
        ).fetchone()
        return row[0] if row else None

    # --- appointments -> calendar (ADR 0016) --------------------------------------
    def unread_for_calendar(self) -> list[dict]:
        """Pages whose transcript changed since they were last looked at for appointments, each
        with the Notion page to link to: its own record, else (in a notebook split by heading)
        a section that starts on it, else the notebook's row."""
        rows = self.db.execute(
            """SELECT t.sync_key, t.markdown, p.notion_page_id, p.notebook_rel_path
                 FROM page_texts t JOIN pages p ON p.sync_key = t.sync_key
               UNION ALL
               SELECT t.sync_key, t.markdown,
                      COALESCE((SELECT notion_page_id FROM pages p
                                 WHERE p.sync_key = t.sync_key || '#0'),
                               (SELECT p.notion_page_id FROM pages p JOIN split_pages s
                                    ON p.sync_key = s.section_key
                                 WHERE s.sync_key = t.sync_key),
                               n.notion_page_id),
                      (SELECT notebook_rel_path FROM pages p
                        WHERE p.notebook_file_id = n.file_id LIMIT 1)
                 FROM transcripts t
                 JOIN notebooks n ON n.file_id = substr(t.sync_key, 1, instr(t.sync_key, ':') - 1)
                WHERE NOT EXISTS (SELECT 1 FROM pages p WHERE p.sync_key = t.sync_key)
                  AND EXISTS (SELECT 1 FROM pages p WHERE p.notebook_file_id = n.file_id
                                 AND (instr(p.sync_key, '#') OR p.sync_key LIKE '%:start'))"""
        ).fetchall()
        seen = dict(self.db.execute("SELECT sync_key, text_hash FROM calendar_pages").fetchall())
        return [dict(r) for r in rows if seen.get(r["sync_key"]) != _text_hash(r["markdown"])]

    def read_for_calendar(self, sync_key: str, markdown: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO calendar_pages VALUES (?,?)", (sync_key, _text_hash(markdown))
        )
        self.db.commit()

    def calendar_events(self, sync_key: str) -> list[dict]:
        rows = self.db.execute(
            "SELECT * FROM calendar_events WHERE sync_key = ? ORDER BY start, event_id", (sync_key,)
        ).fetchall()
        return [dict(r) for r in rows]

    def save_calendar_event(self, event_id: str, sync_key: str, title: str, slot, status: str):
        self.db.execute(
            "INSERT OR REPLACE INTO calendar_events VALUES (?,?,?,?,?,?,?,?)",
            (event_id, sync_key, title, slot.start.isoformat(), slot.end.isoformat(),
             int(slot.all_day), status, _now()),
        )
        self.db.commit()

    def set_calendar_event_status(self, event_id: str, status: str) -> None:
        self.db.execute("UPDATE calendar_events SET status = ?, updated_at = ? WHERE event_id = ?",
                        (status, _now(), event_id))
        self.db.commit()

    def calendar_counts(self) -> dict[str, int]:
        return dict(self.db.execute(
            "SELECT status, COUNT(*) FROM calendar_events GROUP BY status").fetchall())

    # --- Claude's notes (ADR 0018) --------------------------------------------------
    def ask_notes(self, sync_key: str, on: bool, page_id: str | None = None) -> bool:
        """The record's page (PAGEID `page_id`) has, or no longer has, the circled ?. True when
        that is new."""
        if page_id:
            self.db.execute("UPDATE note_pages SET tablet_page = ? WHERE sync_key = ?",
                            (page_id, sync_key))
            self.db.commit()
        row = self.db.execute(
            "SELECT asked FROM note_pages WHERE sync_key = ?", (sync_key,)).fetchone()
        if bool(row and row["asked"]) == on:
            return False
        self.db.execute(
            "INSERT INTO note_pages (sync_key, asked, tablet_page) VALUES (?,?,?)"
            " ON CONFLICT(sync_key) DO UPDATE SET asked=excluded.asked, tablet=NULL,"
            " tablet_page=excluded.tablet_page", (sync_key, int(on), page_id))
        self.db.commit()
        return True

    def note_records(self, notebook_ids) -> list[dict]:
        """Every record of these notebooks (tablet FILE_IDs), in the order they were written."""
        ids = list(notebook_ids)
        rows = self.db.execute(
            f"""SELECT sync_key, page_id, page_index, notebook_file_id, notebook_rel_path,
                       content_hash, notion_page_id, notion_last_edited
                  FROM pages WHERE notebook_file_id IN ({','.join('?' * len(ids))})
                 ORDER BY page_id, sync_key""", ids).fetchall()
        return [dict(r) for r in rows]

    def notes_pending(self, notebook_ids, since: str, quiet_since: str) -> list[dict]:
        """Records with a version not looked at yet, in these notebooks or asked for on the
        page. One written after `quiet_since` waits, unless its page asks: more may be on its
        way. A page waiting for its clean-up, or cleaned after `since` (this poll), waits: it
        is about to be read again."""
        ids = list(notebook_ids)
        rows = self.db.execute(
            f"""SELECT p.sync_key, p.page_id, p.notebook_file_id, p.notebook_rel_path,
                       p.content_hash, p.notion_page_id, p.notion_last_edited,
                       COALESCE(n.asked, 0) AS asked, n.text_hash, n.notes
                  FROM pages p LEFT JOIN note_pages n ON n.sync_key = p.sync_key
                 WHERE p.content_hash IS NOT n.seen_hash
                   AND (n.asked = 1 OR (p.synced_at <= ?
                        AND p.notebook_file_id IN ({','.join('?' * len(ids))})))
                   AND NOT EXISTS (
                     SELECT 1 FROM cleanups c LEFT JOIN split_pages s ON s.sync_key = c.sync_key
                      WHERE COALESCE(s.section_key, c.sync_key) = p.sync_key
                        AND (c.status = 'pending' OR c.updated_at >= ?))
                 ORDER BY asked DESC, p.synced_at, p.sync_key""", [quiet_since, *ids, since]).fetchall()
        return [dict(r) for r in rows]

    def skip_notes(self, notebook_ids, since: str) -> None:
        """Take the notebooks' records as looked at, except those written since then and those
        whose page asks for notes."""
        for r in self.note_records(notebook_ids):
            self.db.execute(
                """INSERT INTO note_pages (sync_key, seen_hash)
                   SELECT ?, ? WHERE NOT EXISTS (
                     SELECT 1 FROM events WHERE sync_key = ? AND at >= ?
                        AND action IN ('created', 'updated'))
                   ON CONFLICT(sync_key) DO UPDATE SET seen_hash=excluded.seen_hash
                     WHERE asked = 0""",
                (r["sync_key"], r["content_hash"], r["sync_key"], since))
        self.db.commit()

    def save_notes(self, sync_key: str, text_hash: str, notes: str) -> None:
        self.db.execute(
            "INSERT INTO note_pages (sync_key, text_hash, notes) VALUES (?,?,?)"
            " ON CONFLICT(sync_key) DO UPDATE SET text_hash=excluded.text_hash,"
            " notes=excluded.notes", (sync_key, text_hash, notes))
        self.db.commit()

    def notes_seen(self, sync_key: str, content_hash: str) -> None:
        self.db.execute(
            "INSERT INTO note_pages (sync_key, seen_hash) VALUES (?,?)"
            " ON CONFLICT(sync_key) DO UPDATE SET seen_hash=excluded.seen_hash,"
            # the page changed: one the notes couldn't be put on gets another try
            " tablet=CASE WHEN tablet='done' THEN 'done' END",
            (sync_key, content_hash))
        self.db.commit()

    def tablet_notes_pending(self) -> list[dict]:
        """Pages that asked for notes with the circled ? and have some, but not yet on the
        tablet, with their notebook's Drive file. Not while the page waits for a clean-up."""
        rows = self.db.execute(
            """SELECT p.sync_key, p.notebook_rel_path, n.notes, f.source_id, f.fingerprint,
                      COALESCE(n.tablet_page, p.page_id) AS page_id
                 FROM note_pages n JOIN pages p ON p.sync_key = n.sync_key
                 JOIN files f ON f.rel_path = p.notebook_rel_path AND f.complete = 1
                WHERE n.asked = 1 AND n.tablet IS NULL AND n.notes != '[]'
                  AND n.seen_hash = p.content_hash
                  AND NOT EXISTS (
                    SELECT 1 FROM cleanups c LEFT JOIN split_pages s ON s.sync_key = c.sync_key
                     WHERE COALESCE(s.section_key, c.sync_key) = p.sync_key
                       AND c.status = 'pending')
                ORDER BY p.notebook_rel_path, p.page_index""").fetchall()
        return [dict(r) for r in rows]

    def set_tablet_notes(self, sync_key: str, status: str, page_id: str) -> None:
        self.db.execute("UPDATE note_pages SET tablet=?, tablet_page=? WHERE sync_key=?",
                        (status, page_id, sync_key))
        self.db.commit()

    def forget_fingerprint(self, source_id: str) -> None:
        """Read this notebook at the next sync, whichever version Drive holds."""
        self.db.execute("UPDATE files SET fingerprint = '' WHERE source_id = ?", (source_id,))
        self.db.commit()

    def tablet_notes_seen(self, file_id: str, page_ids) -> None:
        """A notebook was read, with notes on these pages: ones written elsewhere in it are
        gone (rubbed out, cleaned up, or the tablet's older copy won), so they are due again."""
        for r in self.db.execute(
            """SELECT n.sync_key, n.tablet_page FROM note_pages n JOIN pages p USING (sync_key)
                WHERE p.notebook_file_id = ? AND n.tablet = 'done'""", (file_id,)).fetchall():
            if r["tablet_page"] not in page_ids:
                self.db.execute("UPDATE note_pages SET tablet=NULL WHERE sync_key=?",
                                (r["sync_key"],))
        self.db.commit()

    def save_page_alias(self, page_hash: str, same_as: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO page_aliases VALUES (?,?)", (page_hash, same_as))
        self.db.commit()

    def page_alias(self, page_hash: str) -> str:
        """The hash a page is known by: the one it had before Claude's notes were added."""
        row = self.db.execute("SELECT same_as FROM page_aliases WHERE page_hash = ?",
                              (page_hash,)).fetchone()
        return row[0] if row else page_hash

    def note_counts(self) -> dict[str, int]:
        notes = [len(json.loads(r[0])) for r in self.db.execute("SELECT notes FROM note_pages")]
        asked = self.db.execute("SELECT COUNT(*) FROM note_pages WHERE asked = 1").fetchone()[0]
        return {"pages_with_notes": sum(map(bool, notes)), "notes": sum(notes),
                "asked_on_the_page": asked,
                "on_the_tablet": self.db.execute(
                    "SELECT COUNT(*) FROM note_pages WHERE tablet = 'done'").fetchone()[0],
                "not_on_the_tablet": [r[0] for r in self.db.execute(
                    "SELECT tablet FROM note_pages WHERE asked = 1 AND tablet LIKE 'failed%'")]}

    def record_text(self, sync_key: str, content_hash: str) -> str | None:
        """The record's text at this version: its transcript, else a copy read from Notion."""
        row = self.db.execute(
            "SELECT markdown FROM record_texts WHERE sync_key = ? AND content_hash = ?",
            (sync_key, content_hash)).fetchone()
        return row[0] if row else self.page_text(sync_key, content_hash)

    def save_record_text(self, sync_key: str, content_hash: str, markdown: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO record_texts VALUES (?,?,?)",
                        (sync_key, content_hash, markdown))
        self.db.commit()

    # --- status -------------------------------------------------------------------
    def set_meta(self, **values: str | None) -> None:
        self.db.executemany(
            "INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            list(values.items()),
        )
        self.db.commit()

    def get_meta(self) -> dict[str, str | None]:
        return {r["key"]: r["value"] for r in self.db.execute("SELECT key, value FROM meta")}

    def recent_errors(self, limit: int = 20) -> list[dict]:
        rows = self.db.execute(
            "SELECT at, sync_key, detail FROM events WHERE action = 'error'"
            " ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
