"""File Notion pages sent to the tablet into a matching notebook (ADR 0014).

With the `send_to_notebooks` option on, a page sent to the Supernote goes in as new pages at
the end of a notebook instead of a PDF in InkBridge's folder: each printed page becomes the
background (template) of a new page, so the owner writes on it like on any other page.

Which notebook:
1. the page's "Supernote notebook" choice in Notion, or a "Notebook: <name>" line near the
   top of the page ("Keep as PDF" or "PDF" keeps the PDF; a name with no such notebook
   falls through to Claude);
2. else the notebook it was filed into before;
3. else Claude's pick from the notebook names, when one clearly fits;
4. else none: the page goes out as a PDF, as before.

Safeguards, as for clean-up (ADR 0013): the notebook must have been quiet on Drive for
`quiet_seconds`, the downloaded bytes must match Drive's checksum, nothing already in the
notebook may change (checked before anything is written), Drive's copy of the notebook as it
was is pinned (kept forever) before the new version goes up, and Drive is checked once more
right before the upload. A notebook that can't take pages (not a Manta notebook) means the
page goes out as a PDF instead.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import PurePosixPath

from inkbridge.adapters.notion.reader import KEEP_PDF
from inkbridge.adapters.supernote.append import append_pages, new_notebook
from inkbridge.adapters.supernote.loading import load_notebook
from inkbridge.adapters.supernote.rewrite import RewriteError

log = logging.getLogger(__name__)


class Wait(RuntimeError):
    """Not now (the notebook is being written, or Drive access is missing); try next poll."""


class FilingError(RuntimeError):
    """This notebook can't take the page; send it as a PDF instead."""


@dataclass(frozen=True)
class Filed:
    rel_path: str
    source_id: str  # Drive file ID
    file_id: str  # the notebook's FILE_ID
    page_ids: list[str]
    revision: str  # the pinned Drive revision of the notebook as it was

    @property
    def key(self) -> str:
        return f"filed:{self.source_id}:{self.page_ids[0]}"

    @property
    def file_name(self) -> str:
        return PurePosixPath(self.rel_path).name


def notebook_name(rel_path: str) -> str:
    return PurePosixPath(rel_path).name.removesuffix(".note")


