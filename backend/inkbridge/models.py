"""Plain data types shared across adapters. No I/O here."""

from __future__ import annotations

import hashlib
import re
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
    stars: tuple[tuple[int, int, int, int], ...] = ()  # each star's box, in page pixels
    split: bool = False  # notebook is published as one record per marked heading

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


_TASK = re.compile(r"^[-*]\s+\[( |x|X)\]\s*(.*)$")
# Meeting-note margin symbols other than the action square (which is a checkbox, see `tasks`).
# The transcriber starts the line with the symbol; an optional list marker may come first.
MARGIN_KINDS = {"◆": "decisions", "?": "questions", "→": "follow_ups"}
_MARGIN = re.compile(r"^(?:[-*•]\s+|\d+[.)]\s+)?([◆?→])\s+(.+)$")


def _plain(text: str) -> str:
    """Drop inline Markdown markers (bold, italics, underline, strike, star) for plain fields."""
    return re.sub(r"\*\*|~~|</?u>|\*|⭐", "", text).strip()


# The transcriber ends its answer with this line when the page carries a circled "c" in its
# bottom-right corner: the owner asking for the page to be rewritten in their font (ADR 0013).
CLEAN_MARK = "[clean up]"
# ... and with this line when it carries a circled "u" there: undo the page's clean-up.
UNDO_MARK = "[undo clean up]"
# ... and with this line for a circled "r": clean up, reorganised as a note-taker would.
RESTRUCTURE_MARK = "[restructure]"
_MARKS = (CLEAN_MARK, UNDO_MARK, RESTRUCTURE_MARK)


def split_marks(markdown: str) -> tuple[str, set[str]]:
    """(markdown without the mark lines at its end, the marks found)."""
    lines = markdown.rstrip().splitlines()
    found: set[str] = set()
    while lines and (tail := lines[-1].strip().lower().strip("`")) in _MARKS:
        lines.pop()
        found.add(tail)
    return ("\n".join(lines).rstrip() if found else markdown), found


def split_clean_mark(markdown: str) -> tuple[str, bool]:
    """(markdown without the clean-up line, whether it was there)."""
    text, found = split_marks(markdown)
    return text, CLEAN_MARK in found


@dataclass(frozen=True)
class Transcript:
    markdown: str
    source: str  # "native" | "claude" | "none"
    model: str | None = None
    clean_up: bool = False  # the page carries the circled-c clean-up mark
    undo_clean: bool = False  # the page carries the circled-u undo mark
    restructure: bool = False  # the page carries the circled-r restructure mark

    @property
    def highlights(self) -> list[str]:
        """Passages the writer starred (the transcriber starts them with ⭐)."""
        out = []
        for line in self.markdown.splitlines():
            s = re.sub(r"^\s*(?:[-*•]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+|#+\s+)?", "", line)
            if s.startswith("⭐"):
                out.append(_plain(s.lstrip("⭐").strip()))
        return [h for h in out if h]

    @property
    def tasks(self) -> list[tuple[str, bool]]:
        """Checkboxes as (text, done), in page order."""
        out = []
        for line in self.markdown.splitlines():
            if m := _TASK.match(line.strip()):
                text = _plain(m.group(2).strip())
                if text:
                    out.append((text, m.group(1).lower() == "x"))
        return out

    @property
    def margin_items(self) -> dict[str, list[str]]:
        """Lines marked in the margin, sorted by kind (decisions, questions, follow_ups), each
        in page order. Actions are checkboxes and live in `tasks`."""
        out: dict[str, list[str]] = {kind: [] for kind in MARGIN_KINDS.values()}
        for line in self.markdown.splitlines():
            if m := _MARGIN.match(line.strip()):
                text = _plain(m.group(2))
                if text:
                    out[MARGIN_KINDS[m.group(1)]].append(text)
        return out

    @property
    def title(self) -> str | None:
        for line in self.markdown.splitlines():
            s = line.strip()
            if s.startswith("#"):
                return _plain(s.lstrip("#")) or None
        return None


@dataclass
class RunSummary:
    created: int = 0
    updated: int = 0
    retagged: int = 0  # only Notion columns changed (keywords, folder, star); no re-transcription
    skipped: int = 0
    conflicts: int = 0
    tasks: int = 0  # new rows in the Tasks database
    moved: int = 0  # records handed to the notebook a page was moved to on the tablet
    removed: int = 0  # records trashed because the page is gone from the tablet
    errors: int = 0
    files_skipped: int = 0
    details: list[str] = field(default_factory=list)
