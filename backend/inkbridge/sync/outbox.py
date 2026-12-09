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


@dataclass
class SendSummary:
    sent: int = 0  # first copy on the tablet
    updated: int = 0  # PDF replaced in place
    versioned: int = 0  # new file because the old one has annotations
    unchanged: int = 0
    removed: int = 0  # deleted on the tablet; left alone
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
    ) -> None:
        """`writer` is a DriveWriter. `sa_names(folder_id)` lists the folder as the service
        account sees it (None when it can't); without it, updates always get a new file."""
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
        self._schema_done = False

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
        for ref in self.data_sources:
            try:
                if not self._schema_done:
                    added = self.reader.ensure_send_schema(ref)
                    if added:
                        log.info("added %s to %s", ", ".join(added), ref)
                for c in self.reader.ticked(ref):
                    found.setdefault(c.page_id, c)
            except Exception as exc:  # noqa: BLE001
                complete = False
                summary.errors += 1
                summary.messages.append(f"Notion database {ref}: {exc}")
        self._schema_done = complete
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
        folder = self.folder()
        ctx = {"folder": folder, "sa": ..., "ours": None}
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

    def _sa(self, ctx) -> set[str] | None:
        if ctx["sa"] is ...:
            ctx["sa"] = self.sa_names(ctx["folder"]) if self.sa_names else None
        return ctx["sa"]

    def _ours(self, ctx) -> set[str]:
        if ctx["ours"] is None:
            ctx["ours"] = self.writer.names_in(ctx["folder"])
        return ctx["ours"]

    def _one(self, c, ctx, summary: SendSummary) -> int:
        """Handle one chosen page. Returns 1 if it cost a render, else 0."""
        row = self.state.get_sent(c.page_id)
        if row and row.status == "removed":
            summary.unchanged += 1
            return 0
        on_drive = None
        if row and row.drive_file_id:
            on_drive = self.writer.get(row.drive_file_id)
        if row and row.status == "active" and on_drive is None:
            log.info("%s was deleted from Drive/tablet; not resending", row.file_name)
            self.state.save_sent(replace(row, status="removed", last_error=None))
            summary.removed += 1
            return 0
        if (
            row and on_drive and row.status == "active"
            and row.notion_last_edited == c.last_edited and not row.last_error
        ):
            summary.unchanged += 1
            return 0

        doc = self.reader.fetch(c.page_id)
        from inkbridge.rendering.pdf import content_hash, page_html

        new_hash = content_hash(page_html(doc, self.notes_page)[0])
        if row and on_drive and new_hash == row.content_hash:
            self.state.save_sent(
                replace(row, status="active", title=doc.title,
                        notion_last_edited=doc.last_edited, last_error=None)
            )
            summary.unchanged += 1
            return 0

        pdf = self._render(doc, self.notes_page)
        version = (row.version if row else 0) + 1
        props = {"inkbridge_page": doc.page_id, "inkbridge_version": str(version),
                 "inkbridge_edited": doc.last_edited}
        stem = file_stem(row.file_name[:-4] if row and row.file_name else doc.title)
        if row and on_drive:
            names = self._sa(ctx)
            if names is not None and not has_annotations(row.file_name, names):
                meta = self.writer.replace(row.drive_file_id, pdf.pdf, props)
                file_id, file_name = meta.get("id", row.drive_file_id), row.file_name
                summary.updated += 1
            else:
                base = re.sub(r" \(v\d+\)$", "", stem)
                file_name = unique_name(f"{base} (v{version})", self._ours(ctx))
                file_id = self.writer.upload(ctx["folder"], file_name, pdf.pdf, props)["id"]
                summary.versioned += 1
        else:
            file_name = unique_name(file_stem(doc.title), self._ours(ctx))
            file_id = self.writer.upload(ctx["folder"], file_name, pdf.pdf, props)["id"]
            summary.sent += 1
        self._ours(ctx).add(file_name)

        self.state.record_file(
            file_id, doc.page_id, file_name, version, pdf.content_hash, doc.last_edited,
            pdf.pages, pdf.page_map, pdf.snapshot,
        )
        edited = doc.last_edited
        sent_at = _now()
        if c.has_sent_prop:
            try:
                edited = self.reader.mark_sent(doc.page_id, sent_at)
            except Exception as exc:  # noqa: BLE001 - the PDF is out; the date is cosmetic
                log.warning("couldn't set Sent to Supernote on %s: %s", doc.title, exc)
        self.state.save_sent(
            SentPage(
                notion_page_id=doc.page_id, title=doc.title, via=c.via, status="active",
                drive_file_id=file_id, file_name=file_name, version=version,
                content_hash=pdf.content_hash, notion_last_edited=edited, sent_at=sent_at,
                last_error=None,
            )
        )
        log.info("sent %s as %s (v%d, %d pages)", doc.title, file_name, version, pdf.pages)
        return 1
