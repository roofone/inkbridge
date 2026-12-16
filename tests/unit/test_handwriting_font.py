import io

import numpy as np
import pytest
from fontTools.pens.boundsPen import BoundsPen
from fontTools.ttLib import TTFont
from PIL import Image, ImageDraw, ImageFont, features

from inkbridge.fonts import handwriting as h


def _written_pages(skip: str = "", variants: bool = False) -> list[np.ndarray]:
    """Fake handwriting: each character drawn on its box's baseline, no template."""
    font = ImageFont.truetype(h.FONT_PATH, 120)
    pages = [Image.new("L", (h.PAGE_W, h.PAGE_H), 255) for _ in range(h.page_count())]
    for c in h.cells():
        if c.char in skip or (c.variant and not variants):
            continue
        d = ImageDraw.Draw(pages[c.page])
        d.text((c.x + 60, c.y + h.BASELINE), c.char, font=font, fill=0, anchor="ls")
    return [np.asarray(p) < 128 for p in pages]


def test_cells_fit_on_the_page_and_cover_every_char():
    cs = h.cells()
    assert [c.char for c in cs if not c.variant] == list(h.CHARS)
    assert len(set(h.CHARS)) == len(h.CHARS)
    assert len(cs) == len(h.CHARS) + h.VARIANTS * len(h.VARIANT_CHARS)
    assert len({(c.page, c.x, c.y) for c in cs}) == len(cs)  # no two boxes overlap
    first_variant_page = min(c.page for c in cs if c.variant)
    assert all(c.page < first_variant_page for c in cs if not c.variant)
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


def test_variants_become_alternates_cycled_by_calt():
    data, missing = h.build_font(_written_pages(variants=True))
    assert missing == []
    font = TTFont(io.BytesIO(data))
    names = set(font.getGlyphOrder())
    assert {"l", "l.alt1", "l.alt2", "one.alt2"} <= names
    assert font.getBestCmap()[ord("l")] == "l"
    feats = [fr.FeatureTag for fr in font["GSUB"].table.FeatureList.FeatureRecord]
    assert "calt" in feats


def test_no_variants_means_no_calt():
    data, _ = h.build_font(_written_pages())
    font = TTFont(io.BytesIO(data))
    assert "GSUB" not in font
    assert not any(n.endswith(".alt1") for n in font.getGlyphOrder())


@pytest.mark.skipif(not features.check("raqm"), reason="needs Pillow with libraqm")
def test_repeated_letters_differ_when_shaped():
    pages = _written_pages()
    # Give each copy of "l" a distinct shape: copy 2 a wide bar, copy 3 a box.
    for c in h.cells():
        if c.char == "l" and c.variant:
            ink = np.zeros((h.CELL_H - h.LABEL_H - 12, h.CELL_W - 12), bool)
            base = h.BASELINE - h.LABEL_H - 6
            if c.variant == 1:
                ink[base - 120 : base, 40:140] = True
            else:
                ink[base - 120 : base, 40:60] = True
                ink[base - 20 : base, 40:200] = True
            y0, x0 = c.y + h.LABEL_H + 6, c.x + 6
            pages[c.page][y0 : y0 + ink.shape[0], x0 : x0 + ink.shape[1]] = ink
    data, _ = h.build_font(pages)
    f = ImageFont.truetype(io.BytesIO(data), 80)
    one = f.getbbox("l")[2]
    three = f.getbbox("lll")[2]
    assert three > 3 * one + 40  # the 2nd and 3rd "l" are the wider copies


def _kern(font: TTFont, left: str, right: str) -> int:
    """Total kern of a pair, from the font's class-based kern lookups."""
    cmap = font.getBestCmap()
    a, b = cmap[ord(left)], cmap[ord(right)]
    total = 0
    for lookup in font["GPOS"].table.LookupList.Lookup:
        for st in lookup.SubTable:
            if st.Format != 2 or a not in st.Coverage.glyphs:
                continue
            c1 = st.ClassDef1.classDefs.get(a, 0)
            c2 = st.ClassDef2.classDefs.get(b, 0)
            rec = st.Class1Record[c1].Class2Record[c2].Value1
            total += getattr(rec, "XAdvance", 0) or 0
    return total