def _ts(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


def plain_text(blocks: list[dict], limit: int = 3000) -> str:
    """The page's words, for the matcher."""
    out: list[str] = []

    def walk(items):
        for b in items:
            data = b.get(b.get("type"), {})
            rich = data.get("rich_text") if isinstance(data, dict) else None
            if rich:
                out.append("".join(r.get("plain_text", "") for r in rich))
            walk(b.get("children") or [])

    walk(blocks)
    return "\n".join(out)[:limit]


PDF_WORDS = {KEEP_PDF.lower(), "pdf", "documents", "document"}
_NAMED = re.compile(r"^\s*(?:supernote\s+)?notebook\s*:\s*(.+?)\s*$", re.IGNORECASE)


def named_notebook(blocks: list[dict], look: int = 10) -> str | None:
    """A notebook the page names in a line of its own near the top: "Notebook: Work"
    (or "Supernote notebook: Work"; "Notebook: PDF" keeps it a PDF)."""
    for b in list(blocks)[:look]:
        data = b.get(b.get("type"), {})
        rich = data.get("rich_text") if isinstance(data, dict) else None
        if not rich:
            continue
        m = _NAMED.match("".join(r.get("plain_text", "") for r in rich))
        if m:
            return m.group(1).strip("*_ ") or None
    return None


class NotebookFiler:
    def __init__(
        self,
        state,
        writer_factory: Callable[[], object],
        has_full_access: Callable[[], bool],
        matcher=None,
        quiet_seconds: int = 600,
        notes_folder: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.state = state
        self.writer_factory = writer_factory
        self.has_full_access = has_full_access
        self.matcher = matcher  # ClaudeNotebookMatcher, or None to file only by choice
        self.quiet_seconds = quiet_seconds
        self.clock = clock
        self.notes_folder = notes_folder  # Drive ID of the tablet's Note folder

    # --- which notebook -------------------------------------------------------------
    def notebooks(self) -> dict[str, dict]:
        """Name -> {source_id, rel_path}. Two notebooks with one name: the first by path."""
        out: dict[str, dict] = {}
        weekly = self.state.weekly_notebooks()  # one week each: nothing else belongs in them
        for nb in self.state.notebook_files():
            if nb["source_id"] in weekly:
                continue
            out.setdefault(notebook_name(nb["rel_path"]), nb)
        return out

    def names(self) -> list[str]:
        return sorted(self.notebooks(), key=str.lower)

    def choose(self, doc, chosen: str | None, previous: str | None,
               messages: list[str] | None = None) -> dict | None:
        """The notebook to file the page into ({source_id, rel_path}), or None for a PDF."""
        books = self.notebooks()
        by_lower = {k.lower(): v for k, v in books.items()}
        chosen = chosen or named_notebook(doc.blocks)
        if chosen:
            if chosen.strip().lower() in PDF_WORDS:
                return None
            hit = by_lower.get(chosen.strip().lower())
            if hit:
                return hit
            if messages is not None:
                messages.append(f"{doc.title}: no notebook called {chosen!r}; Claude picks one")
            previous = None
        if previous == "":
            return None  # sent as a PDF before (no notebook fitted): keep it that way
        if previous:
            hit = next((b for b in books.values() if b["rel_path"] == previous), None)
            if hit:
                return hit
        if self.matcher is None:
            return None
        try:
            name = self.matcher.match(doc.title, plain_text(doc.blocks), list(books))
        except Exception as exc:  # noqa: BLE001 - a PDF still gets the page to the tablet
            log.warning("matching %s to a notebook failed: %s", doc.title, exc)
            return None
        return books.get(name) if name else None

    # --- writing ----------------------------------------------------------------------
    def create(self, title: str, images, props: dict[str, str]) -> Filed:
        """Put the pages in the Note folder as a new notebook of their own (the weekly review,
        ADR 0017). No existing file is touched, so the tablet has nothing to conflict with."""
        if not self.notes_folder:
            raise FilingError("the Note folder isn't on Google Drive")
        if not self.has_full_access():
            raise FilingError("connect Google Drive again with full access (status page, /drive)")
        try:
            data, file_id, page_ids = new_notebook(list(images))
        except RewriteError as exc:
            raise FilingError(str(exc)) from exc
        writer = self.writer_factory()
        # Two files with one name make the tablet's sync fail.
        taken, name, n = writer.names_in(self.notes_folder), f"{title}.note", 2
        while name in taken:
            name, n = f"{title} ({n}).note", n + 1
        up = writer.upload(self.notes_folder, name, data, props, "application/octet-stream")
        log.info("made notebook %s (%d page(s))", name, len(page_ids))
        return Filed(name, up["id"], file_id, page_ids, "")

    def file(self, notebook: dict, images) -> Filed:
        if not self.has_full_access():
            raise Wait("connect Google Drive again with full access (status page, /drive) to "
                       "file pages into notebooks")
        writer = self.writer_factory()
        drive_id = notebook["source_id"]
        meta = writer.file_state(drive_id)
        if meta.get("trashed"):
            raise FilingError("the notebook is no longer on Drive")
        if self.clock() - _ts(meta["modifiedTime"]) < self.quiet_seconds:
            raise Wait("the notebook changed in the last few minutes")
        data = writer.download(drive_id)
        if hashlib.md5(data).hexdigest() != meta.get("md5Checksum"):
            raise Wait("the notebook changed while it was read")
        try:
            new, page_ids = append_pages(data, list(images))
        except RewriteError as exc:
            raise FilingError(str(exc)) from exc
        file_id = load_notebook(data).metadata.header.file_id
        revision = writer.keep_revision(drive_id, meta["md5Checksum"])
        latest = writer.file_state(drive_id)
        if latest.get("md5Checksum") != meta.get("md5Checksum"):
            raise Wait("the notebook changed while the pages were added")
        writer.overwrite(drive_id, new)
        log.info("filed %d page(s) at the end of %s", len(page_ids), notebook["rel_path"])
        return Filed(notebook["rel_path"], drive_id, file_id, page_ids, revision)
