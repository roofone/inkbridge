import io

import numpy as np
import pytest
from fontTools.pens.boundsPen import BoundsPen
from fontTools.ttLib import TTFont
from PIL import Image, ImageDraw, ImageFont

from inkbridge.fonts import handwriting as h


def _written_pages(skip: str = "") -> list[np.ndarray]:
    """Fake handwriting: each character drawn on its box's baseline, no template."""
    font = ImageFont.truetype(h.FONT_PATH, 120)
    pages = [Image.new("L", (h.PAGE_W, h.PAGE_H), 255) for _ in range(h.page_count())]
    for c in h.cells():
        if c.char in skip:
            continue
        d = ImageDraw.Draw(pages[c.page])
        d.text((c.x + 60, c.y + h.BASELINE), c.char, font=font, fill=0, anchor="ls")
    return [np.asarray(p) < 128 for p in pages]


def test_cells_fit_on_the_page_and_cover_every_char():
    cs = h.cells()
    assert [c.char for c in cs] == list(h.CHARS)
    assert len(set(h.CHARS)) == len(h.CHARS)
    for c in cs:
        assert c.x + h.CELL_W <= h.PAGE_W and c.y + h.CELL_H <= h.PAGE_H
    pngs = h.sheet_pngs()
    assert len(pngs) == h.page_count()
    assert Image.open(io.BytesIO(pngs[0])).size == (h.PAGE_W, h.PAGE_H)


def test_build_font_maps_every_written_char_and_keeps_the_baseline():
    data, missing = h.build_font(_written_pages(skip="Q"), family="Test Hand")
    assert missing == ["Q"]
    font = TTFont(io.BytesIO(data))
    cmap = font.getBestCmap()
    assert ord("Q") not in cmap
    assert all(ord(ch) in cmap for ch in h.CHARS if ch != "Q")
    gs = font.getGlyphSet()

    def bounds(ch):
        pen = BoundsPen(gs)
        gs[cmap[ord(ch)]].draw(pen)
        return pen.bounds

    x_min_y = bounds("x")[1]
    p_min_y = bounds("p")[1]
    assert abs(x_min_y) < 40  # sits on the baseline
    assert p_min_y < -100  # descender below it
    assert bounds("H")[3] > bounds("x")[3]  # caps taller than x-height
    assert font["name"].getDebugName(1) == "Test Hand"


def test_template_left_in_the_ink_is_refused():
    sheet = np.asarray(Image.open(io.BytesIO(h.sheet_pngs()[0])).convert("L")) < 128
    with pytest.raises(ValueError, match="guide lines"):
        h.read_glyphs([sheet])


def test_specks_are_dropped():
    ink = np.zeros((50, 50), bool)
    ink[5, 5] = True
    ink[20:30, 20:30] = True
    out = h._clean(ink)
    assert not out[5, 5] and out[25, 25]


def test_note_of_another_size_is_refused():
    from supernote.testing.notebook_fixtures import build_synthetic_notebook

    sn = build_synthetic_notebook(["abc"])  # Nomad-sized pages
    with pytest.raises(ValueError, match="1920x2560"):
        h.ink_pages_from_note(sn.data)
