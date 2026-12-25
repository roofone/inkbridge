"""Taking the clean-up mark (circled c or r) off a page that an undo put back (ADR 0013).

The mark was carried out and then undone. Left on the page it would hide the next one: the
tablet plugin draws its mark exactly on the old one, so the page's picture doesn't change.
"""

from __future__ import annotations

import math

import numpy as np
from supernote.notebook.author import NotebookAuthor

from .loading import load_notebook
from .notes_ink import _BLANK, _encode, _mask, ink_codes
from .rewrite import RewriteError, _label, _page_id, _to_bytes, _verify, check_page
from .strokes import PAGE_H, PAGE_W, Stroke, StrokeFormatError, read_strokes, write_strokes

# Where the plugin draws its c and r (CENTRES and RADIUS in tablet-plugin/src/marks.js).
_BUTTONS = ((1780, 2430), (1630, 2430))
_BUTTON_SIZE = 2 * 56
_SHAPE = b"GEO_"  # the tablet names inserted shapes, unlike pen strokes


def _inside(s: Stroke, ring: Stroke) -> bool:
    a, b = s.bbox, ring.bbox
    return a[0] >= b[0] and a[1] >= b[1] and a[2] <= b[2] and a[3] <= b[3]


def _button_ring(s: Stroke) -> bool:
    x0, y0, x1, y1 = s.bbox
    return _SHAPE in s.raw and all(abs(d - _BUTTON_SIZE) < 16 for d in (x1 - x0, y1 - y0)) and any(
        abs((x0 + x1) / 2 - x) < 12 and abs((y0 + y1) / 2 - y) < 12 for x, y in _BUTTONS)


def _drawn_ring(s: Stroke) -> bool:
    """A circle drawn by hand in the bottom-right corner: closed, and round, not a box."""
    x0, y0, x1, y1 = s.bbox
    w, h = x1 - x0, y1 - y0
    if x0 <= PAGE_W * 0.6 or y0 <= PAGE_H * 0.75 or not (50 <= w <= 320 and 50 <= h <= 320) \
            or not 0.6 <= w / h <= 1.67:
        return False
    pts = s.points
    if math.dist(pts[0], pts[-1]) > 0.35 * max(w, h):
        return False
    area = abs(sum(a[0] * b[1] - b[0] * a[1]
                   for a, b in zip(pts, pts[1:] + pts[:1], strict=True))) / 2
    return 0.65 <= area / (w * h) <= 0.88


def find_mark(strokes: list[Stroke], by_hand: bool) -> list[Stroke]:
    """The strokes of the circled c or r: the plugin's, else with `by_hand` a hand-drawn one
    when it is the corner's only circle with something in it. Empty when that isn't clear."""
    ink = [s for s in strokes if s.drawn]
    rings = [s for s in ink if _button_ring(s)]
    if rings:
        return [s for s in ink if _SHAPE in s.raw and any(_inside(s, r) for r in rings)]
    if not by_hand:
        return []
    found = [[s, *held] for s in ink if _drawn_ring(s)
             and (held := [o for o in ink if o is not s and _inside(o, s)])]
    return found[0] if len(found) == 1 and len(found[0]) <= 5 else []


def take_off_mark(data: bytes, page_id: str, by_hand: bool) -> bytes | None:
    """The notebook without the page's circled c or r, or None when none is found for sure.
    Everything else is checked to be as it was; raises RewriteError otherwise."""
    nb = load_notebook(data)
    index = check_page(nb, page_id)
    try:
        before = read_strokes(nb.pages[index].totalpath, strict=False)
        mark = find_mark(before, by_hand)
    except StrokeFormatError as exc:
        raise RewriteError(str(exc)) from exc
    if not mark:
        return None
    gone = {id(s) for s in mark}
    kept = [s for s in before if id(s) not in gone]
    author = NotebookAuthor.from_notebook(nb, upgrade_signature=False)
    page = author._notebook.pages[index]
    codes = ink_codes(page)
    was = codes.copy()
    wipe = _mask(mark, 3) & ~_mask([s for s in kept if s.drawn], 1)
    codes[wipe] = _BLANK
    page.layer(0).content = _encode(nb, codes)
    page.totalpath = write_strokes(kept)
    out = _to_bytes(author)

    # Compared with the file as it came: `nb` shares its pages with the author.
    old, new = load_notebook(data), load_notebook(out)
    _verify(old, new, {index})
    a, b = old.pages[index], new.pages[index]
    for attr in ("titles", "keywords"):
        marks = [sorted((_page_id(x, m), _label(m)) for m in getattr(x, attr, None) or [])
                 for x in (old, new)]
        if marks[0] != marks[1]:
            raise RewriteError(f"{attr} changed")
    if not (
        read_strokes(b.totalpath, strict=False) == kept
        and np.array_equal(ink_codes(b)[~wipe], was[~wipe])
        and a.recogn_text == b.recogn_text and a.recogn_file == b.recogn_file
        and all(x.content == y.content for n, (x, y) in enumerate(
            zip(a.layers, b.layers, strict=True)) if n)
    ):
        raise RewriteError("the page's own ink would change")
    return out
