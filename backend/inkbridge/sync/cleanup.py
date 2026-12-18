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

from inkbridge.adapters.supernote.rewrite import (
    RewriteError,
    check_page,
    remove_page,
    replace_ink,
    restore_page,
)
from inkbridge.adapters.supernote.strokes import read_strokes
from inkbridge.rendering.handstrokes import TooLong, text_to_strokes
from inkbridge.rendering.png import render_page_png
from inkbridge.rendering.relayout import (
    LayoutError,
    margin_line,
    read_layout,
    relayout,
    ruled_lines,
    writing_rules,
)

log = logging.getLogger(__name__)


@dataclass
class CleanupSummary:
    requested: int = 0  # new requests from ticked Notion boxes
    cleaned: int = 0
    waiting: int = 0  # notebooks not quiet yet, or not synced yet
    failed: int = 0
    undone: int = 0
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
        if getattr(self.state, "pending_undos", None):
            self._undo(out)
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
        for method, style in (("restructure_requests", "restructure"),
                              ("clean_requests", "layout")):
            fetch = getattr(self.publisher, method, None)
            if fetch is None:
                continue
            for notion_id in fetch():
                key = self.state.sync_key_for(notion_id)
                page = self.state.get(key) if key else None
                if not page:
                    continue  # a section of a split notebook, or not InkBridge's record
                if self.state.request_cleanup(key, page.content_hash, "notion", style=style):
                    out.requested += 1
                    box = "Restructure" if style == "restructure" else "Clean up"
                    self.state.event(key, "clean-requested", f"{box} ticked in Notion")

    def _fail(self, req: dict, why: str, out: CleanupSummary) -> None:
        self.state.finish_cleanup(req["sync_key"], "failed", why)
        self.state.event(req["sync_key"], "clean-failed", why)
        out.failed += 1
        out.messages.append(f"{req['notebook_rel_path']} p{req['page_index'] + 1}: {why}")

    def _write(self, nb, index: int, text: str, font: bytes, style: str = "layout"):
        """The page's new strokes: in place, keeping the layout, when Claude can read it;
        else the transcript top to bottom. `restructure`: the notes reorganised by Claude,
        written top to bottom."""
        if style == "restructure":
            scan = Image.open(io.BytesIO(render_page_png(nb, index)))
            rules, step = writing_rules(ruled_lines(scan))
            margin = margin_line(scan)
            reorganise = getattr(self.labeller, "restructure", None)
            if reorganise is not None:
                try:
                    text = reorganise(text, max_lines=len(rules) or 30)
                except (ValueError, KeyError, TypeError) as exc:
                    raise LayoutError(f"couldn't reorganise the notes: {exc}") from exc
            return text_to_strokes(text, font, rules=rules, step=step,
                                   left=None if margin is None else margin + 28)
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
                strokes, image = self._write(nb, index, text, font, r.get("style") or "layout")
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
        archived: dict[str, str] = {}
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(name, data)
        for r in todo:
            index = check_page(nb, r["page_id"])
            scan = render_page_png(nb, index)
            before = self.state.get(r["sync_key"])
            current = self.publisher.last_edited(r["notion_page_id"])
            archived[r["sync_key"]] = f"{name.removesuffix('.note')} p{index + 1} {stamp}.zip"
            edited = self.publisher.archive_original(
                r["notion_page_id"], archived[r["sync_key"]], archive.getvalue(), scan,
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
        written = load(io.BytesIO(new))
        ids = [p.page_id for p in written.pages]
        for r in todo:
            out_key, mode = r["sync_key"], "replaced"
            if self.keep_original:
                after = ids[ids.index(r["page_id"]) + 1]
                out_key, mode = f"{r['notebook_file_id']}:{after}", "added"
            if hasattr(self.state, "record_cleaned"):
                self.state.record_cleaned(out_key, r["sync_key"], mode, archived.get(r["sync_key"]))
        for r in todo:
            self.state.finish_cleanup(r["sync_key"], "done")
            done = "clean copy added after it" if self.keep_original else "rewritten"
            self.state.event(r["sync_key"], "cleaned", f"page {r['page_index'] + 1} {done}")
            out.cleaned += 1

    # --- undo -----------------------------------------------------------------------------
    def _undo(self, out: CleanupSummary) -> None:
        """Undo asked for (circled u, or the record's "Undo clean-up" box): an added clean page
        is taken out again; a page cleaned in place gets its archived ink back. The notebook as
        it is now is archived in Notion first, so ink written since the clean-up isn't lost."""
        fetch = getattr(self.publisher, "undo_requests", None)
        for notion_id in fetch() if fetch else []:
            key = self.state.sync_key_for(notion_id)
            if key and self.state.request_undo(key, "notion"):
                self.state.event(key, "undo-requested", "Undo clean-up ticked in Notion")
        pending = [r for r in self.state.pending_undos() if self._allowed_undo(r)]
        if not pending:
            return
        if not self.has_full_access():
            out.messages.append(f"{len(pending)} undo(s) wait: connect Google Drive again with "
                                "full access (status page, /drive)")
            return
        writer = self.writer_factory()
        by_file: dict[str, list[dict]] = {}
        for req in pending:
            by_file.setdefault(req["notebook_file_id"], []).append(req)
        for reqs in by_file.values():
            try:
                self._undo_file(writer, reqs, out)
            except Exception as exc:
                log.exception("undo failed for %s", reqs[0]["notebook_rel_path"])
                out.messages.append(f"{reqs[0]['notebook_rel_path']}: undo: {exc}")

    def _allowed_undo(self, req: dict) -> bool:
        if not self.notebooks:
            return True
        name = req["notebook_rel_path"].rsplit("/", 1)[-1].lower().removesuffix(".note")
        if name in self.notebooks:
            return True
        self._fail_undo(req, "clean-up is limited to other notebooks (clean_notebooks)", None)
        return False

    def _fail_undo(self, req: dict, why: str, out: CleanupSummary | None) -> None:
        self.state.finish_undo(req["sync_key"], "failed", why)
        self.state.event(req["sync_key"], "undo-failed", why)
        if out is not None:
            out.failed += 1
            out.messages.append(f"{req['notebook_rel_path']} p{req['page_index'] + 1}: {why}")

    def _undo_file(self, writer, reqs: list[dict], out: CleanupSummary) -> None:
        first = reqs[0]
        drive_id = first["source_id"]
        if not drive_id or not first["complete"]:
            out.waiting += 1
            return
        meta = writer.file_state(drive_id)
        if meta.get("trashed"):
            for r in reqs:
                self._fail_undo(r, "notebook is no longer on Drive", out)
            return
        if meta.get("md5Checksum") != first["fingerprint"]:
            out.waiting += 1
            return  # changed since the last sync: read the new version first
        if self.clock() - _ts(meta["modifiedTime"]) < self.quiet_seconds:
            out.waiting += 1
            return
        data = writer.download(drive_id)
        if hashlib.md5(data).hexdigest() != meta.get("md5Checksum"):
            out.waiting += 1
            return

        new, done = data, []
        for r in reqs:
            job = self.state.cleaned_for(r["sync_key"])
            if job is None:
                self._fail_undo(r, "InkBridge has no clean-up of this page to undo", out)
                continue
            page_id = job["out_key"].split(":", 1)[1]
            try:
                if job["mode"] == "added":
                    new = remove_page(new, page_id)
                else:
                    owner = self.state.get(job["original_key"])
                    original = self.publisher.original_file(owner.notion_page_id, job["archive"]) \
                        if owner and job["archive"] else None
                    if original is None:
                        raise RewriteError("the archived original isn't in Notion any more")
                    with zipfile.ZipFile(io.BytesIO(original)) as z:
                        note = next(n for n in z.namelist() if n.endswith(".note"))
                        new = restore_page(new, page_id, z.read(note))
            except (RewriteError, StopIteration, zipfile.BadZipFile) as exc:
                self._fail_undo(r, f"not undone: {exc or 'archive holds no notebook'}", out)
                continue
            done.append((r, job))
        if not done:
            return

        # Keep the notebook as it is now (with anything written since the clean-up).
        name = first["notebook_rel_path"].rsplit("/", 1)[-1]
        stamp = time.strftime("%Y%m%d-%H%M", time.gmtime(self.clock()))
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(name, data)
        nb = load(io.BytesIO(data))
        ids = [p.page_id for p in nb.pages]
        for r, job in done:
            # on the marked page's record, which stays (an added clean page's record goes)
            key = job["original_key"]
            rec = self.state.get(key)
            if rec is None:
                key, rec = r["sync_key"], self.state.get(r["sync_key"])
            index = ids.index(r["page_id"]) if r["page_id"] in ids else r["page_index"]
            current = self.publisher.last_edited(rec.notion_page_id)
            edited = self.publisher.archive_original(
                rec.notion_page_id, f"{name.removesuffix('.note')} p{index + 1} {stamp} undo.zip",
                archive.getvalue(), None, untick="Undo clean-up",
            )
            if rec.notion_last_edited == current:
                self.state.set_last_edited(key, edited)
            if key != r["sync_key"] and r["via"] == "notion":
                self.publisher.untick_undo(r["notion_page_id"])

        latest = writer.file_state(drive_id)
        if latest.get("md5Checksum") != meta.get("md5Checksum"):
            out.waiting += 1
            out.messages.append(f"{first['notebook_rel_path']}: changed while undoing; "
                                "will try again")
            return
        writer.overwrite(drive_id, new)
        for r, job in done:
            self.state.set_cleaned_status(job["out_key"], "undone")
            self.state.finish_undo(r["sync_key"], "done")
            if hasattr(self.state, "drop_mark_request"):  # the old circled c asks no more
                self.state.drop_mark_request(job["original_key"])
            what = "clean page removed" if job["mode"] == "added" else "page put back as written"
            self.state.event(r["sync_key"], "clean-undone", what)
            out.undone += 1
