"""Supernote → Notion, return trip: turn pen marks on sent PDFs into proposed edits (Phase 4).

Each poll:
1. List InkBridge's Drive folder as the service account (it has reader access; the tablet's
   `.mark` files aren't visible to the drive.file OAuth client, which only sees its own
   files). A PDF with a `.mark` whose checksum changed is read.
2. For each annotated page, keep only ink added since the last read, group it, and ask
   Claude what it means, with the printed page underneath and the block bands from the page
   map recorded at render time (ADR 0007).
3. Write each proposal to the "Proposed edits" database. One Claude is sure enough of
   (`auto_apply`) is applied at once, if the block still reads as printed (ADR 0012). With
   `auto_apply: all` (the default, ADR 0015) every edit is applied and unsure ones are marked
   " [?]" on the page; a conflict puts the pen's version under the owner's text, marked
   [?]. The database is then a log and the place to Undo.
4. Rows the user set to Apply are applied, if the block still reads as printed; rows set to
   Dismiss are closed; rows set to Undo are reverted, if the block still reads as InkBridge
   left it. Apply on an applied row with corrected text swaps in the correction. See
   adapters/notion/review.py.

Pages filed into a notebook (ADR 0014) work the same way: when that notebook's checksum
changes, InkBridge reads the ink on its filed pages, with each page's background (the printed
page) in place of the PDF.

The `.mark`, the PDF and the notebook are only downloaded, never written (ADR 0007, CLAUDE.md
rules).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import PurePosixPath

import numpy as np

from inkbridge.adapters.notion import review as rv
from inkbridge.adapters.supernote.mark import MarkPage
from inkbridge.sync import ink
from inkbridge.sync.retry import Backoff

log = logging.getLogger(__name__)

API = "https://www.googleapis.com/drive/v3"
WORK_W, WORK_H = 1200, 1600  # what the model sees; boxes come back in this space


@dataclass
class AnnotationSummary:
    files: int = 0  # annotation files read
    pages: int = 0  # pages with new ink
    proposed: int = 0
    applied: int = 0
    auto_applied: int = 0
    flagged: int = 0  # put on a page marked [?] for the owner to check
    undone: int = 0
    dismissed: int = 0
    conflicts: int = 0
    errors: int = 0
    messages: list[str] = field(default_factory=list)


def mark_for(pdf_name: str, files: dict[str, dict]) -> dict | None:
    """The tablet's annotation file for a PDF: `X.pdf.mark` (current firmware) or `X.mark`."""
    stem = PurePosixPath(pdf_name).stem
    return files.get(f"{pdf_name}.mark") or files.get(f"{stem}.mark")


