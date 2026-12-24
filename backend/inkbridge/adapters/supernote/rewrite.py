"""Replace the ink on chosen pages of a notebook, leaving everything else as it was (ADR 0013).

Used only by the clean-up pass, for pages the owner marked. With `keep_original` the marked
page stays and the new ink goes on a new page right after it (same template). The new file is
checked before it is returned: the same pages in the same order (plus any added ones), every
other page byte-for-byte the same in its strokes, layers and recognition data, and titles,
keywords and links still on the same pages. Anything else raises RewriteError and nothing is
written.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from PIL import Image
from supernote.notebook import fileformat, schema
from supernote.notebook.author import NotebookAuthor
from supernote.notebook.decoder import RattaRleDecoder

from .loading import load_notebook
from .strokes import PAGE_H, PAGE_W, SCALE, SPACE_W, Stroke, write_strokes

log = logging.getLogger(__name__)


class RewriteError(RuntimeError):
    """The page can't be rewritten safely; the notebook is left alone."""


Box = tuple[int, int, int, int]  # left, top, right, bottom


@dataclass
class PageMarks:
    """The tablet's own headings (titles, in the table of contents) and keywords for a
    rewritten page, placed on the new ink. They replace the page's old ones."""

    titles: list[tuple[Box, int]] = field(default_factory=list)  # (box, level 1-3)
    # Each title's TITLESTYLE (its look on the tablet), in step with `titles`; None or
    # missing means the usual look for its level.
    styles: list[str | None] = field(default_factory=list)
    keywords: list[tuple[str, Box | None]] = field(default_factory=list)
    # Where the page's tablet stars (FIVESTAR) now are, in page order; None leaves them be.
    stars: list[Box] | None = None


def page_marks(nb, index: int) -> PageMarks:
    """The titles and keywords the tablet holds for a page."""
    out = PageMarks()
    for t in getattr(nb, "titles", None) or []:
        if t.page_number == index:
            out.titles.append((tuple(t.rect), max(1, min(3, t.metadata.heading_level))))
            out.styles.append(t.metadata.style)
    for k in getattr(nb, "keywords", None) or []:
        if k.page_number == index and k.keyword:
            out.keywords.append((k.keyword, tuple(k.rect)))
    return out


def _to_bytes(author: NotebookAuthor) -> bytes:
    """The notebook written out. A keyword the tablet stored without its text (no
    KEYWORDSITE) loads with no content, and the library would leave it out on writing, so it
    gets empty text instead and stays on its page."""
    for k in getattr(author._notebook, "keywords", None) or []:
        if k.content is None:
            k.content = b""
    return author.to_bytes()


def check_page(nb, page_id: str) -> int:
    """Index of the page, if InkBridge can rewrite it. Raises RewriteError with the reason."""
    for i, page in enumerate(nb.pages):
        if page.page_id != page_id:
            continue
        if page.is_horizontal():
            raise RewriteError("landscape pages aren't cleaned")
        if not page.is_layer_supported():
            raise RewriteError("old page format")
        for n in (1, 2, 3):
            layer = page.layer(n)
            if layer.name is not None and layer.has_ink:
                raise RewriteError("the page has ink on extra layers")
        if page.has_textbox:
            raise RewriteError("the page has text boxes")
        return i
    raise RewriteError("page not in the notebook any more")


