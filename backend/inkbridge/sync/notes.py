"""Claude's notes at the bottom of synced pages (opt-in per notebook; ADR 0018).

A page gets notes when its notebook's "Claude's notes" box is ticked in Notion, or when it
carries a circled ? in its bottom-right corner. Most pages earn none.

- Only pages new or changed since the box was ticked; the ones already there are left alone.
- A page is read half an hour after it last changed, so writing on it all day costs one reading.
  One with the circled ? is read at once.
- Claude is shown the page and the other pages of ticked notebooks (and of the page's own).
- The notes live in the page's body in Notion, and on the tablet page when the page itself
  asked (sync/tablet_notes.py). The saved transcript, which Tasks, the weekly review and the
  calendar read, never holds them, and pages sent to the tablet leave them out
  (adapters/notion/reader.py).
- A page edited in Notion since InkBridge wrote it isn't touched.
- A page rewritten with the same words gets its notes back without asking Claude again.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath

from inkbridge.adapters.notion.publisher import notion_url
from inkbridge.ai.notes import Note, Page
from inkbridge.models import Transcript, first_line_title
from inkbridge.sync.appointments import page_started
from inkbridge.sync.retry import retry

log = logging.getLogger(__name__)

PAGES_PER_PASS = 10  # that Claude reads; the rest wait for the next poll
QUIET = timedelta(minutes=30)  # a page still being written on is read once, when it rests
CONTEXT_CHARS = 30_000  # of other pages shown to Claude, the newest ones


@dataclass
class NotesSummary:
    read: int = 0  # pages Claude read
    pages: int = 0  # pages that got notes
    notes: int = 0
    waiting: int = 0  # edited in Notion: left alone
    errors: int = 0
    on_tablet: int = 0  # pages that got theirs on the tablet too
    messages: list[str] = field(default_factory=list)


class NotesPass:
    def __init__(self, board, reader, state, retry_delay: float = 2.0, now=None,
                 quiet: timedelta = QUIET, tablet=None) -> None:
        self.board = board  # NotesBoard
        self.reader = reader  # ClaudeNoteReader
        self.state = state
        self.retry_delay = retry_delay
        self.quiet = quiet
        self.tablet = tablet  # TabletNotes: the asked-for notes on the tablet page too
        self._now = now or (lambda: datetime.now(UTC))

    def _retry(self, fn):
        return retry(fn, 4, self.retry_delay)

    def run(self) -> NotesSummary:
        s = NotesSummary()
        meta = self.state.get_meta()
        since = meta.get("last_poll_at") or self._now().isoformat()
        ticked = self._ticked(meta, since)
        pending = self.state.notes_pending(
            ticked, since, (self._now() - self.quiet).isoformat())
        for n, row in enumerate(pending):
            if s.read >= PAGES_PER_PASS:
                break
            key = row["sync_key"]
            try:
                self._page(row, ticked, s, more=n + 1 < len(pending))
            except Exception as exc:  # one bad page must not stop the rest
                s.errors += 1
                s.messages.append(f"{row['notebook_rel_path']}: {exc}")
                self.state.event(key, "error", f"notes: {exc}")
                log.exception("notes failed for %s", key)
                if isinstance(exc, ValueError):  # an answer that makes no sense: wait for a change
                    self.state.notes_seen(key, row["content_hash"])
        s.messages += self.reader.problems
        s.errors += len(self.reader.problems)
        self.reader.problems.clear()
        if self.tablet is not None:
            t = self.tablet.run()
            s.on_tablet = t.written
            s.messages += t.messages
        return s

    def _ticked(self, meta: dict, since: str) -> set[str]:
        """The ticked notebooks. Those ticked since the last look start from here: their pages
        so far count as looked at."""
        ticked = self._retry(self.board.notebooks) or set()
        before = set(json.loads(meta.get("notes_notebooks") or "[]"))
        if ticked - before:
            self.state.skip_notes(ticked - before, since)
        if ticked != before:
            self.state.set_meta(notes_notebooks=json.dumps(sorted(ticked)))
        return ticked

    def _page(self, row: dict, ticked: set[str], s: NotesSummary, more: bool) -> None:
        key, notion_id = row["sync_key"], row["notion_page_id"]
        if self._edited(row):
            s.waiting += 1
            return
        body = self._retry(lambda: self.board.read(notion_id))
        text = self.state.record_text(key, row["content_hash"]) or body.text
        text_hash = hashlib.sha256(text.encode()).hexdigest()
        if row["text_hash"] == text_hash:
            notes = [Note.from_dict(n) for n in json.loads(row["notes"])]
        elif not _has_words(text):
            notes = []
        else:
            pages, own = self._context(row, ticked | {row["notebook_file_id"]}, text)
            s.read += 1
            notes = self.reader.read(text, own, pages, self._now().date(), cache=more)
            # Kept before writing, so a Notion failure doesn't cost a second reading.
            self.state.save_notes(key, text_hash, json.dumps([n.to_dict() for n in notes]))
        same = row["text_hash"] == text_hash and bool(body.notes) == bool(notes)
        if (notes or body.notes) and not same:
            if self._edited(row):  # while Claude was reading
                s.waiting += 1
                return
            edited = self._retry(lambda: self.board.write(notion_id, notes))
            self.state.set_last_edited(key, edited)
            if notes:
                s.pages += 1
                s.notes += len(notes)
                self.state.event(key, "notes-added", str(len(notes)))
        self.state.notes_seen(key, row["content_hash"])

    def _edited(self, row: dict) -> bool:
        """Edited in Notion since InkBridge last wrote it?"""
        last = row["notion_last_edited"]
        return bool(last) and self._retry(
            lambda: self.board.last_edited(row["notion_page_id"])) != last

    def _context(self, row: dict, notebooks: set[str], text: str) -> tuple[list[Page], int | None]:
        """The newest pages of these notebooks that fit, oldest first, and where the page itself
        is among them."""
        pages: list[Page] = []
        own, room = None, CONTEXT_CHARS
        for r in reversed(self.state.note_records(notebooks)):
            mine = r["sync_key"] == row["sync_key"]
            words = text if mine else self._text(r)
            if not _has_words(words):
                continue
            room -= len(words)
            if room < 0:
                break
            if mine:
                own = len(pages)
            pages.append(Page(_title(r, words), page_started(r["sync_key"]), words,
                              notion_url(r["notion_page_id"])))
        pages.reverse()
        return pages, len(pages) - 1 - own if own is not None else None

    def _text(self, r: dict) -> str:
        text = self.state.record_text(r["sync_key"], r["content_hash"])
        if text is None:
            try:
                text = self._retry(lambda: self.board.read(r["notion_page_id"])).text
            except Exception as exc:  # noqa: BLE001 - deleted in Notion, say: do without it
                log.info("couldn't read %s for context: %s", r["notion_page_id"], exc)
                return ""
            self.state.save_record_text(r["sync_key"], r["content_hash"], text)
        return text

    def preview(self, record_id: str, notebooks: list[str] | None = None) -> dict:
        """The notes this record would get, read afresh. Writes nothing to the page, and works
        whether or not its notebook is ticked. `notebooks`: names of others to take as ticked."""
        key = self.state.sync_key_for(record_id)
        file_id = key.partition(":")[0] if key else None
        row = next((r for r in self.state.note_records([file_id]) if r["sync_key"] == key), None)
        if row is None:
            raise ValueError("InkBridge doesn't track that record")
        shown = {file_id} | (self._retry(self.board.notebooks) or set())
        names = {n.lower() for n in notebooks or []}
        shown |= {f for _, f, path in self.state.page_files()
                  if PurePosixPath(path).stem.lower() in names}
        text = self._text(row)
        if not _has_words(text):
            raise ValueError("the record has no text")
        pages, own = self._context(row, shown, text)
        self.reader.usage.clear()
        notes = self.reader.read(text, own, pages, self._now().date())
        problems = list(self.reader.problems)
        self.reader.problems.clear()
        return {"record": record_id, "title": _title(row, text), "pages_shown": len(pages),
                "notes": [n.to_dict() for n in notes], "usage": dict(self.reader.usage),
                "problems": problems}


def _title(r: dict, text: str) -> str:
    return (Transcript(text, "").title or first_line_title(text.splitlines())
            or f"{PurePosixPath(r['notebook_rel_path']).stem} p{r['page_index'] + 1}")


def _has_words(text: str) -> bool:
    return len(re.findall(r"\w{2,}", re.sub(r"\[(illegible|sketch:[^\]]*)\]", "", text))) >= 2