class DriveFolder:
    """The service account's read-only view of InkBridge's folder."""

    def __init__(self, session) -> None:
        self.session = session

    def files(self, folder_id: str) -> dict[str, dict]:
        out, token = {}, None
        while True:
            params = {
                "q": f"'{folder_id}' in parents and trashed = false",
                "fields": "nextPageToken, files(id, name, md5Checksum, modifiedTime, size)",
                "pageSize": 1000,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if token:
                params["pageToken"] = token
            resp = self.session.get(f"{API}/files", params=params, timeout=60)
            if resp.status_code >= 400:
                raise RuntimeError(f"Drive {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            for f in data.get("files", []):
                out[f["name"]] = f
            token = data.get("nextPageToken")
            if not token:
                return out

    def meta(self, file_id: str) -> dict | None:
        """md5 and modified time of a file, or None when the service account can't see it."""
        resp = self.session.get(
            f"{API}/files/{file_id}",
            params={"fields": "id,md5Checksum,modifiedTime,trashed", "supportsAllDrives": "true"},
            timeout=60,
        )
        if resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise RuntimeError(f"Drive {resp.status_code}: {resp.text[:300]}")
        return resp.json()

    def download(self, file_id: str) -> bytes:
        resp = self.session.get(
            f"{API}/files/{file_id}", params={"alt": "media", "supportsAllDrives": "true"},
            timeout=120,
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Drive {resp.status_code}: {resp.text[:300]}")
        return resp.content


def render_pdf_page(pdf: bytes, page: int, size: tuple[int, int]):
    import pypdfium2 as pdfium

    doc = pdfium.PdfDocument(pdf)
    try:
        p = doc[page - 1]
        img = p.render(scale=size[0] / p.get_width()).to_pil()
    finally:
        doc.close()
    return img.convert("RGB").resize(size)


def _blank(size: tuple[int, int]):
    from PIL import Image

    return Image.new("RGB", size, "white")


def _scale_regions(regs: list[ink.Region], f: float) -> list[ink.Region]:
    return [ink.Region(r.block_id, r.type, r.text, int(r.top * f), int(r.bottom * f)) for r in regs]


class Annotations:
    def __init__(self, folder: DriveFolder, board, reader, state, pages_data_source_id=None,
                 render_page=render_pdf_page, read_mark=None, auto_apply: str = "off",
                 read_filed=None) -> None:
        self.folder = folder
        self.board = board
        self.reader = reader
        self.state = state
        self.pages_data_source_id = pages_data_source_id
        self._render_page = render_page
        self.auto_apply = auto_apply
        if read_mark is None:
            from inkbridge.adapters.supernote.mark import read_mark
        self._read_mark = read_mark
        if read_filed is None:
            from inkbridge.adapters.supernote.mark import read_filed
        self._read_filed = read_filed
        self._board_ready = False
        self.backoff = Backoff()  # files that keep failing to be read
        # Pages whose edits were only partly recorded (Notion failed midway): (page, printed
        # page, its regions, the edits left). Finished first, so none is made twice.
        self._unfinished: dict[tuple[str, int], tuple] = {}

    def _board(self) -> None:
        if self._board_ready:
            return
        meta = self.state.get_meta()
        ds = self.board.ensure(meta.get("review_data_source_id"), self.pages_data_source_id)
        if ds != meta.get("review_data_source_id"):
            self.state.set_meta(review_data_source_id=ds)
        self._board_ready = True

    def run(self, dry_run: bool = False) -> AnnotationSummary:
        s = AnnotationSummary()
        folder_id = self.state.get_meta().get("send_folder_id")
        sent = self.state.sent_files()
        if folder_id and sent:
            files = self.folder.files(folder_id)
            for row in sent:
                mark = mark_for(row["file_name"], files)
                if not mark:
                    continue
                fp = mark.get("md5Checksum") or mark.get("modifiedTime") or ""
                if fp == self.state.mark_fingerprint(row["drive_file_id"]):
                    continue
                if self.backoff.waiting((row["drive_file_id"], fp)):
                    continue
                try:
                    if not dry_run:
                        self._board()
                    self._one(row, mark, s, dry_run)
                    if not dry_run:
                        self.state.save_mark(row["drive_file_id"], mark["id"], fp)
                    s.files += 1
                    self.backoff.ok((row["drive_file_id"], fp))
                except Exception as exc:
                    self.backoff.failed((row["drive_file_id"], fp))
                    log.exception("annotations on %s failed", row["file_name"])
                    s.errors += 1
                    s.messages.append(f"{row['file_name']}: {exc}")
        self._filed(s, dry_run)
        if not dry_run and self.state.get_meta().get("review_data_source_id"):
            try:
                self._board()
                self._decisions(s)
            except Exception as exc:
                log.exception("applying approved edits failed")
                s.errors += 1
                s.messages.append(f"Proposed edits: {exc}")
        return s

    # --- pages filed into notebooks (ADR 0014) ------------------------------------------
    def _filed(self, s: AnnotationSummary, dry_run: bool) -> None:
        filed = getattr(self.state, "filed_notebooks", None)
        for source_id, keys in (filed() if filed else {}).items():
            key = f"notebook:{source_id}"
            if self.backoff.waiting(key):
                continue
            try:
                meta = self.folder.meta(source_id)
                if meta is None or meta.get("trashed"):
                    continue
                fp = meta.get("md5Checksum") or meta.get("modifiedTime") or ""
                if fp == self.state.mark_fingerprint(key):
                    continue
                if not dry_run:
                    self._board()
                rows = [(r, self.state.filed_pages(k)) for k in keys
                        if (r := self.state.sent_file(k))]
                wanted = {pid for _, pages in rows for _, pid in pages}
                found = self._read_filed(self.folder.download(source_id), wanted)
                for row, pages in rows:
                    marks = [MarkPage(n, found[pid][0]) for n, pid in pages if pid in found]
                    backs = {n: found[pid][1] for n, pid in pages if pid in found}

                    def page_image(n, size, backs=backs):
                        img = backs.get(n)
                        return img.resize(size) if img is not None else _blank(size)

                    self._pages(row, marks, page_image, s, dry_run)
                if not dry_run:
                    self.state.save_mark(key, source_id, fp)
                s.files += 1
                self.backoff.ok(key)
            except Exception as exc:
                self.backoff.failed(key)
                log.exception("annotations on filed pages in %s failed", source_id)
                s.errors += 1
                s.messages.append(f"filed pages in a notebook: {exc}")

    # --- reading new ink --------------------------------------------------------------
    def _one(self, row: dict, mark: dict, s: AnnotationSummary, dry_run: bool) -> None:
        pages = self._read_mark(self.folder.download(mark["id"]))
        pdf: list[bytes] = []

        def page_image(n, size):
            if not pdf:
                pdf.append(self.folder.download(row["drive_file_id"]))
            return self._render_page(pdf[0], n, size)

        self._pages(row, pages, page_image, s, dry_run)

    def _pages(self, row: dict, pages, page_image, s: AnnotationSummary, dry_run: bool) -> None:
        """Turn the new ink on each page into proposals. `page_image(n, (w, h))` is printed
        page n as the tablet shows it under the ink."""
        page_map = {int(k): v for k, v in json.loads(row["page_map"]).items()}
        snapshot = {b[0]: (b[1], b[2]) for b in json.loads(row["snapshot"])}
        for mp in pages:
            self._finish(row, mp.pdf_page, s)
            prev_png = self.state.mark_ink(row["drive_file_id"], mp.pdf_page)
            prev = ink.png_mask(prev_png) if prev_png else None
            fresh = ink.new_ink(mp.ink, prev)
            if fresh.sum() < ink.MIN_NEW_PIXELS:
                continue
            s.pages += 1
            w, h = mp.size
            page_img = page_image(mp.pdf_page, (w, h))
            regs = ink.regions(page_map.get(mp.pdf_page, []), snapshot, w, h)
            proposals = self._interpret(page_img, mp.ink, fresh, regs)
            log.info("%s p.%d: %d proposal(s)", row["file_name"], mp.pdf_page, len(proposals))
            if dry_run:
                for p in proposals:
                    s.messages.append(f"{row['file_name']} p.{mp.pdf_page}: {p.action} "
                                      f"{p.summary} [{p.confidence}]")
                s.proposed += len(proposals)
                continue
            self._unfinished[row["drive_file_id"], mp.pdf_page] = (
                mp, page_img, regs, list(proposals))
            self._finish(row, mp.pdf_page, s)

    def _finish(self, row: dict, pdf_page: int, s: AnnotationSummary) -> None:
        """Record a page's edits, then its ink as read. If Notion fails midway, the edits left
        are recorded next time, without asking Claude again."""
        job = self._unfinished.get((row["drive_file_id"], pdf_page))
        if job is None:
            return
        mp, page_img, regs, left = job
        while left:
            row_id, prop = self._record(row, mp, page_img, regs, left[0])
            p = left.pop(0)
            s.proposed += 1
            if rv.auto_ok(p.action, p.confidence, prop["proposed"], self.auto_apply):
                self._apply(row_id, prop, p.action, prop["printed"], prop["proposed"], s,
                            rv.AUTO_APPLIED,
                            flag=rv.flagged(p.confidence, prop["proposed"], self.auto_apply))
        self.state.save_mark_ink(row["drive_file_id"], pdf_page, ink.mask_png(mp.ink))
        del self._unfinished[row["drive_file_id"], pdf_page]

    def _interpret(self, page_img, all_ink: np.ndarray, fresh: np.ndarray, regs):
        h, w = fresh.shape
        f = WORK_W / w
        img = ink.overlay(page_img, all_ink, fresh).resize((WORK_W, int(h * f)))
        proposals = self.reader.read(img, _scale_regions(regs, f))
        for p in proposals:
            p.box = [int(v / f) for v in p.box] if p.box else []
        return proposals

    def _record(self, row, mp, page_img, regs, p) -> tuple[str, dict]:
        """Add the edit to the "Proposed edits" database and to state."""
        by_id = {r.block_id: r for r in regs}
        reg = by_id.get(p.block_id) if p.block_id else None
        printed = reg.text if reg else ""
        if p.action in ("check", "uncheck", "delete_block"):
            proposed = ""
        else:
            proposed = p.text
        crop = None
        if p.box:
            w, h = mp.size
            b = ink.Box(*p.box)
            if b.x1 > b.x0 and b.y1 > b.y0:
                crop = ink.crop_png(page_img, mp.ink, ink.Box(max(0, b.x0), max(0, b.y0),
                                                              min(w, b.x1), min(h, b.y1)))
        title = self.state.get_sent(row["notion_page_id"])
        row_id = self.board.add(
            summary=p.summary, action=p.action, page_id=row["notion_page_id"],
            page_title=title.title if title else row["file_name"], block_id=p.block_id,
            printed=printed, proposed=proposed, confidence=p.confidence,
            source=f"{row['file_name']}, page {mp.pdf_page}", crop=crop,
        )
        self.state.add_proposal(row_id, row["drive_file_id"], mp.pdf_page, row["notion_page_id"],
                                p.block_id, p.action, printed)
        return row_id, {**self.state.get_proposal(row_id), "proposed": proposed}

    # --- the user's decisions ---------------------------------------------------------
    def _decisions(self, s: AnnotationSummary) -> None:
        for d in self.board.decided():
            prop = self.state.get_proposal(d["row_id"])
            if prop is None:
                continue
            was = prop["status"]
            if d["status"] == rv.UNDO:
                self._undo(d["row_id"], prop, s)
                continue
            if was == "Dismissed":
                continue
            if was in rv.DONE_STATES:
                if d["status"] == rv.APPLY and d["proposed"] != (prop["applied_text"] or ""):
                    self._correct(d, prop, s)
                else:
                    # Already done; put the row back rather than apply twice.
                    self.board.set_status(d["row_id"], was)
                continue
            if d["status"] == rv.DISMISS:
                self.state.set_proposal(d["row_id"], "Dismissed")
                s.dismissed += 1
                continue
            action = rv.ACTION_OF.get(d.get("change") or "", prop["action"])
            self._apply(d["row_id"], prop, action, prop["printed"], d["proposed"], s, rv.APPLIED)

    def _apply(self, row_id, prop, action, printed, text, s: AnnotationSummary, status,
               flag: bool = False) -> bool:
        """Apply one change and record it, or mark the row Conflict / Failed. In review by
        exception (`auto_apply: all`), a conflict also puts the pen's version on the page
        under the owner's text, marked [?] (ADR 0015)."""
        try:
            result, undo = self.board.apply(action, prop["notion_page_id"], prop["block_id"],
                                            printed, text, flag=flag)
        except rv.ConflictError as exc:
            note = f"Not applied: {exc}."
            if status == rv.AUTO_APPLIED and self.auto_apply == "all":
                try:
                    note += " " + self.board.add_tablet_line(
                        prop["notion_page_id"], prop["block_id"], rv.tablet_line(action, printed, text))
                    s.flagged += 1
                except Exception as line_exc:  # noqa: BLE001 - the row still records it
                    log.warning("couldn't add the tablet's version to the page: %s", line_exc)
            self._conflict(row_id, prop, note, s)
            return False
        except Exception as exc:
            log.exception("applying %s failed", row_id)
            self.state.set_proposal(row_id, rv.FAILED, str(exc)[:500])
            self._show(row_id, rv.FAILED, f"Failed: {exc}"[:1900])
            s.errors += 1
            s.messages.append(f"Applying a proposed edit: {exc}")
            return False
        undo = dict(undo, action=action) if undo else {}
        if status == rv.AUTO_APPLIED:
            result += " Set Status to Undo to revert."
        # In state first: the page has the change now, whatever happens to its row.
        self.state.set_applied(row_id, status, result, undo, text)
        self._show(row_id, status, result)
        if flag:
            s.flagged += 1
        if status == rv.AUTO_APPLIED:
            s.auto_applied += 1
        else:
            s.applied += 1
        return True

    def _show(self, row_id: str, status: str, result: str) -> None:
        """Set the row's Status and Result. The change itself is done and in state, so a
        failure here must not make it happen again."""
        try:
            self.board.set_status(row_id, status, result)
        except Exception as exc:  # noqa: BLE001
            log.warning("couldn't update the Proposed edits row %s: %s", row_id, exc)

    def _conflict(self, row_id, prop, note: str, s: AnnotationSummary) -> None:
        self.state.set_proposal(row_id, rv.CONFLICT, note)
        self._show(row_id, rv.CONFLICT, note)
        self.state.event(prop["notion_page_id"], "conflict", f"proposed edit: {note}")
        s.conflicts += 1

    def _revert(self, row_id, prop, s: AnnotationSummary) -> str | None:
        """Undo an applied change on the page. Returns the message, or None if it can't be
        undone; then the row keeps its applied status (the page still carries the change)
        with the reason in Result."""
        undo = json.loads(prop["undo"] or "{}")
        try:
            if not undo:
                raise rv.ConflictError("InkBridge has no record of how to revert this one; use "
                                       "the page's history")
            return self.board.undo(undo)
        except rv.ConflictError as exc:
            note = f"Not undone: {exc}."
            self.board.set_status(row_id, prop["status"], note)
            self.state.set_proposal(row_id, prop["status"], note)
            self.state.event(prop["notion_page_id"], "conflict", f"undo: {exc}")
            s.conflicts += 1
            return None

    def _undo(self, row_id, prop, s: AnnotationSummary) -> None:
        if prop["status"] not in rv.DONE_STATES:
            # Nothing on the page to revert: put the row back as it was.
            back = {"Dismissed": rv.DISMISS}.get(prop["status"], prop["status"])
            self.board.set_status(row_id, back, "Nothing to undo: this edit wasn't applied.")
            return
        try:
            msg = self._revert(row_id, prop, s)
        except Exception as exc:
            log.exception("undoing %s failed", row_id)
            self.board.set_status(row_id, rv.FAILED, f"Undo failed: {exc}"[:1900])
            self.state.set_proposal(row_id, rv.FAILED, str(exc)[:500])
            s.errors += 1
            s.messages.append(f"Undoing a proposed edit: {exc}")
            return
        if msg is None:
            return
        self.board.set_status(row_id, rv.UNDONE, msg)
        self.state.set_proposal(row_id, rv.UNDONE, msg)
        s.undone += 1

    def _correct(self, d: dict, prop, s: AnnotationSummary) -> None:
        """Apply on an applied row whose Proposed text was changed: revert, then apply the
        corrected text against the printed block."""
        undo = json.loads(prop["undo"] or "{}")
        action = undo.get("action") or prop["action"]
        if action not in ("replace_text", "add_text", "note"):
            self.board.set_status(d["row_id"], prop["status"],
                                  "Nothing to correct: only text edits take new text.")
            return
        try:
            if self._revert(d["row_id"], prop, s) is None:
                return
        except Exception as exc:
            log.exception("correcting %s failed", d["row_id"])
            self.board.set_status(d["row_id"], rv.FAILED, f"Correction failed: {exc}"[:1900])
            self.state.set_proposal(d["row_id"], rv.FAILED, str(exc)[:500])
            s.errors += 1
            return
        self._apply(d["row_id"], prop, action, prop["printed"], d["proposed"], s, rv.APPLIED)
