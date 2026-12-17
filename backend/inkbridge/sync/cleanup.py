"""Rewrite marked pages in the owner's handwriting font, in place (ADR 0013).

A page asks for a clean-up when the owner draws a circled "c" in its bottom-right corner (the
transcriber spots it) or ticks "Clean up" on its Notion record. The pass then, per notebook:

1. waits until the notebook on Drive has been quiet for `quiet_seconds` and is the exact
   version InkBridge last synced (so the transcript describes what is on the page);
2. keeps the notebook as it was (zipped) and the page scan in the record's "Original" column;
3. replaces each marked page's ink with the transcript written in the font, as real strokes:
   each line where it was written, drawings kept (`rendering/relayout.py`), or top to bottom
   without a layout reader; every other page stays byte-for-byte the same (checked before
   anything is written);
4. checks Drive once more and uploads only if the notebook still hasn't changed.

Options: `notebooks` limits clean-up to the named notebooks (marks elsewhere fail with a note);
`keep_original` leaves the marked page as it is and adds the clean page right after it.

The next sync sees the new page and updates its record as usual.
"""

from __future__ import annotations

import hashlib
import io
import logging
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from PIL import Image
from supernote.notebook import load

from inkbridge.adapters.supernote.rewrite import RewriteError, check_page, replace_ink
from inkbridge.adapters.supernote.strokes import read_strokes
from inkbridge.rendering.handstrokes import TooLong, text_to_strokes
from inkbridge.rendering.png import render_page_png
from inkbridge.rendering.relayout import LayoutError, read_layout, relayout

log = logging.getLogger(__name__)


@dataclass
class CleanupSummary:
    requested: int = 0  # new requests from ticked Notion boxes
    cleaned: int = 0
    waiting: int = 0  # notebooks not quiet yet, or not synced yet
    failed: int = 0
    messages: list[str] = field(default_factory=list)