def replace_ink(
    data: bytes, pages: dict[str, tuple[list[Stroke], Image.Image]], keep_original: bool = False,
    marks: dict[str, PageMarks] | None = None, in_place: set[str] | frozenset = frozenset(),
) -> bytes:
    """The notebook with each listed page's ink (strokes + main layer) replaced, or with
    `keep_original` a new page holding it added right after each listed page (pages in
    `in_place`, such as an earlier clean copy, are replaced even then).
    `pages` maps PAGEID to (strokes, page image: black ink on white, 1920 x 2560). `marks`
    gives a page's new titles and keywords; without it, a page rewritten in place keeps its
    own and an added page has none."""
    nb = load_notebook(data)
    if str(nb.metadata.header.apply_equipment or "") != "N5":
        raise RewriteError("only Manta notebooks are cleaned")
    targets = {check_page(nb, pid): pid for pid in pages}
    author = NotebookAuthor.from_notebook(nb, upgrade_signature=False)
    work = author._notebook
    added: dict[int, str] = {}  # original index -> PAGEID of the page added after it
    marked: list[tuple[str, PageMarks, Image.Image]] = []
    for i in sorted(targets, reverse=True):  # back to front, so earlier indexes stay put
        strokes, image = pages[targets[i]]
        if image.size != (PAGE_W, PAGE_H):
            raise RewriteError("page image has the wrong size")
        page = work.pages[i]
        if keep_original and targets[i] not in in_place:
            page = _copy_after(author, i)
            added[i] = page.page_id
        if marks and targets[i] in marks:
            marked.append((page.page_id, marks[targets[i]], image))
        page.layer(0).content = author._rle_encoder.encode(
            image.convert("L"), white_is_transparent=True
        )
        page.totalpath = write_strokes(strokes)
        # The tablet's own recognized text described the old ink.
        page.recogn_text = None
        page.recogn_file = None
        page.metadata.recogn_status = 0
    for pid, m, image in marked:
        _set_marks(author, next(n for n, p in enumerate(work.pages) if p.page_id == pid), m,
                   image)
    out = _to_bytes(author)
    _verify(nb, load_notebook(out), {i for i in targets if i not in added}, added)
    return out


def _move_stars(page, boxes: list[Box]) -> None:
    """The page's tablet stars moved and scaled onto `boxes` (pixels), in order; stars with
    no box are dropped. A star can't be made from nothing (the flag's meaning is unknown), so
    only as many as the page had are kept. FIVESTAR is "a1,b1,...,a5,b5,flag" in the tablet's
    pen space, like TOTALPATH: a = y * SCALE, b = SPACE_W - x * SCALE."""
    out = []
    for entry, (x0, y0, x1, y1) in zip(list(page.metadata.five_star or []), boxes, strict=False):
        parts = str(entry).split(",")
        try:
            nums = [float(v) for v in parts[:10]]
        except ValueError:
            continue
        if len(nums) != 10:
            continue
        xs = [(SPACE_W - b) / SCALE for b in nums[1::2]]
        ys = [a / SCALE for a in nums[0::2]]
        w, h = max(1.0, max(xs) - min(xs)), max(1.0, max(ys) - min(ys))
        pts = []
        for x, y in zip(xs, ys, strict=True):
            px = x0 + (x - min(xs)) / w * (x1 - x0)
            py = y0 + (y - min(ys)) / h * (y1 - y0)
            pts += [round(py * SCALE), round(SPACE_W - px * SCALE)]
        out.append(",".join([*map(str, pts), *parts[10:]]))
    page.metadata.five_star = out


# TITLESTYLE is how the tablet stores a heading's level (and its look); the library always
# writes level 1's.
_TITLE_STYLES = {1: "1000254", 2: "1157254", 3: "1201000"}
# The tablet also paints a title's highlight into the page's main layer: the box filled with
# one shade and the writing in another. TITLESTYLE "1FFFTTT" names them as grey levels
# (0 black, 157 dark grey, 201 grey, 254 white); these are their RLE codes on an X2.
_SHADE_CODES = {0: 0x61, 157: 0x9D, 201: 0xC9, 254: 0x65, 255: 0x65}


def _shades(style: str | None) -> tuple[int, int] | None:
    """(fill code, writing code) for a TITLESTYLE, or None if it isn't one we know."""
    if not style or len(style) != 7 or not style.isdigit():
        return None
    fill, ink = _SHADE_CODES.get(int(style[1:4])), _SHADE_CODES.get(int(style[4:7]))
    if fill is None or ink is None or fill == ink:
        return None
    return fill, ink


def _highlight(author: NotebookAuthor, page, image: Image.Image, boxes) -> None:
    """The page's main layer redrawn from `image` with each (rect, style) title box
    highlighted the way the tablet does it."""
    enc = author._rle_encoder
    codes = enc._image_to_codes(image.convert("L"), white_is_transparent=True)
    codes = codes.reshape(image.height, image.width).copy()
    blank = RattaRleDecoder.COLORCODE_BACKGROUND
    for (left, top, width, height), style in boxes:
        shades = _shades(style)
        if shades is None:
            continue
        box = codes[max(0, top):top + height, max(0, left):left + width]
        written = box != blank
        box[written] = shades[1]
        box[~written] = shades[0]
    page.layer(0).content = enc._encode_codes(codes.ravel())


