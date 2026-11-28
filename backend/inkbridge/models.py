"""Plain data types shared across adapters. No I/O here."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath


@dataclass(frozen=True)
class NotebookFile:
    """A .note file discovered by a source adapter.

    `source_id` is stable for the file within its source (a Drive file ID, or the relative path
    for a local folder). `fingerprint` changes whenever the file's bytes change (Drive md5, or
    size+mtime locally); the engine skips files whose fingerprint it has already synced.
    """

    path: Path | None
    rel_path: str
    size: int
    mtime: float
    source_id: str = ""
    fingerprint: str = ""

    @property
    def key(self) -> str:
        return self.source_id or self.rel_path


@dataclass(frozen=True)
class Heading:
    """A heading the user marked on the device. Text needs transcription; only geometry is stored."""

    level: int
    rect: tuple[int, int, int, int]


@dataclass(frozen=True)
class PageRecord:
    """One notebook page, as InkBridge sees it."""

    notebook_file_id: str
    notebook_name: str
    notebook_rel_path: str
    page_id: str
    page_index: int
    headings: tuple[Heading, ...]
    keywords: tuple[str, ...]
    recognized_text: str | None
    content_hash: str
    starred: bool = False  # the writer drew a five-pointed star on the page

    @property
    def folder(self) -> str:
        """Folder the notebook sits in on the tablet ("" at the top level), e.g. "Work/Clients"."""
        parent = PurePosixPath(self.notebook_rel_path).parent.as_posix()
        return "" if parent == "." else parent

    @property
    def meta_hash(self) -> str:
        """Hash of the tags InkBridge copies to Notion columns. These can change on the tablet
        (a keyword added, a notebook moved) without the ink changing, so they are tracked apart
        from `content_hash` and updated without re-transcribing."""
        h = hashlib.sha256()
        for part in (self.notebook_name, self.folder, str(self.starred), *sorted(self.keywords)):
            h.update(part.encode())
            h.update(b"\x00")
        return h.hexdigest()

    @property
    def sync_key(self) -> str:
        """Stable identity across renames and page reordering: notebook FILE_ID + PAGEID."""
        return f"{self.notebook_file_id}:{self.page_id}"


@dataclass(frozen=True)
class Transcript:
    markdown: str
    source: str  # "native" | "claude" | "none"
    model: str | None = None

    @property
    def title(self) -> str | None:
        for line in self.markdown.splitlines():
            s = line.strip()
            if s.startswith("#"):
                return s.lstrip("#").strip() or None
        return None


@dataclass
class RunSummary:
    created: int = 0
    updated: int = 0
    retagged: int = 0  # only Notion columns changed (keywords, folder, star); no re-transcription
    skipped: int = 0
    conflicts: int = 0
    errors: int = 0
    files_skipped: int = 0
    details: list[str] = field(default_factory=list)
