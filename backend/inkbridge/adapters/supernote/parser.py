"""Parse .note files with the maintained `supernote` library (see ADR 0002)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import PurePosixPath

from supernote.notebook import Notebook, TextConverter

from inkbridge.adapters.supernote.loading import load_notebook
from inkbridge.models import Heading, PageRecord


@dataclass
class ParsedNotebook:
    notebook: Notebook
    file_id: str
    name: str
    rel_path: str
    pages: list[PageRecord]


def _page_hash(page, recognized: str | None) -> str:
    """Hash of everything that changes when the user edits the page."""
    h = hashlib.sha256()
    for layer in page.layers:
        content = getattr(layer, "content", None)
        h.update(content or b"")
        h.update(b"\x00")
    h.update((page.style or "").encode())
    h.update((recognized or "").encode())
    return h.hexdigest()


def page_hash(nb: Notebook, index: int) -> str:
    """The content hash of one page, as `parse_notebook` gives it."""
    return _page_hash(nb.page(index), _recognized_text(TextConverter(nb), index))


def _has_star(page) -> bool:
    """Supernote records a hand-drawn five-pointed star as FIVESTAR page metadata."""
    try:
        return bool(page.metadata.five_star)
    except Exception:  # noqa: BLE001 - older firmware without the field
        return False


def _star_boxes(page) -> tuple[tuple[int, int, int, int], ...]:
    """Bounding boxes of the stars. Each FIVESTAR entry is "x1,y1,...,x5,y5,flag"."""
    boxes = []
    try:
        entries = list(page.metadata.five_star)
    except Exception:  # noqa: BLE001
        return ()
    for entry in entries:
        try:
            nums = [int(float(v)) for v in str(entry).split(",")[:10]]
        except ValueError:
            continue
        if len(nums) == 10:
            xs, ys = nums[0::2], nums[1::2]
            boxes.append((min(xs), min(ys), max(xs), max(ys)))
    return tuple(boxes)


def _recognized_text(conv: TextConverter, index: int) -> str | None:
    try:
        text = conv.convert(index)
    except Exception:  # noqa: BLE001 - firmware-specific recognition formats; fall back to vision
        return None
    return (text or "").strip() or None


def parse_notebook(data: bytes, rel_path: str) -> ParsedNotebook:
    nb = load_notebook(data)
    # FILE_ID survives renames and moves. Very old firmware lacks it: fall back to content.
    file_id = nb.file_id or "sha256-" + hashlib.sha256(data).hexdigest()[:24]
    name = PurePosixPath(rel_path).stem
    conv = TextConverter(nb)
    pages: list[PageRecord] = []
    for i in range(nb.total_pages):
        page = nb.page(i)
        recognized = _recognized_text(conv, i)
        pages.append(
            PageRecord(
                notebook_file_id=file_id,
                notebook_name=name,
                notebook_rel_path=rel_path,
                page_id=page.page_id or f"index-{i}",
                page_index=i,
                headings=tuple(
                    Heading(level=t.heading_level, rect=tuple(t.rect)) for t in page.titles
                ),
                keywords=tuple(dict.fromkeys(k.keyword.strip() for k in page.keywords if k.keyword and k.keyword.strip())),
                recognized_text=recognized,
                content_hash=_page_hash(page, recognized),
                starred=_has_star(page),
                stars=_star_boxes(page),
            )
        )
    return ParsedNotebook(notebook=nb, file_id=file_id, name=name, rel_path=rel_path, pages=pages)
