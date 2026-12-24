"""Notion → Supernote: render chosen pages as PDFs and put them where the tablet syncs.

Rules (see ADR 0007):
- Only InkBridge's own PDFs in its own Drive folder are ever written. Notebooks are never
  touched.
- A page is re-rendered only when Notion says it was edited AND the printed content changed.
- An updated page replaces the PDF in place only when the tablet has no annotations on it.
  If there is a `.mark` file (the Supernote's annotation layer) or InkBridge can't check,
  the new version goes in a new file ("Title (v2).pdf") and the annotated one stays as is.
- If the PDF disappears from Drive (deleted on the tablet), it isn't sent again until the
  page is unticked/unlinked and chosen again.

With a `filer` (option `send_to_notebooks`, ADR 0014) a page goes into a matching notebook
instead, as new pages at its end (sync/filing.py); a changed page is filed again as a new
version after the old one, which stays. With no matching notebook it is sent as a PDF.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import PurePosixPath

from inkbridge.storage.state import SentPage, StateStore

log = logging.getLogger(__name__)

FOLDER_META = "send_folder_id"
KEPT_PDF = "PDF"  # target of a weekly review that couldn't become a notebook: don't try again


@dataclass
class SendSummary:
    sent: int = 0  # first copy on the tablet
    updated: int = 0  # PDF replaced in place
    versioned: int = 0  # new file because the old one has annotations
    unchanged: int = 0
    removed: int = 0  # deleted on the tablet; left alone
    filed: int = 0  # added to the end of a notebook (ADR 0014)
    waiting: int = 0  # to be filed once its notebook is quiet
    trashed: int = 0  # leftover PDFs of filed pages moved to the Drive trash
    errors: int = 0
    messages: list[str] = field(default_factory=list)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def file_stem(title: str) -> str:
    """A file name the tablet and Drive both accept."""
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", title).strip(" .")
    stem = re.sub(r"\s+", " ", stem)[:80].strip()
    return stem or "Untitled"


def unique_name(stem: str, taken: set[str]) -> str:
    name, n = f"{stem}.pdf", 2
    while name in taken:
        name, n = f"{stem} ({n}).pdf", n + 1
    return name


def has_annotations(file_name: str, names: set[str]) -> bool:
    stem = PurePosixPath(file_name).stem
    return f"{file_name}.mark" in names or f"{stem}.mark" in names


class Outbox:
    def __init__(
        self,
        reader,
        writer,
        state: StateStore,
        data_sources: list[str],
        inbox_page: str | None = None,
        folder_name: str = "InkBridge",
        sa_names=None,
        sa_email: str | None = None,
        limit: int = 20,
        notes_page: bool = True,
        render=None,
        filer=None,
        render_page=None,
        clear_inbox: bool = False,
        extra=None,
    ) -> None:
        """`writer` is a DriveWriter. `sa_names(folder_id)` lists the folder as the service
        account sees it (None when it can't); without it, updates always get a new file.
        `extra()` lists more pages to send: the weekly review page, which gets a notebook of
        its own in the Note folder when `filer` is set (else a PDF)."""
        self.reader = reader
        self.writer = writer
        self.state = state
        self.data_sources = data_sources
        self.inbox_page = inbox_page
        self.folder_name = folder_name
        self.sa_names = sa_names
        self.sa_email = sa_email
        self.limit = limit
        self.notes_page = notes_page
        if render is None:
            from inkbridge.rendering.pdf import render
        self._render = render
        self.filer = filer
        self.clear_inbox = clear_inbox
        self.extra = extra
        if render_page is None:
            from inkbridge.sync.annotations import render_pdf_page as render_page
        self._render_page = render_page
        self._schema_done = False
        self._schema_names: list[str] | None = None

    # --- folder -------------------------------------------------------------------
    def folder(self) -> str:
        fid = self.state.get_meta().get(FOLDER_META)
        if fid and self.writer.get(fid):
            return fid
        f = self.writer.create_folder(self.folder_name)
        log.info("created Drive folder %s (%s); move it into Supernote/Document",
                 self.folder_name, f["id"])
        if self.sa_email:
            try:
                self.writer.share_read(f["id"], self.sa_email)
            except Exception as exc:  # noqa: BLE001 - only costs in-place updates
                log.warning("couldn't share the folder with the service account: %s", exc)
        self.state.set_meta(
            send_folder_id=f["id"],
            send_folder_url=f.get("webViewLink")
            or f"https://drive.google.com/drive/folders/{f['id']}",
            send_folder_created_at=_now(),
        )
        return f["id"]

    # --- choosing -----------------------------------------------------------------
    def candidates(self, summary: SendSummary) -> tuple[dict, bool]:
        """Chosen pages by ID, and whether every source answered (else nothing is released)."""
        found: dict = {}
        complete = True
        names = self.filer.names() if self.filer else None
        redo = not self._schema_done or names != self._schema_names
        for ref in self.data_sources:
            try:
                if redo:
                    added = (self.reader.ensure_send_schema(ref, notebooks=names)
                             if names is not None else self.reader.ensure_send_schema(ref))
                    if added:
                        log.info("added %s to %s", ", ".join(added), ref)
                for c in self.reader.ticked(ref):
                    found.setdefault(c.page_id, c)
            except Exception as exc:  # noqa: BLE001
                complete = False
                summary.errors += 1
                summary.messages.append(f"Notion database {ref}: {exc}")
        self._schema_done = complete
        if complete:
            self._schema_names = names
        if self.inbox_page:
            try:
                skipped: list[str] = []
                for c in self.reader.inbox(self.inbox_page, skipped):
                    found.setdefault(c.page_id, c)
                if skipped:
                    complete = False  # don't release a page we merely failed to read
                    summary.errors += len(skipped)
                    summary.messages.extend(f"Send inbox page: {m}" for m in skipped)
            except Exception as exc:  # noqa: BLE001
                complete = False
                summary.errors += 1
                summary.messages.append(f"Send inbox page: {exc}")
        for c in self.extra() if self.extra else []:
            found.setdefault(c.page_id, c)
        return found, complete

    # --- run ----------------------------------------------------------------------
    def run(self) -> SendSummary:
        summary = SendSummary()
        chosen, complete = self.candidates(summary)
        if complete:
            for row in self.state.sent_pages():
                if row.notion_page_id not in chosen and row.status != "released":
                    self.state.save_sent(replace(row, status="released", last_error=None))
        if not chosen:
            self._finish(summary)
            return summary
        ctx = {"folder": None if self.filer else self.folder(), "sa": ..., "ours": None}
        work = 0
        for c in chosen.values():
            if work >= self.limit:
                break
            try:
                did = self._one(c, ctx, summary)
                work += did
            except Exception as exc:
                from inkbridge.adapters.gdrive.writer import DriveAuthError

                if isinstance(exc, DriveAuthError):
                    raise
                log.exception("sending %s failed", c.title)
                summary.errors += 1
                summary.messages.append(f"{c.title}: {exc}")
                prev = self.state.get_sent(c.page_id)
                if prev:
                    self.state.save_sent(replace(prev, last_error=str(exc)[:500]))
        self._finish(summary)
        return summary

    def _finish(self, summary: SendSummary) -> None:
        self.state.set_meta(
            send_last_at=_now(),
            send_last_errors="\n".join(summary.messages[:10]) or None,
        )

    def _folder(self, ctx) -> str:
        if ctx["folder"] is None:
            ctx["folder"] = self.folder()
        return ctx["folder"]

    def _sa(self, ctx) -> set[str] | None:
        if ctx["sa"] is ...:
            ctx["sa"] = self.sa_names(self._folder(ctx)) if self.sa_names else None
        return ctx["sa"]

    def _ours(self, ctx) -> set[str]:
        if ctx["ours"] is None:
            ctx["ours"] = self.writer.names_in(self._folder(ctx))
        return ctx["ours"]

    def _one(self, c, ctx, summary: SendSummary) -> int:
        """Handle one chosen page. Returns 1 if it cost a render, else 0."""
        row = self.state.get_sent(c.page_id)
        if row and row.status == "removed":
            summary.unchanged += 1
            return 0
        was_filed = bool(row and row.drive_file_id and row.drive_file_id.startswith("filed:"))
        on_drive = None
        if row and row.drive_file_id and not was_filed:
            on_drive = self.writer.get(row.drive_file_id)
        if row and row.status == "active" and on_drive is None and not was_filed:
            log.info("%s was deleted from Drive/tablet; not resending", row.file_name)
            self.state.save_sent(replace(row, status="removed", last_error=None))
            summary.removed += 1
            return 0
        if (
            row and (on_drive or was_filed) and row.status == "active"
            and row.notion_last_edited == c.last_edited and not row.last_error
        ):
            summary.unchanged += 1
            return 0

        doc = self.reader.fetch(c.page_id)
        notebook = None
        if self.filer is not None and c.via != "weekly":
            previous = row.target if row else None
            notebook = self.filer.choose(doc, getattr(c, "notebook", None), previous,
                                         summary.messages)
        dest = notebook["rel_path"] if notebook else ""
        # The weekly review goes out once, as a new notebook (ADR 0017).
        own = self.filer is not None and c.via == "weekly"
        notes_page = self.notes_page and not notebook and not own  # a notebook has room already
        from inkbridge.rendering.pdf import content_hash, page_html

        new_hash = content_hash(page_html(doc, notes_page)[0])
        same_place = not own and row is not None and (row.target or "") == dest and (
            was_filed if dest else on_drive is not None)
        if same_place and new_hash == row.content_hash:
            self.state.save_sent(
                replace(row, status="active", title=doc.title,
                        notion_last_edited=doc.last_edited, last_error=None)
            )
            summary.unchanged += 1
            return 0

        pdf = self._render(doc, notes_page)
        version = (row.version if row else 0) + 1
        if own:
            from inkbridge.sync.filing import FilingError

            try:
                return self._file(c, doc, None, pdf, version, summary, ctx)
            except FilingError as exc:
                summary.messages.append(f"{doc.title}: no notebook made ({exc}); sent as a PDF")
                dest = KEPT_PDF
                if on_drive:  # it's on the tablet as a PDF already
                    self.state.save_sent(replace(row, target=dest))
                    return 1
                if self.notes_page:
                    pdf = self._render(doc, True)
        if notebook:
            from inkbridge.sync.filing import FilingError, Wait

            try:
                return self._file(c, doc, notebook, pdf, version, summary, ctx)
            except Wait as exc:
                summary.waiting += 1
                summary.messages.append(f"{doc.title}: waits to go into "
                                        f"{notebook['rel_path']}: {exc}")
                self._hold(c, doc, row, dest, f"waiting: {exc}")
                return 1
            except FilingError as exc:
                summary.messages.append(f"{doc.title}: can't go into {notebook['rel_path']} "
                                        f"({exc}); sent as a PDF")
                dest = ""
                if self.notes_page:
                    pdf = self._render(doc, True)
        props = {"inkbridge_page": doc.page_id, "inkbridge_version": str(version),
                 "inkbridge_edited": doc.last_edited}
        stem = file_stem(row.file_name[:-4] if row and row.file_name and not was_filed
                         else doc.title)
        if row and on_drive:
            names = self._sa(ctx)
            if names is not None and not has_annotations(row.file_name, names):
                meta = self.writer.replace(row.drive_file_id, pdf.pdf, props)
                file_id, file_name = meta.get("id", row.drive_file_id), row.file_name
                summary.updated += 1
            else:
                base = re.sub(r" \(v\d+\)$", "", stem)
                file_name = unique_name(f"{base} (v{version})", self._ours(ctx))
                file_id = self.writer.upload(self._folder(ctx), file_name, pdf.pdf, props)["id"]
                summary.versioned += 1
        else:
            file_name = unique_name(file_stem(doc.title), self._ours(ctx))
            file_id = self.writer.upload(self._folder(ctx), file_name, pdf.pdf, props)["id"]
            summary.sent += 1
        self._ours(ctx).add(file_name)

        self.state.record_file(
            file_id, doc.page_id, file_name, version, pdf.content_hash, doc.last_edited,
            pdf.pages, pdf.page_map, pdf.snapshot,
        )
        self._done(c, doc, file_id, file_name, version, pdf.content_hash, dest)
        log.info("sent %s as %s (v%d, %d pages)", doc.title, file_name, version, pdf.pages)
        return 1

    def _file(self, c, doc, notebook: dict | None, pdf, version: int,
              summary: SendSummary, ctx=None) -> int:
        """Add the printed pages at the end of the notebook (ADR 0014), or put them in a new
        one when `notebook` is None."""
        from inkbridge.adapters.supernote.strokes import PAGE_H, PAGE_W

        images = [self._render_page(pdf.pdf, n, (PAGE_W, PAGE_H))
                  for n in range(1, pdf.pages + 1)]
        if notebook:
            filed = self.filer.file(notebook, images)
        else:
            filed = self.filer.create(file_stem(doc.title), images,
                                      {"inkbridge_page": doc.page_id,
                                       "inkbridge_version": str(version)})
        self.state.record_file(
            filed.key, doc.page_id, filed.file_name, version, pdf.content_hash,
            doc.last_edited, pdf.pages, pdf.page_map, pdf.snapshot,
        )
        self.state.record_filed(filed.key, filed.source_id, filed.file_id, filed.page_ids)
        self._done(c, doc, filed.key, filed.file_name, version, pdf.content_hash,
                   filed.rel_path)
        summary.filed += 1
        log.info("filed %s into %s (v%d, %d pages)", doc.title, filed.rel_path, version,
                 pdf.pages)
        if ctx is not None:
            self._drop_pdfs(doc, ctx, summary)
        return 1

    def _drop_pdfs(self, doc, ctx, summary: SendSummary) -> None:
        """The page is in a notebook now: move its earlier PDFs to the Drive trash, except
        any the tablet has annotations for (or when InkBridge can't tell), which stay."""
        pdfs = [f for f in self.state.sent_files()
                if f["notion_page_id"] == doc.page_id
                and not f["drive_file_id"].startswith("filed:")]
        if not pdfs or self.state.get_meta().get(FOLDER_META) is None:
            return
        names = self._sa(ctx)
        if names is None:
            return
        for f in pdfs:
            if f["file_name"] not in names or has_annotations(f["file_name"], names):
                continue  # already gone, or has your handwriting on it
            try:
                self.writer.trash(f["drive_file_id"])
            except Exception as exc:  # noqa: BLE001 - a leftover PDF costs nothing
                log.warning("couldn't trash %s: %s", f["file_name"], exc)
                continue
            self._ours(ctx).discard(f["file_name"])
            summary.trashed += 1
            log.info("trashed %s: %s is in a notebook now", f["file_name"], doc.title)

    def _hold(self, c, doc, row, dest: str, why: str) -> None:
        """Remember where the page is going while it waits, so the choice isn't made again."""
        if row:
            self.state.save_sent(replace(row, target=dest, last_error=why[:500]))
            return
        self.state.save_sent(
            SentPage(
                notion_page_id=doc.page_id, title=doc.title, via=c.via, status="waiting",
                drive_file_id=None, file_name=None, version=0, content_hash=None,
                notion_last_edited=doc.last_edited, sent_at=None, last_error=why[:500],
                target=dest,
            )
        )

    def _done(self, c, doc, file_id: str, file_name: str, version: int, chash: str,
              dest: str) -> None:
        edited = doc.last_edited
        sent_at = _now()
        if c.has_sent_prop:
            try:
                edited = self.reader.mark_sent(doc.page_id, sent_at)
            except Exception as exc:  # noqa: BLE001 - the page is out; the date is cosmetic
                log.warning("couldn't set Sent to Supernote on %s: %s", doc.title, exc)
        if self.clear_inbox and c.via == "inbox":
            try:
                if self.reader.unlink(doc.page_id):
                    log.info("took %s off the send inbox", doc.title)
            except Exception as exc:  # noqa: BLE001 - the page is out; the inbox line stays
                log.warning("couldn't take %s off the send inbox: %s", doc.title, exc)
        self.state.save_sent(
            SentPage(
                notion_page_id=doc.page_id, title=doc.title, via=c.via, status="active",
                drive_file_id=file_id, file_name=file_name, version=version,
                content_hash=chash, notion_last_edited=edited, sent_at=sent_at,
                last_error=None, target=dest,
            )
        )