def _set_marks(author: NotebookAuthor, index: int, marks: PageMarks, image: Image.Image) -> None:
    """The page's titles and keywords become `marks`; a title's bitmap is cut from `image`."""
    work = author._notebook
    if marks.stars is not None:
        _move_stars(work.pages[index], marks.stars)
    work.titles[:] = [t for t in work.titles if t.page_number != index]
    work.keywords[:] = [k for k in work.keywords if k.page_number != index]
    ink = image.convert("L")
    lit = []
    for n, ((x0, y0, x1, y1), level) in enumerate(marks.titles):
        style = marks.styles[n] if n < len(marks.styles) and marks.styles[n] else None
        title = author.add_title(index, rect=(int(x0), int(y0), int(x1 - x0), int(y1 - y0)),
                                 level=level)
        # The tablet keeps a title's picture at the size of its box (the library writes a
        # whole page, which the tablet shows as an empty title).
        r = title.metadata.rect
        crop = ink.crop((r.left, r.top, r.left + r.width, r.top + r.height)).convert("RGBA")
        title.content = author._rle_encoder.encode(crop, white_is_transparent=True)
        title.metadata.style = style or _TITLE_STYLES.get(level, _TITLE_STYLES[1])
        lit.append(((r.left, r.top, r.width, r.height), title.metadata.style))
    if lit:
        _highlight(author, work.pages[index], image, lit)
    for word, box in marks.keywords:
        word = " ".join(word.replace("<", "").replace(">", "").split())[:40]
        if not word:
            continue
        rect = (88, 88, 240, 48) if box is None else (
            int(box[0]), int(box[1]), int(box[2] - box[0]), int(box[3] - box[1]))
        author.add_keyword(index, word, rect=rect)
    work.titles.sort(key=lambda t: (t.page_number, t.rect[1]))
    work.keywords.sort(key=lambda k: (k.page_number, k.rect[1]))


def _copy_after(author: NotebookAuthor, index: int):
    """A copy of page `index` (template, layers, ink) under a new PAGEID, inserted after it.
    Titles, keywords and links on later pages move down one page with their pages."""
    work = author._notebook
    original = work.pages[index]
    params = original.metadata.to_params()
    params["PAGEID"] = author._next_page_id()
    params[schema.KEY_LAYERS] = [layer.to_wire_dict() for layer in original.metadata.layers]
    page = fileformat.Page(params, page_number=index + 1, notebook=work)
    for n, layer in enumerate(original.layers):
        page.layer(n).content = layer.content
    page.totalpath = original.totalpath
    for attr in ("titles", "keywords", "links"):
        for item in getattr(work, attr, None) or []:
            if item.page_number > index:
                item.page_number += 1
    work.pages.insert(index + 1, page)
    work.metadata.pages.insert(index + 1, page.metadata)
    for n, p in enumerate(work.pages):
        p._page_index = n
    work.metadata.header.final_operation_page = index + 2
    return page


def _wire(metadata) -> dict:
    try:
        return {k: v for k, v in metadata.to_params().items() if k not in ("KEYWORD",)}
    except Exception as exc:  # noqa: BLE001 - only for the failure log
        return {"error": str(exc)}


def _page_id(nb, item) -> str:
    """The PAGEID an item sits on, or "?" for one on no page (a keyword whose page the file
    lost: the library reads page 0 as -1, which would otherwise mean the last page)."""
    n = item.page_number
    return nb.pages[n].page_id if 0 <= n < len(nb.pages) else "?"


def _label(item) -> str:
    text = getattr(item, "keyword", None)
    return repr(text) if text is not None else "?"


