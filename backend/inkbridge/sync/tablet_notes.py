"""Claude's notes on the tablet page too, for pages carrying the circled ? (ADR 0018).

Runs right after the notes pass. Pages that get notes only because their notebook is ticked
keep them in Notion: writing to a notebook nobody asked about could meet the owner's own writing
halfway and leave the tablet with a sync conflict.

- The notes are added in the empty part of the page, in the owner's font. Nothing on the page
  or in the rest of the notebook may change (checked before anything is uploaded), Drive's copy
  as it was is pinned, and the notebook must be quiet and exactly the version last synced.
- They carry a mark of their own (adapters/supernote/notes_ink.py), so they are never read back
  as the owner's writing, and adding them doesn't count as a change to the page.
- Written once. Rubbed out with the ? still there, they are written again after the next sync.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from PIL import Image

from inkbridge.adapters.supernote.loading import load_notebook
from inkbridge.adapters.supernote.notes_ink import add_notes, hide_notes, page_ink
from inkbridge.adapters.supernote.parser import parse_notebook
from inkbridge.adapters.supernote.rewrite import RewriteError, check_page
from inkbridge.ai.notes import Note
from inkbridge.rendering.notestrokes import notes_to_strokes
from inkbridge.rendering.png import render_page_png
from inkbridge.sync.cleanup import _ts

log = logging.getLogger(__name__)


@dataclass
class TabletSummary:
    written: int = 0
    waiting: int = 0
    messages: list[str] = field(default_factory=list)


class TabletNotes:
    def __init__(self, state, writer_factory: Callable[[], object],
                 has_full_access: Callable[[], bool], font: Callable[[], bytes | None],
                 quiet_seconds: int = 600, clock: Callable[[], float] = time.time) -> None:
        self.state = state
        self.writer_factory = writer_factory
        self.has_full_access = has_full_access
        self.font = font
        self.quiet_seconds = quiet_seconds
        self.clock = clock

    def run(self) -> TabletSummary:
        out = TabletSummary()
        pending = self.state.tablet_notes_pending()
        if not pending:
            return out
        font = self.font() if self.has_full_access() else None
        if not font:
            out.waiting = len(pending)
            out.messages.append(
                f"notes for {len(pending)} tablet page(s) wait: they need the handwriting font "
                "(handwriting_font) and full Drive access (status page, /drive)")
            return out
        writer = self.writer_factory()
        by_file: dict[str, list[dict]] = {}
        for row in pending:
            by_file.setdefault(row["source_id"], []).append(row)
        for drive_id, rows in by_file.items():
            try:
                self._file(writer, font, drive_id, rows, out)
            except Exception as exc:
                log.exception("notes not written to %s", rows[0]["notebook_rel_path"])
                out.messages.append(f"{rows[0]['notebook_rel_path']}: {exc}")
        return out

    def _file(self, writer, font: bytes, drive_id: str, rows: list[dict],
              out: TabletSummary) -> None:
        meta = writer.file_state(drive_id)
        if (meta.get("trashed") or meta.get("md5Checksum") != rows[0]["fingerprint"]
                or self.clock() - _ts(meta["modifiedTime"]) < self.quiet_seconds):
            out.waiting += len(rows)  # read the new version first, or let the owner finish
            return
        data = writer.download(drive_id)
        if hashlib.md5(data).hexdigest() != meta["md5Checksum"]:
            out.waiting += len(rows)
            return
        nb = load_notebook(data)
        there = {nb.pages[i].page_id for i in hide_notes(nb)}
        new, done = data, []
        for row in rows:
            page_id = row["page_id"]
            if page_id in there:
                self.state.set_tablet_notes(row["sync_key"], "done", page_id)
                continue
            notes = [Note.from_dict(n) for n in json.loads(row["notes"])]
            try:
                index = check_page(nb, page_id)
                scan = Image.open(io.BytesIO(render_page_png(nb, index)))
                strokes, count = notes_to_strokes(notes, font, scan, page_ink(nb, index))
                if not count:
                    raise RewriteError("no room on the page")
                new = add_notes(new, page_id, strokes)
            except RewriteError as exc:
                self.state.set_tablet_notes(row["sync_key"], f"failed: {exc}", page_id)
                self.state.event(row["sync_key"], "notes-not-on-tablet", str(exc))
                continue
            done.append((row, count))
        if not done:
            return

        # The page reads the same with the notes left out, so its new hash stands for the one
        # it has: it isn't transcribed again.
        before = {p.page_id: p.content_hash for p in parse_notebook(data, "x.note").pages}
        after = {p.page_id: p.content_hash for p in parse_notebook(new, "x.note").pages}
        for row, _ in done:
            page_id = row["page_id"]
            self.state.save_page_alias(after[page_id], self.state.page_alias(before[page_id]))
        writer.keep_revision(drive_id, meta["md5Checksum"])
        if writer.file_state(drive_id).get("md5Checksum") != meta["md5Checksum"]:
            out.waiting += len(rows)
            return
        writer.overwrite(drive_id, new)
        # Read it again next time even if the tablet's older copy has replaced this one by then.
        self.state.forget_fingerprint(drive_id)
        for row, count in done:
            self.state.set_tablet_notes(row["sync_key"], "done", row["page_id"])
            self.state.event(row["sync_key"], "notes-on-tablet", str(count))
            out.written += 1
