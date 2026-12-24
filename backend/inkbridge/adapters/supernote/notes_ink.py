"""Claude's notes as ink on a page: adding them, and leaving them out when it is read (ADR 0018).

The notes are ordinary pen strokes, so the owner can move or rub them out, but every stroke
carries one unusual, constant pen pressure. That is how InkBridge tells them from the owner's
writing: `hide_notes` takes them off a loaded notebook, so Claude's words are never transcribed,
scanned, cleaned up or counted as a change to the page.
"""

from __future__ import annotations

import hashlib
import logging
import struct

import numpy as np
from PIL import Image, ImageFilter
from supernote.notebook.author import NotebookAuthor
from supernote.notebook.decoder import RattaRleDecoder

from .loading import load_notebook
from .rewrite import RewriteError, _label, _page_id, _to_bytes, _verify, check_page
from .strokes import PAGE_H, PAGE_W, Stroke, StrokeFormatError, read_strokes, render, write_strokes

log = logging.getLogger(__name__)

NOTE_PRESSURE = 1877  # the pen writes at varying pressure, and clean-up at another constant one
_TRACE = struct.pack("<3H", *([NOTE_PRESSURE] * 3))
_BLANK = RattaRleDecoder.COLORCODE_BACKGROUND
_BLACK = RattaRleDecoder.COLORCODE_BLACK


def _pressures(s: Stroke) -> tuple[int, int]:
    """Where the stroke's pressures are in its record, and how many."""
    at = s._points_at
    n = struct.unpack_from("<I", s.raw, at)[0]
    return at + 8 + 8 * n, n


def as_note(s: Stroke) -> Stroke:
    raw = bytearray(s.raw)
    at, n = _pressures(s)
    struct.pack_into(f"<{n}H", raw, at, *([NOTE_PRESSURE] * n))
    return Stroke(bytes(raw))


def is_note(s: Stroke) -> bool:
    if not s.readable:
        return False
    at, n = _pressures(s)
    return n > 0 and s.raw[at:at + 2 * n] == struct.pack("<H", NOTE_PRESSURE) * n


class _Codes(RattaRleDecoder):
    """The page bitmap as the tablet's colour codes, every one kept as it is."""

    def _precompute_color_bytes(self, palette, colormap):
        return [bytes((code,)) for code in range(256)]


def ink_codes(page) -> np.ndarray:
    """The page's main layer as colour codes (PAGE_H x PAGE_W)."""
    content = page.layer(0).content
    if not content:
        return np.full((PAGE_H, PAGE_W), _BLANK, np.uint8)
    codes, _, _ = _Codes().decode(content, PAGE_W, PAGE_H)
    return np.frombuffer(codes, np.uint8).reshape(PAGE_H, PAGE_W).copy()


def _encode(nb, codes: np.ndarray) -> bytes:
    return NotebookAuthor.from_notebook(nb, upgrade_signature=False)._rle_encoder._encode_codes(
        codes.ravel())


def _mask(strokes: list[Stroke], grow: int) -> np.ndarray:
    """Where the strokes are on the page, `grow` pixels wider all round (the tablet draws a
    stroke's edge a little differently)."""
    im = render(strokes)
    return np.array(im.filter(ImageFilter.MinFilter(2 * grow + 1)) if grow else im) < 128


def hide_notes(nb) -> dict[int, str]:
    """Take Claude's notes off the pages of a loaded notebook (in memory only). Returns, per
    page that had some, a hash of the owner's own ink on it: the page's bitmap can't tell
    whether the owner changed anything, since the tablet draws it again with the notes in it."""
    found: dict[int, str] = {}
    for i, page in enumerate(nb.pages):
        if not page.totalpath or _TRACE not in page.totalpath:
            continue
        try:
            strokes = read_strokes(page.totalpath, strict=False)
            notes = [s for s in strokes if s.drawn and is_note(s)]
            own = [s for s in strokes if not is_note(s)]
            if not notes:
                continue
            codes = ink_codes(page)
            codes[_mask(notes, 3) & ~_mask([s for s in own if s.drawn], 1)] = _BLANK
            page.layer(0).content = _encode(nb, codes)
        except (StrokeFormatError, struct.error) as exc:
            log.warning("couldn't look for Claude's notes on page %d: %s", i + 1, exc)
            continue
        page.totalpath = write_strokes(own)
        page.recogn_text = page.recogn_file = None  # the tablet's reading covers the notes too
        h = hashlib.sha256()
        for s in own:
            if s.drawn or not s.readable:
                h.update(s.raw)
        found[i] = h.hexdigest()
    return found


def add_notes(data: bytes, page_id: str, strokes: list[Stroke]) -> bytes:
    """The notebook with these strokes added to the page as Claude's notes. Everything already
    on it, and every other page, is checked to be as it was. Raises RewriteError otherwise."""
    nb = load_notebook(data)
    if str(nb.metadata.header.apply_equipment or "") != "N5":
        raise RewriteError("only Manta notebooks take notes")
    index = check_page(nb, page_id)
    try:
        before = read_strokes(nb.pages[index].totalpath, strict=False)
    except StrokeFormatError as exc:
        raise RewriteError(str(exc)) from exc
    seq = max((s.seq for s in before if s.readable), default=0)
    notes = [as_note(s.with_seq(seq + n)) for n, s in enumerate(strokes, 1)]
    author = NotebookAuthor.from_notebook(nb, upgrade_signature=False)
    page = author._notebook.pages[index]
    codes = ink_codes(page)
    was = codes.copy()
    ink = _mask(notes, 0)
    codes[ink] = _BLACK
    page.layer(0).content = _encode(nb, codes)
    page.totalpath = write_strokes(before + notes)
    out = _to_bytes(author)

    # Compared with the file as it came, not with `nb`, which shares its pages with the author.
    old, new = load_notebook(data), load_notebook(out)
    _verify(old, new, {index})
    a, b = old.pages[index], new.pages[index]
    now = ink_codes(b)
    for attr in ("titles", "keywords"):
        marks = [sorted((_page_id(x, m), _label(m)) for m in getattr(x, attr, None) or [])
                 for x in (old, new)]
        if marks[0] != marks[1]:
            raise RewriteError(f"{attr} changed")
    if not (
        read_strokes(b.totalpath, strict=False)[:len(before)] == before
        and np.array_equal(now[~ink], was[~ink])
        and a.recogn_text == b.recogn_text and a.recogn_file == b.recogn_file
        and all(x.content == y.content for n, (x, y) in enumerate(
            zip(a.layers, b.layers, strict=True)) if n)
    ):
        raise RewriteError("the page's own ink would change")
    return out


def page_ink(nb, index: int) -> Image.Image:
    """The ink on the page's main layer, black on white, without its template."""
    page = nb.pages[index]
    return Image.fromarray(np.where(ink_codes(page) == _BLANK, 255, 0).astype(np.uint8), "L")