def _difference(before, old: list, new: list) -> str:
    """Which items went missing or appeared, by page number in the original notebook, for
    the failure message (e.g. "p30 'Abacus' missing")."""
    pos = {p.page_id: i + 1 for i, p in enumerate(before.pages)}
    gone, extra = list(old), []
    for item in new:
        if item in gone:
            gone.remove(item)
        else:
            extra.append(item)
    parts = [f"p{pos.get(pid, '+')} {label} missing" for pid, label in gone]
    parts += [f"p{pos.get(pid, '+')} {label} new" for pid, label in extra]
    return ", ".join(parts[:6]) or "moved"


def _verify(before, after, changed: set[int], added: dict[int, str] | None = None) -> None:
    added = added or {}
    # Where each original page sits in the new file.
    where, expected = {}, []
    for i, page in enumerate(before.pages):
        where[i] = len(expected)
        expected.append(page.page_id)
        if i in added:
            expected.append(added[i])
    if [p.page_id for p in after.pages] != expected:
        raise RewriteError("pages changed order")
    if before.metadata.header.file_id != after.metadata.header.file_id:
        raise RewriteError("notebook ID changed")
    # titles and keywords may change only on rewritten and added pages; links never
    free = {before.pages[i].page_id for i in changed} | set(added.values())
    for attr in ("titles", "keywords", "links"):
        old = [(_page_id(before, x), _label(x)) for x in getattr(before, attr, None) or []]
        new = [(_page_id(after, x), _label(x)) for x in getattr(after, attr, None) or []]
        if attr != "links":
            old = [p for p in old if p[0] not in free]
            new = [p for p in new if p[0] not in free]
        if sorted(p for p, _ in old) != sorted(p for p, _ in new):
            for name, n in (("before", before), ("after", after)):
                for x in getattr(n, attr, None) or []:
                    log.warning("%s %s: page %d of %d %s content=%s", attr, name,
                                x.page_number + 1, len(n.pages), _wire(x.metadata),
                                None if getattr(x, "content", None) is None else len(x.content))
            raise RewriteError(f"{attr} changed: " + _difference(before, old, new))
    for i, a in enumerate(before.pages):
        b = after.pages[where[i]]
        if a.style != b.style:
            raise RewriteError(f"page {i + 1} template changed")
        if i in added:
            new_page = after.pages[where[i] + 1]
            if new_page.style != a.style:
                raise RewriteError(f"page {i + 1}: the clean copy has another template")
        elif i in changed:
            continue
        same = (
            a.totalpath == b.totalpath
            and a.recogn_text == b.recogn_text
            and a.recogn_file == b.recogn_file
            and all(x.content == y.content for x, y in zip(a.layers, b.layers, strict=True))
        )
        if not same:
            raise RewriteError(f"page {i + 1} would change")


# --- undo (ADR 0013) -------------------------------------------------------------------
def remove_page(data: bytes, page_id: str) -> bytes:
    """The notebook without the page (a clean page InkBridge added). Titles, keywords and
    links on that page go with it; those on later pages move up one page with their pages.
    Every other page is checked to be byte-for-byte the same."""
    nb = load_notebook(data)
    index = next((i for i, p in enumerate(nb.pages) if p.page_id == page_id), None)
    if index is None:
        raise RewriteError("page not in the notebook any more")
    if len(nb.pages) < 2:
        raise RewriteError("it is the notebook's only page")
    author = NotebookAuthor.from_notebook(nb, upgrade_signature=False)
    work = author._notebook
    for attr in ("titles", "keywords", "links"):
        items = getattr(work, attr, None)
        if items is None:
            continue
        items[:] = [x for x in items if x.page_number != index]
        for item in items:
            if item.page_number > index:
                item.page_number -= 1
    del work.pages[index]
    del work.metadata.pages[index]
    for n, p in enumerate(work.pages):
        p._page_index = n
    work.metadata.header.final_operation_page = max(1, index)
    out = _to_bytes(author)
    after = load_notebook(out)
    kept = [p for p in nb.pages if p.page_id != page_id]
    if [p.page_id for p in after.pages] != [p.page_id for p in kept]:
        raise RewriteError("pages changed order")
    if nb.metadata.header.file_id != after.metadata.header.file_id:
        raise RewriteError("notebook ID changed")
    for a, b in zip(kept, after.pages, strict=True):
        if not _same(a, b):
            raise RewriteError(f"page {after.pages.index(b) + 1} would change")
    for attr in ("titles", "keywords", "links"):
        old = sorted(nb.pages[x.page_number].page_id for x in getattr(nb, attr, None) or []
                     if x.page_number != index)
        new = sorted(after.pages[x.page_number].page_id for x in getattr(after, attr, None) or [])
        if old != new:
            raise RewriteError(f"{attr} changed")
    return out


