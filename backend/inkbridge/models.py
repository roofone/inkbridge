"""Plain data types shared across adapters. No I/O here."""

from __future__ import annotations

import difflib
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


_CROSSED = re.compile(r"~~(.+?)~~")


def drop_crossed(markdown: str) -> str:
    """The text without what the writer crossed out (~~text~~), and without the lines that
    leaves with no words."""
    out = []
    for line in markdown.splitlines():
        kept = _CROSSED.sub("", line)
        if kept != line:
            if not re.search(r"\w", re.sub(r"\[[ xX]\]|^\s*\d+[.)]", "", kept)):
                continue
            kept = re.sub(r"(?<=\S)[ \t]{2,}", " ", kept).rstrip()
        out.append(kept)
    return "\n".join(out)


# --- unsure words ------------------------------------------------------------------------
# The transcriber writes " [?]" after a word it may have misread (older pages: " (?)").
_UNSURE_MARK = re.compile(r"[ \t]*(?:\[\?\]|\(\?\))")
_UNSURE_WORD = re.compile(r"([\w'’-]+)([^\w\s\[]*(?:</u>)?[^\w\s\[]*)[ \t]*\[\?\]")


def drop_unsure(text: str) -> str:
    """The text without its " [?]" marks."""
    return _UNSURE_MARK.sub("", text)


def words_with_marks(text: str) -> list[str]:
    """The text's words, each " [?]" kept with the word it is about (it never starts a line)."""
    return re.findall(r"\S+(?:\s+\[\?\])*", text)


def keep_unsure(source: str, text: str) -> str:
    """`text` (`source` rewritten by Claude) with " [?]" after the words `source` marks and
    nowhere else: a mark on another word is dropped, a lost one is put back where its word
    still stands. A word that was corrected loses its mark unless the rewrite kept it."""
    def norm(s: str) -> str:
        return _UNSURE_MARK.sub(" [?]", s)

    unsure = list(dict.fromkeys(m.group(1).lower() for m in _UNSURE_WORD.finditer(norm(source))))
    seen: set[str] = set()

    def check(m: re.Match) -> str:
        word = m.group(1).lower()
        near = max(unsure, default="",
                   key=lambda u: difflib.SequenceMatcher(None, u, word).ratio())
        if near and difflib.SequenceMatcher(None, near, word).ratio() >= 0.6:
            seen.add(near)
            return f"{m.group(1)}{m.group(2)}\0"
        return m.group(1) + m.group(2)

    out = _UNSURE_MARK.sub("", _UNSURE_WORD.sub(check, norm(text)))
    for word in unsure:
        if word in seen:
            continue
        at = list(re.finditer(rf"(?<![\w'’-]){re.escape(word)}(?![\w'’-])", out, re.IGNORECASE))
        if at and (len(at) == 1 or len(word) >= 4):  # a short common word: which one?
            out = out[:at[0].end()] + "\0" + out[at[0].end():]
    return out.replace("\0", " [?]")


_NOT_TEXT = re.compile(  # the transcriber's own remarks: blank pages, margin notes, rules
    r"<!--.*?-->|^\[\s*(?:this\s+)?(?:blank|empty)\b[^\]]*\]|^>.*|^\|.*|^[-*_\s]+$",
    re.IGNORECASE)
_LINE_START = re.compile(  # list marker, checkbox, margin symbol, arrow
    r"^(?:\s|[-*•◆→↳☐☑]\s*(?=\s|$|[→↳])|[-*•]\s+|\[[ xX]\]|[?]\s|\d+[.)]\s|#+\s*|[◆→↳])+")
_DATE_ONLY = re.compile(r"^\d{1,4}[/.-]\d{1,2}(?:[/.-]\d{1,4})?$")
TITLE_LENGTH = 60


def first_line_title(lines) -> str | None:
    """A name for a page with no heading, from its first written line: markers dropped, cut at
    a sentence or word end. A line that is only a date takes the next line with it. None when
    the page is blank."""
    date = ""
    for line in drop_crossed("\n".join(lines)).splitlines():
        s = _plain(_LINE_START.sub("", _NOT_TEXT.sub("", line.strip())))
        s = re.sub(r"\s*\[\?\]", "", s)
        if not re.search(r"\w", s.replace("[illegible]", "")):
            continue
        if not date and _DATE_ONLY.match(s):
            date = s
            continue
        return _shorten(f"{date} {s}".strip())
    return date or None


def _shorten(text: str) -> str:
    text = " ".join(text.split())
    # Whole sentences when enough of the line is left to tell pages apart.
    ends = [m.end() for m in re.finditer(r"[.?!](?=\s|$)", text[: TITLE_LENGTH + 1])]
    if ends and ends[-1] >= 20:
        text = text[: ends[-1]]
    elif len(text) > TITLE_LENGTH:
        text = text[:TITLE_LENGTH].rsplit(" ", 1)[0].rstrip(" ,;:.-–—(") + "…"
    return text if text.endswith("...") else text.rstrip(" ,;:.")


# The transcriber ends its answer with this line when the page carries a circled "c" in its
# bottom-right corner: the owner asking for the page to be rewritten in their font (ADR 0013).
CLEAN_MARK = "[clean up]"
# ... and with this line when it carries a circled "u" there: undo the page's clean-up.
UNDO_MARK = "[undo clean up]"
# ... and with this line for a circled "r": clean up, reorganised as a note-taker would.
RESTRUCTURE_MARK = "[restructure]"
# ... and with this line for a circled "?": add Claude's notes to the page (ADR 0018).
NOTES_MARK = "[claude notes]"
_MARKS = (CLEAN_MARK, UNDO_MARK, RESTRUCTURE_MARK, NOTES_MARK)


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
    ask_notes: bool = False  # the page carries the circled-? mark: Claude's notes wanted

    @property
    def _kept(self) -> str:
        return drop_crossed(self.markdown)

    @property
    def highlights(self) -> list[str]:
        """Passages the writer starred (the transcriber starts them with ⭐)."""
        out = []
        for line in self._kept.splitlines():
            s = re.sub(r"^\s*(?:[-*•]\s+(?:\[[ xX]\]\s+)?|\d+[.)]\s+|#+\s+)?", "", line)
            if s.startswith("⭐"):
                out.append(_plain(s.lstrip("⭐").strip()))
        return [h for h in out if h]

    @property
    def tasks(self) -> list[tuple[str, bool]]:
        """Checkboxes as (text, done), in page order."""
        out = []
        for line in self._kept.splitlines():
            if m := _TASK.match(line.strip()):
                text = _plain(m.group(2).strip())
                if text:
                    out.append((text, m.group(1).lower() == "x"))
        return out

    @property
    def crossed_tasks(self) -> list[str]:
        """Checkbox lines the writer crossed out, in page order: dropped, so no longer open."""
        out = []
        for line in self.markdown.splitlines():
            m = _TASK.match(line.strip())
            if m and "~~" in line and not drop_crossed(line):
                out.append(_plain(m.group(2)))
        return out

    @property
    def margin_items(self) -> dict[str, list[str]]:
        """Lines marked in the margin, sorted by kind (decisions, questions, follow_ups), each
        in page order. Actions are checkboxes and live in `tasks`."""
        out: dict[str, list[str]] = {kind: [] for kind in MARGIN_KINDS.values()}
        for line in self._kept.splitlines():
            if m := _MARGIN.match(line.strip()):
                text = _plain(m.group(2))
                if text:
                    out[MARGIN_KINDS[m.group(1)]].append(text)
        return out

    @property
    def title(self) -> str | None:
        for line in self._kept.splitlines():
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
