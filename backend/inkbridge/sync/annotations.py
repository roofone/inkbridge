"""Supernote → Notion, return trip: turn pen marks on sent PDFs into proposed edits (Phase 4).

Each poll:
1. List InkBridge's Drive folder as the service account (it has reader access; the tablet's
   `.mark` files aren't visible to the drive.file OAuth client, which only sees its own
   files). A PDF with a `.mark` whose checksum changed is read.
2. For each annotated page, keep only ink added since the last read, group it, and ask
   Claude what it means, with the printed page underneath and the block bands from the page
   map recorded at render time (ADR 0007).
3. Write each proposal to the "Proposed edits" database. Nothing on the page changes.
4. Rows the user set to Apply are applied, if the block still reads as printed; rows set to
   Dismiss are closed. See adapters/notion/review.py.

The `.mark` and the PDF are only downloaded, never written (ADR 0007, CLAUDE.md rules).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import PurePosixPath

import numpy as np

from inkbridge.adapters.notion import review as rv
from inkbridge.sync import ink

log = logging.getLogger(__name__)

API = "https://www.googleapis.com/drive/v3"
WORK_W, WORK_H = 1200, 1600  # what the model sees; boxes come back in this space


@dataclass
class AnnotationSummary:
    files: int = 0  # annotation files read
    pages: int = 0  # pages with new ink
    proposed: int = 0
    applied: int = 0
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


def _scale_regions(regs: list[ink.Region], f: float) -> list[ink.Region]:
    return [ink.Region(r.block_id, r.type, r.text, int(r.top * f), int(r.bottom * f)) for r in regs]


class Annotations:
    def __init__(self, folder: DriveFolder, board, reader, state, pages_data_source_id=None,
                 render_page=render_pdf_page, read_mark=None) -> None:
        self.folder = folder
        self.board = board
        self.reader = reader
        self.state = state
        self.pages_data_source_id = pages_data_source_id
        self._render_page = render_page
        if read_mark is None:
            from inkbridge.adapters.supernote.mark import read_mark
        self._read_mark = read_mark
        self._board_ready = False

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
                try:
                    if not dry_run:
                        self._board()
                    self._one(row, mark, s, dry_run)
                    if not dry_run:
                        self.state.save_mark(row["drive_file_id"], mark["id"], fp)
                    s.files += 1
                except Exception as exc:
                    log.exception("annotations on %s failed", row["file_name"])
                    s.errors += 1
                    s.messages.append(f"{row['file_name']}: {exc}")
        if not dry_run and self.state.get_meta().get("review_data_source_id"):
            try:
                self._board()
                self._decisions(s)
            except Exception as exc:
                log.exception("applying approved edits failed")
                s.errors += 1
                s.messages.append(f"Proposed edits: {exc}")
        return s

    # --- reading new ink --------------------------------------------------------------
    def _one(self, row: dict, mark: dict, s: AnnotationSummary, dry_run: bool) -> None:
        pages = self._read_mark(self.folder.download(mark["id"]))
        page_map = {int(k): v for k, v in json.loads(row["page_map"]).items()}
        snapshot = {b[0]: (b[1], b[2]) for b in json.loads(row["snapshot"])}
        pdf = None
        for mp in pages:
            prev_png = self.state.mark_ink(row["drive_file_id"], mp.pdf_page)
            prev = ink.png_mask(prev_png) if prev_png else None
            fresh = ink.new_ink(mp.ink, prev)
            if fresh.sum() < ink.MIN_NEW_PIXELS:
                continue
            s.pages += 1
            if pdf is None:
                pdf = self.folder.download(row["drive_file_id"])
            w, h = mp.size
            page_img = self._render_page(pdf, mp.pdf_page, (w, h))
            regs = ink.regions(page_map.get(mp.pdf_page, []), snapshot, w, h)
            proposals = self._interpret(page_img, mp.ink, fresh, regs)
            log.info("%s p.%d: %d proposal(s)", row["file_name"], mp.pdf_page, len(proposals))
            if dry_run:
                for p in proposals:
                    s.messages.append(f"{row['file_name']} p.{mp.pdf_page}: {p.action} "
                                      f"{p.summary} [{p.confidence}]")
                s.proposed += len(proposals)
                continue
            for p in proposals:
                self._propose(row, mp, page_img, regs, p)
                s.proposed += 1
            self.state.save_mark_ink(row["drive_file_id"], mp.pdf_page, ink.mask_png(mp.ink))

    def _interpret(self, page_img, all_ink: np.ndarray, fresh: np.ndarray, regs):
        h, w = fresh.shape
        f = WORK_W / w
        img = ink.overlay(page_img, all_ink, fresh).resize((WORK_W, int(h * f)))
        proposals = self.reader.read(img, _scale_regions(regs, f))
        for p in proposals:
            p.box = [int(v / f) for v in p.box] if p.box else []
        return proposals

    def _propose(self, row, mp, page_img, regs, p) -> None:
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

    # --- the user's decisions ---------------------------------------------------------
    def _decisions(self, s: AnnotationSummary) -> None:
        for d in self.board.decided():
            prop = self.state.get_proposal(d["row_id"])
            if prop is None or prop["status"] == "Dismissed":
                continue
            if prop["status"] == rv.APPLIED:
                # Already done; put the row back rather than apply twice.
                self.board.set_status(d["row_id"], rv.APPLIED)
                continue
            if d["status"] == rv.DISMISS:
                self.state.set_proposal(d["row_id"], "Dismissed")
                s.dismissed += 1
                continue
            action = rv.ACTION_OF.get(d.get("change") or "", prop["action"])
            try:
                result = self.board.apply(action, prop["notion_page_id"], prop["block_id"],
                                          prop["printed"], d["proposed"])
            except rv.ConflictError as exc:
                self.board.set_status(d["row_id"], rv.CONFLICT, f"Not applied: {exc}.")
                self.state.set_proposal(d["row_id"], rv.CONFLICT, str(exc))
                self.state.event(prop["notion_page_id"], "conflict", f"proposed edit: {exc}")
                s.conflicts += 1
                continue
            except Exception as exc:
                log.exception("applying %s failed", d["row_id"])
                self.board.set_status(d["row_id"], rv.FAILED, f"Failed: {exc}"[:1900])
                self.state.set_proposal(d["row_id"], rv.FAILED, str(exc)[:500])
                s.errors += 1
                s.messages.append(f"Applying a proposed edit: {exc}")
                continue
            self.board.set_status(d["row_id"], rv.APPLIED, result)
            self.state.set_proposal(d["row_id"], rv.APPLIED, result)
            s.applied += 1