def only_page(data: bytes, page_id: str) -> bytes:
    """A copy of the notebook holding just this page, with its own titles and keywords (links
    are left out). It is what the clean-up archives: enough for undo, and small enough for
    Notion's upload limit (5 MiB on the free plan) however big the notebook grows."""
    nb = load_notebook(data)
    index = next((i for i, p in enumerate(nb.pages) if p.page_id == page_id), None)
    if index is None:
        raise RewriteError("page not in the notebook any more")
    author = NotebookAuthor.from_notebook(nb, upgrade_signature=False)
    work = author._notebook
    for attr in ("titles", "keywords", "links"):
        items = getattr(work, attr, None)
        if items is None:
            continue
        items[:] = [x for x in items if x.page_number == index and attr != "links"]
        for item in items:
            item.page_number = 0
    work.pages[:] = [work.pages[index]]
    work.metadata.pages[:] = [work.metadata.pages[index]]
    work.pages[0]._page_index = 0
    work.metadata.header.final_operation_page = 1
    out = _to_bytes(author)
    after = load_notebook(out)
    if [p.page_id for p in after.pages] != [page_id]:
        raise RewriteError("the archive copy lost the page")
    if nb.metadata.header.file_id != after.metadata.header.file_id:
        raise RewriteError("notebook ID changed")
    if not _same(nb.pages[index], after.pages[0]):
        raise RewriteError("the archive copy of the page isn't the same")
    return out


def restore_page(data: bytes, page_id: str, original: bytes) -> bytes:
    """The notebook with one page's ink (strokes, layers, recognition) put back as it is in
    `original` (the archived notebook from before clean-up). Every other page is checked to
    be byte-for-byte the same."""
    nb = load_notebook(data)
    old = load_notebook(original)
    index = next((i for i, p in enumerate(nb.pages) if p.page_id == page_id), None)
    src = next((p for p in old.pages if p.page_id == page_id), None)
    if index is None:
        raise RewriteError("page not in the notebook any more")
    if src is None:
        raise RewriteError("the archived notebook doesn't have this page")
    if src.style != nb.pages[index].style:
        raise RewriteError("the page's template changed since it was cleaned")
    author = NotebookAuthor.from_notebook(nb, upgrade_signature=False)
    page = author._notebook.pages[index]
    if len(page.layers) != len(src.layers):
        raise RewriteError("the page's layers changed since it was cleaned")
    for mine, theirs in zip(page.layers, src.layers, strict=True):
        mine.content = theirs.content
    page.totalpath = src.totalpath
    page.recogn_text = src.recogn_text
    page.recogn_file = src.recogn_file
    page.metadata.recogn_status = src.metadata.recogn_status
    page.metadata.five_star = src.metadata.five_star  # a restructure moves the stars
    work = author._notebook
    src_index = old.pages.index(src)
    for attr in ("titles", "keywords"):  # the page's own headings and keywords come back too
        items = getattr(work, attr)
        items[:] = [x for x in items if x.page_number != index]
        for x in getattr(old, attr, None) or []:
            if x.page_number == src_index:
                x.page_number = index
                items.append(x)
        items.sort(key=lambda x: (x.page_number, x.rect[1]))
    out = _to_bytes(author)
    after = load_notebook(out)
    _verify(nb, after, {index})
    if not _same(src, after.pages[index]):
        raise RewriteError("the page didn't come back as it was")
    return out


def _same(a, b) -> bool:
    return (
        a.totalpath == b.totalpath
        and a.recogn_text == b.recogn_text
        and a.recogn_file == b.recogn_file
        and len(a.layers) == len(b.layers)
        and all(x.content == y.content for x, y in zip(a.layers, b.layers, strict=True))
    )