def test_kerning_tightens_open_pairs_and_opens_tight_ones():
    pages = _written_pages()
    data, _ = h.build_font(pages)
    font = TTFont(io.BytesIO(data))
    assert "GPOS" in font
    assert _kern(font, "T", "o") < -40  # o tucks under the T's bar
    assert _kern(font, "V", "A") < -40
    assert _kern(font, "l", "l") == 0 or abs(_kern(font, "l", "l")) < 40

    plain, _ = h.build_font(pages, kern=False)
    assert "GPOS" not in TTFont(io.BytesIO(plain))


def test_a_tail_past_the_box_is_kept_and_a_neighbours_is_not():
    pages = _written_pages()
    g = next(c for c in h.cells() if c.char == "g" and not c.variant)
    below = next(c for c in h.cells() if c.page == g.page and c.x == g.x and c.y > g.y)
    before = next(x for x in h.read_glyphs(pages)[0] if x.char == below.char and not x.variant)
    page = pages[g.page].copy()
    # A stroke from the g's box down past its bottom edge, into the label strip below.
    page[g.y + h.BASELINE - 40 : g.y + h.CELL_H + 25, g.x + 100 : g.x + 104] = True
    glyphs, _ = h.read_glyphs([page, *pages[1:]])
    by = {x.char: x for x in glyphs if not x.variant}
    tail_bottom = min(pt[1] for c in by["g"].contours for op in c for pt in op[1:])
    assert tail_bottom < -(h.CELL_H - h.BASELINE + 15) * h.SCALE
    assert by[below.char].xmax == before.xmax  # the glyph below didn't pick it up


def test_neaten_evens_out_letter_heights():
    pages = _written_pages()
    # Write "x" twice as tall as the other x-height letters.
    font = ImageFont.truetype(h.FONT_PATH, 160)
    for c in h.cells():
        if c.char == "x" and not c.variant:
            pages[c.page][c.y + h.LABEL_H : c.y + h.CELL_H, c.x : c.x + h.CELL_W] = False
            img = Image.new("L", (h.CELL_W, h.CELL_H), 255)
            ImageDraw.Draw(img).text((40, h.BASELINE), "x", font=font, fill=0, anchor="ls")
            pages[c.page][c.y : c.y + h.CELL_H, c.x : c.x + h.CELL_W] |= np.asarray(img) < 128

    def height(neat: float, ch: str) -> float:
        g = next(x for x in h.read_glyphs(pages, neat)[0] if x.char == ch and not x.variant)
        ys = [pt[1] for c in g.contours for op in c for pt in op[1:]]
        return max(ys) - min(ys)

    assert height(0, "x") > 1.2 * height(0, "o")
    assert height(1, "x") < 1.15 * height(1, "o")


def test_stray_mark_is_dropped_but_an_i_keeps_its_dot():
    ink = np.zeros((100, 100), bool)
    ink[20:80, 45:50] = True  # stem
    ink[85:89, 10:14] = True  # tap away from it
    assert not h._drop_strays(ink, "5")[86, 11]
    assert h._drop_strays(ink, "i")[86, 11]
    assert h._drop_strays(ink, "5")[50, 47]


def test_make_variants_fills_empty_copy_boxes_with_different_shapes():
    glyphs, missing = h.read_glyphs(_written_pages(), make_variants=True)
    assert missing == []
    ls = {g.variant: g for g in glyphs if g.char == "a"}
    assert set(ls) == {0, 1, 2}
    assert ls[1].contours != ls[0].contours and ls[2].contours != ls[1].contours
    # Still the same letter: about the same size.
    assert abs((ls[1].xmax - ls[1].xmin) - (ls[0].xmax - ls[0].xmin)) < 0.15 * ls[0].xmax
    # Without the flag, empty copy boxes stay empty.
    plain, _ = h.read_glyphs(_written_pages())
    assert not any(g.variant for g in plain)