def _ts(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


class CleanupPass:
    def __init__(
        self,
        state,
        publisher,
        writer_factory: Callable[[], object],
        has_full_access: Callable[[], bool],
        font: Callable[[], bytes | None],
        quiet_seconds: int = 600,
        clock: Callable[[], float] = time.time,
        labeller=None,
        tidy: bool = True,
        notebooks: tuple[str, ...] = (),
        keep_original: bool = False,
    ) -> None:
        self.state = state
        self.publisher = publisher
        self.writer_factory = writer_factory
        self.has_full_access = has_full_access
        self.font = font
        self.quiet_seconds = quiet_seconds
        self.clock = clock
        self.labeller = labeller  # Claude reading the layout; None writes top to bottom
        self.tidy = tidy
        self.notebooks = {n.lower().removesuffix(".note") for n in notebooks}
        self.keep_original = keep_original

    def run(self) -> CleanupSummary:
        out = CleanupSummary()
        self._notion_requests(out)
        pending = [r for r in self.state.pending_cleanups() if self._allowed(r, out)]
        if not pending:
            return out
        font = self.font()
        if not font:
            out.messages.append(
                f"{len(pending)} page(s) wait for clean-up: the handwriting font isn't set or "
                "can't be read (handwriting_font)"
            )
            return out
        if not self.has_full_access():
            out.messages.append(
                f"{len(pending)} page(s) wait for clean-up: connect Google Drive again with full "
                "access (status page, /drive)"
            )
            return out
        writer = self.writer_factory()
        by_file: dict[str, list[dict]] = {}
        for req in pending:
            by_file.setdefault(req["notebook_file_id"], []).append(req)
        for reqs in by_file.values():
            try:
                self._clean_file(writer, font, reqs, out)
            except Exception as exc:
                log.exception("clean-up failed for %s", reqs[0]["notebook_rel_path"])
                out.messages.append(f"{reqs[0]['notebook_rel_path']}: {exc}")
        return out

    def _allowed(self, req: dict, out: CleanupSummary) -> bool:
        if not self.notebooks:
            return True
        name = req["notebook_rel_path"].rsplit("/", 1)[-1].lower().removesuffix(".note")
        if name in self.notebooks:
            return True
        self._fail(req, "clean-up is limited to other notebooks (clean_notebooks)", out)
        return False

    def _notion_requests(self, out: CleanupSummary) -> None:
        fetch = getattr(self.publisher, "clean_requests", None)
        if fetch is None:
            return
        for notion_id in fetch():
            key = self.state.sync_key_for(notion_id)
            page = self.state.get(key) if key else None
            if not page:
                continue  # a section of a split notebook, or not InkBridge's record
            if self.state.request_cleanup(key, page.content_hash, "notion"):
                out.requested += 1
                self.state.event(key, "clean-requested", "Clean up ticked in Notion")

    def _fail(self, req: dict, why: str, out: CleanupSummary) -> None:
        self.state.finish_cleanup(req["sync_key"], "failed", why)
        self.state.event(req["sync_key"], "clean-failed", why)
        out.failed += 1
        out.messages.append(f"{req['notebook_rel_path']} p{req['page_index'] + 1}: {why}")

    def _write(self, nb, index: int, text: str, font: bytes):
        """The page's new strokes: in place, keeping the layout, when Claude can read it;
        else the transcript top to bottom."""
        if self.labeller is None:
            return text_to_strokes(text, font)
        ink = [s for s in read_strokes(nb.pages[index].totalpath) if s.drawn]
        if not ink:
            return text_to_strokes(text, font)
        scan = Image.open(io.BytesIO(render_page_png(nb, index)))
        try:
            items = read_layout(ink, scan, text, self.labeller)
        except (ValueError, KeyError, TypeError) as exc:
            raise LayoutError(f"couldn't read the page's layout: {exc}") from exc
        return relayout(ink, items, font, scan, tidy=self.tidy)

    def _clean_file(self, writer, font: bytes, reqs: list[dict], out: CleanupSummary) -> None:
        first = reqs[0]
        drive_id = first["source_id"]
        if not drive_id or not first["complete"]:
            out.waiting += 1
            return  # not fully synced yet
        meta = writer.file_state(drive_id)
        if meta.get("trashed"):
            for r in reqs:
                self._fail(r, "notebook is no longer on Drive", out)
            return
        if meta.get("md5Checksum") != first["fingerprint"]:
            out.waiting += 1
            return  # changed since the last sync: transcribe the new version first
        if self.clock() - _ts(meta["modifiedTime"]) < self.quiet_seconds:
            out.waiting += 1
            return  # maybe still being written or synced from the tablet

        data = writer.download(drive_id)
        if hashlib.md5(data).hexdigest() != meta.get("md5Checksum"):
            out.waiting += 1
            return
        nb = load(io.BytesIO(data))

        pages: dict[str, tuple] = {}
        todo: list[dict] = []
        for r in reqs:
            if r["content_hash"] != r["wanted_hash"]:
                self._fail(r, "the page changed after it was marked; mark it again", out)
                continue
            text = self.state.page_text(r["sync_key"], r["content_hash"])
            if not text or not text.strip():
                self._fail(r, "no transcript to write", out)
                continue
            if "[illegible]" in text:
                self._fail(r, "part of the page couldn't be read ([illegible]); fix it in "
                              "Notion or rewrite it, then mark again", out)
                continue
            try:
                index = check_page(nb, r["page_id"])
                strokes, image = self._write(nb, index, text, font)
            except (RewriteError, TooLong, LayoutError) as exc:
                self._fail(r, str(exc), out)
                continue
            pages[r["page_id"]] = (strokes, image)
            todo.append(r)
        if not todo:
            return

        try:
            new = replace_ink(data, pages, keep_original=self.keep_original)
        except RewriteError as exc:
            for r in todo:
                self._fail(r, f"not rewritten: {exc}", out)
            return

        # Keep the original first: nothing is rewritten unless it is safe in Notion.
        name = first["notebook_rel_path"].rsplit("/", 1)[-1]
        stamp = time.strftime("%Y%m%d-%H%M", time.gmtime(self.clock()))
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(name, data)
        for r in todo:
            index = check_page(nb, r["page_id"])
            scan = render_page_png(nb, index)
            before = self.state.get(r["sync_key"])
            current = self.publisher.last_edited(r["notion_page_id"])
            edited = self.publisher.archive_original(
                r["notion_page_id"], f"{name.removesuffix('.note')} p{index + 1} {stamp}.zip",
                archive.getvalue(), scan,
            )
            if before and before.notion_last_edited == current:
                # Our own write; keep the conflict check meaningful for the owner's edits.
                self.state.set_last_edited(r["sync_key"], edited)

        latest = writer.file_state(drive_id)
        if latest.get("md5Checksum") != meta.get("md5Checksum"):
            out.waiting += 1
            out.messages.append(f"{first['notebook_rel_path']}: changed while cleaning; "
                                "will try again")
            return
        writer.overwrite(drive_id, new)
        for r in todo:
            self.state.finish_cleanup(r["sync_key"], "done")
            done = "clean copy added after it" if self.keep_original else "rewritten"
            self.state.event(r["sync_key"], "cleaned", f"page {r['page_index'] + 1} {done}")
            out.cleaned += 1
