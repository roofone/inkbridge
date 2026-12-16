"""Make a font from the owner's handwriting, written on the tablet.

`sheet_pngs()` draws Supernote templates (one box per character, with bold ascender, x-height,
baseline and descender lines that show on e-ink). The owner writes one character per box in a
standard notebook using those templates. `build_font()` reads the pen layer only (the template
is hidden), crops each box, traces the ink to outlines and writes an OpenType font.

The box geometry is fixed in page pixels, so the template must be used at the tablet's native
size (A5 X2 Manta: 1920 x 2560).
"""

from __future__ import annotations

import io
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

PAGE_W, PAGE_H = 1920, 2560
COLS, ROWS = 7, 9
MARGIN_X, MARGIN_TOP = 64, 150
CELL_W = (PAGE_W - 2 * MARGIN_X) // COLS  # 256
CELL_H = 264
# Guide lines, as offsets from a cell's top edge.
LABEL_H = 44
ASCENDER = 74
X_HEIGHT = 140
BASELINE = 204
DESCENDER = 256

# Letters first (they matter most), then digits, ASCII punctuation, typographic punctuation.
_LETTERS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
CHARS: tuple[str, ...] = tuple(_LETTERS) + tuple(
    chr(c) for c in range(0x21, 0x7F) if chr(c) not in _LETTERS
) + tuple("‘’“”–—•…→")
PER_PAGE = COLS * ROWS
# Extra copies of the characters that repeat most, on their own sheets after the main ones.
# The font cycles through the copies so neighbouring letters (the "ll" in "hello") differ.
VARIANT_CHARS = "abcdefghijklmnopqrstuvwxyz0123456789"
VARIANTS = 2

UPM = 1000
# Font units per page pixel: the ascender line sits at 750 units.
SCALE = 750 / (BASELINE - ASCENDER)

FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


@dataclass(frozen=True)
class Cell:
    char: str
    page: int
    x: int
    y: int
    variant: int = 0  # 0 = main sheets, 1.. = extra copy number


def _pages(n: int) -> int:
    return (n + PER_PAGE - 1) // PER_PAGE


def _variant_items() -> list[tuple[str, int]]:
    # Copy 1 of every character, then copy 2, so a half-written variant sheet still helps.
    return [(ch, v) for v in range(1, VARIANTS + 1) for ch in VARIANT_CHARS]


def cells() -> list[Cell]:
    items = [(ch, 0) for ch in CHARS]
    out = []
    first_variant_page = _pages(len(CHARS))
    for i, (ch, v) in enumerate(items + _variant_items()):
        if v:
            i = first_variant_page * PER_PAGE + i - len(items)
        page, slot = divmod(i, PER_PAGE)
        r, c = divmod(slot, COLS)
        out.append(Cell(ch, page, MARGIN_X + c * CELL_W, MARGIN_TOP + r * CELL_H, v))
    return out


def page_count() -> int:
    return _pages(len(CHARS)) + _pages(len(_variant_items()))


def _font(size: int):
    try:
        return ImageFont.truetype(FONT_PATH, size)
    except OSError:
        return ImageFont.load_default(size)


def _dashed(d: ImageDraw.ImageDraw, x0: int, x1: int, y: int, fill: int, width: int) -> None:
    for x in range(x0, x1, 24):
        d.line([(x, y), (min(x + 12, x1), y)], fill=fill, width=width)


def sheet_pngs() -> list[bytes]:
    """The writing templates, one PNG per page (grayscale, native Manta size)."""
    title_font, label_font, small_font = _font(40), _font(34), _font(26)
    pages = []
    for p in range(page_count()):
        img = Image.new("L", (PAGE_W, PAGE_H), 255)
        d = ImageDraw.Draw(img)
        d.text(
            (MARGIN_X, 60),
            f"Handwriting sheet {p + 1} of {page_count()}: one character per box, "
            "sitting on the thick line",
            font=title_font,
            fill=0,
        )
        for cell in (c for c in cells() if c.page == p):
            x, y = cell.x, cell.y
            pad = 10
            # Box and label strip.
            d.rectangle([x, y, x + CELL_W, y + CELL_H], outline=0, width=3)
            d.rectangle([x, y, x + CELL_W, y + LABEL_H], fill=200, outline=0, width=3)
            d.text((x + 14, y + 2), cell.char, font=label_font, fill=0)
            if cell.variant:
                d.text((x + CELL_W - 70, y + 6), f"#{cell.variant + 1}", font=small_font, fill=0)
            # Guide lines: ascender and descender solid gray, x-height dashed, baseline black.
            d.line([(x + pad, y + ASCENDER), (x + CELL_W - pad, y + ASCENDER)], fill=120, width=2)
            _dashed(d, x + pad, x + CELL_W - pad, y + X_HEIGHT, fill=90, width=3)
            d.line([(x + pad, y + BASELINE), (x + CELL_W - pad, y + BASELINE)], fill=0, width=5)
            d.line(
                [(x + pad, y + DESCENDER), (x + CELL_W - pad, y + DESCENDER)], fill=120, width=2
            )
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        pages.append(buf.getvalue())
    return pages


# --- reading the written sheets -------------------------------------------------------------


def ink_pages_from_note(data: bytes) -> list[np.ndarray]:
    """Pen ink of each page of a .note file as bool arrays (True = ink), template hidden."""
    from supernote.notebook import ImageConverter, VisibilityOverlay, load

    nb = load(io.BytesIO(data))
    if (nb.width, nb.height) != (PAGE_W, PAGE_H):
        raise ValueError(
            f"notebook pages are {nb.width}x{nb.height}; the sheets are made for "
            f"{PAGE_W}x{PAGE_H} (A5 X2 Manta)"
        )
    conv = ImageConverter(nb)
    overlay = {"BGLAYER": VisibilityOverlay.INVISIBLE}
    out = []
    for i in range(nb.total_pages):
        img = conv.convert(i, visibility_overlay=overlay).convert("RGBA")
        arr = np.asarray(img)
        # Opaque, dark pixels are ink (black and dark-gray pens; light gray is ignored).
        out.append((arr[..., 3] > 128) & (arr[..., :3].mean(axis=2) < 200))
    return out


def ink_pages_from_images(paths: Iterable[Path]) -> list[np.ndarray]:
    """Ink from page images (for testing, or exports with the template removed)."""
    out = []
    for path in paths:
        img = Image.open(path).convert("L")
        if img.size != (PAGE_W, PAGE_H):
            img = img.resize((PAGE_W, PAGE_H))
        out.append(np.asarray(img) < 128)
    return out


INSET = 6  # stay clear of the box lines
# Strokes may run past the box (a long g tail, a wide W): read this far beyond it, and keep a
# stroke there only if most of it lies inside the box (so a neighbour's overflow is left out).
OVERFLOW = 48


def _glyph_ink(page: np.ndarray, cell: Cell) -> tuple[np.ndarray, np.ndarray]:
    """The ink around a cell's writing area, and a mask of the writing area itself."""
    y0, y1 = cell.y + LABEL_H + INSET - OVERFLOW, cell.y + CELL_H - INSET + OVERFLOW
    x0, x1 = cell.x + INSET - OVERFLOW, cell.x + CELL_W - INSET + OVERFLOW
    out = np.zeros((y1 - y0, x1 - x0), dtype=bool)
    sy0, sx0 = max(y0, 0), max(x0, 0)
    sy1, sx1 = min(y1, page.shape[0]), min(x1, page.shape[1])
    out[sy0 - y0 : sy1 - y0, sx0 - x0 : sx1 - x0] = page[sy0:sy1, sx0:sx1]
    core = np.zeros_like(out)
    core[OVERFLOW:-OVERFLOW, OVERFLOW:-OVERFLOW] = True
    return out, core


def _components(ink: np.ndarray) -> list[tuple[np.ndarray, np.ndarray]]:
    """Connected blobs of ink (8-connected), as (rows, cols) arrays."""
    h, w = ink.shape
    seen = np.zeros((h, w), dtype=bool)
    out = []
    ys, xs = np.nonzero(ink)
    for y0, x0 in zip(ys, xs, strict=True):
        if seen[y0, x0]:
            continue
        seen[y0, x0] = True
        stack, members = [(y0, x0)], []
        while stack:
            y, x = stack.pop()
            members.append((y, x))
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    ny, nx = y + dy, x + dx
                    if 0 <= ny < h and 0 <= nx < w and ink[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
        arr = np.array(members)
        out.append((arr[:, 0], arr[:, 1]))
    return out


def _clean(ink: np.ndarray, min_pixels: int = 12, core: np.ndarray | None = None) -> np.ndarray:
    """Drop specks (blobs under min_pixels) and, given `core`, blobs mostly outside it."""
    keep = np.zeros_like(ink)
    for ys, xs in _components(ink):
        inside = len(ys) if core is None else int(core[ys, xs].sum())
        if len(ys) >= min_pixels and inside * 2 > len(ys):
            keep[ys, xs] = True
    return keep


# Characters made of separate marks on purpose; stray-mark removal leaves them alone.
_MULTIPART = set("ij!?;:%\"=…“”‘’'`")


def _drop_strays(ink: np.ndarray, char: str) -> np.ndarray:
    """Remove a small mark set apart from the letter (a pen tap next to a 5)."""
    if char in _MULTIPART:
        return ink
    comps = _components(ink)
    if len(comps) < 2:
        return ink
    biggest = max(len(ys) for ys, _ in comps)
    main = next(c for c in comps if len(c[0]) == biggest)
    t, b = main[0].min(), main[0].max()
    lf, rt = main[1].min(), main[1].max()
    keep = np.zeros_like(ink)
    for ys, xs in comps:
        gap = max(t - ys.max(), ys.min() - b, lf - xs.max(), xs.min() - rt, 0)
        if len(ys) >= 0.08 * biggest or gap <= 6:
            keep[ys, xs] = True
    return keep


@dataclass
class Glyph:
    char: str
    contours: list[list[tuple]]  # each: [("move", p) | ("line", p) | ("curve", c1, c2, p)]
    xmin: float
    xmax: float
    variant: int = 0
    # Per row of the box (font units from the ink's left edge): where ink starts and ends.
    left: np.ndarray | None = None
    right: np.ndarray | None = None


def _trace(ink: np.ndarray, origin_y: float) -> tuple[list[list[tuple]], float, float]:
    """Trace ink to closed contours in font units, x from the ink's left edge."""
    import potrace

    xs = np.nonzero(ink)[1]
    left = xs.min()
    path = potrace.Bitmap(~ink).trace(turdsize=4, alphamax=1.0, opticurve=True)

    def pt(p) -> tuple[float, float]:
        return ((p.x - left) * SCALE, (origin_y - p.y) * SCALE)

    contours = []
    for curve in path:
        c = [("move", pt(curve.start_point))]
        for seg in curve.segments:
            if seg.is_corner:
                c += [("line", pt(seg.c)), ("line", pt(seg.end_point))]
            else:
                c.append(("curve", pt(seg.c1), pt(seg.c2), pt(seg.end_point)))
        contours.append(c)
    return contours, 0.0, (xs.max() - left + 1) * SCALE


def _check_template_hidden(pages: list[np.ndarray]) -> None:
    """Refuse pages whose "ink" includes the sheet's own lines (template not removed)."""
    for i, page in enumerate(pages):
        rows = [c.y + BASELINE for c in cells() if c.page == i]
        if not rows:
            continue
        band = page[rows[0] - 2 : rows[0] + 3, MARGIN_X : PAGE_W - MARGIN_X]
        if band.any(axis=0).mean() > 0.8:
            raise ValueError(
                f"page {i + 1}: the sheet's guide lines are in the ink; export the pen layer "
                "only (use the .note file, not a page image with the template)"
            )


def _profile(ink: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Leftmost and rightmost ink per row, in font units from the ink's left edge (nan = none)."""
    has = ink.any(axis=1)
    cols = np.arange(ink.shape[1])
    left_px = np.where(ink, cols, np.inf).min(axis=1)
    right_px = np.where(ink, cols, -np.inf).max(axis=1) + 1
    x0 = left_px[has].min()
    left = np.where(has, (left_px - x0) * SCALE, np.nan)
    right = np.where(has, (right_px - x0) * SCALE, np.nan)
    return left, right


# Neatening: letters of one kind are brought to the same height and set on the baseline, as
# if written more carefully. Heights come from the writer's own medians, not the guide lines,
# so the proportions stay theirs.
_HEIGHT_GROUPS = {
    "x": "acemnorsuvwxz",  # x-height letters: bottom on the baseline
    "asc": "bdfhkl",  # ascenders: bottom on the baseline
    "desc": "gpqy",  # descenders: top at the x-height letters' top
    "cap": "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789",
}
# How much wider than its group's usual a letter may be before it is narrowed.
_WIDE_LIMIT = {"m": 1.7, "w": 1.6, "M": 1.5, "W": 1.5}
_ORIGIN = BASELINE - LABEL_H - INSET + OVERFLOW  # baseline row within a cell's crop


def _rows(ink: np.ndarray) -> tuple[int, int]:
    r = np.nonzero(ink.any(axis=1))[0]
    return int(r[0]), int(r[-1]) + 1


def _thicken(ink: np.ndarray) -> np.ndarray:
    """One pixel more weight: keeps a fine pen legible at text sizes on e-ink."""
    grown = ink.copy()
    grown[1:, :] |= ink[:-1, :]
    grown[:, 1:] |= ink[:, :-1]
    return grown


def _place(
    ink: np.ndarray, scale: float, anchor: str, at: int, thicken: bool, squeeze: float = 1.0
) -> np.ndarray:
    """Scale the ink about its bbox (`squeeze` narrows it further) and put its bottom (or
    top) at row `at`."""
    rows = np.nonzero(ink.any(axis=1))[0]
    cols = np.nonzero(ink.any(axis=0))[0]
    crop = ink[rows[0] : rows[-1] + 1, cols[0] : cols[-1] + 1]
    h, w = crop.shape
    nh, nw = max(1, round(h * scale)), max(1, round(w * scale * squeeze))
    img = Image.fromarray(crop.astype(np.uint8) * 255).resize((nw, nh), Image.LANCZOS)
    small = np.asarray(img) > 40
    if thicken:
        small = _thicken(small)
    out = np.zeros_like(ink)
    top = at - small.shape[0] if anchor == "bottom" else at
    left = cols[0] + (w - small.shape[1]) // 2
    y0, x0 = max(top, 0), max(left, 0)
    y1 = min(top + small.shape[0], out.shape[0])
    x1 = min(left + small.shape[1], out.shape[1])
    out[y0:y1, x0:x1] = small[y0 - top : y1 - top, x0 - left : x1 - left]
    return out


def neaten(inks: list[tuple[Cell, np.ndarray]], strength: float = 0.85) -> list[np.ndarray]:
    """Even out letter heights, widths and baselines, and drop stray marks.

    strength 0 = as written, 1 = every letter of a kind the same height."""
    if strength <= 0:
        return [ink for _, ink in inks]
    heights: dict[str, list[int]] = {k: [] for k in _HEIGHT_GROUPS}
    tops_x: list[int] = []
    for cell, ink in inks:
        for group, chars in _HEIGHT_GROUPS.items():
            if cell.char in chars:
                t, b = _rows(ink)
                heights[group].append(b - t)
                if group == "x":
                    tops_x.append(t)
    target = {g: float(np.median(v)) for g, v in heights.items() if v}
    # Width per unit height, per group: a letter far wider than its group's usual is narrowed.
    aspect: dict[str, list[float]] = {k: [] for k in _HEIGHT_GROUPS}
    for cell, ink in inks:
        group = next((g for g, cs in _HEIGHT_GROUPS.items() if cell.char in cs), None)
        if group:
            t, b = _rows(ink)
            cols = np.nonzero(ink.any(axis=0))[0]
            aspect[group].append((cols[-1] - cols[0] + 1) / (b - t))
    usual = {g: float(np.median(v)) for g, v in aspect.items() if v}
    x_top = round(float(np.median(tops_x))) if tops_x else None
    out = []
    for cell, ink in inks:
        ink = _drop_strays(ink, cell.char)
        group = next((g for g, cs in _HEIGHT_GROUPS.items() if cell.char in cs), None)
        if group is None or group not in target or (group == "desc" and x_top is None):
            out.append(_thicken(ink))
            continue
        t, b = _rows(ink)
        scale = min(max((target[group] / (b - t)) ** strength, 0.7), 1.4)
        cols = np.nonzero(ink.any(axis=0))[0]
        ratio = (cols[-1] - cols[0] + 1) / (b - t) / usual[group]
        limit = _WIDE_LIMIT.get(cell.char, 1.45)
        squeeze = (limit / ratio) ** strength if ratio > limit else 1.0
        if group == "desc":
            at = round(t + (x_top - t) * strength)
            out.append(_place(ink, scale, "top", at, thicken=True, squeeze=squeeze))
        else:
            at = round(b + (_ORIGIN - b) * strength)
            out.append(_place(ink, scale, "bottom", at, thicken=True, squeeze=squeeze))
    return out


def _vary(ink: np.ndarray, seed: int, wobble: float = 2.5) -> np.ndarray:
    """A plausible second take on a written character: a smooth, small warp of the strokes
    (up to `wobble` px), a slight lean and size change, and a small shift on the baseline."""
    rng = np.random.default_rng(seed)
    h, w = ink.shape
    rows = np.nonzero(ink.any(axis=1))[0]
    cols = np.nonzero(ink.any(axis=0))[0]
    cy, cx = (rows[0] + rows[-1]) / 2, (cols[0] + cols[-1]) / 2
    bottom = rows[-1]

    def field() -> np.ndarray:
        coarse = rng.uniform(-1, 1, (4, 4)).astype(np.float32)
        img = Image.fromarray(coarse, mode="F").resize((w, h), Image.BICUBIC)
        return np.asarray(img) * wobble

    dy, dx = field(), field()
    lean = np.radians(rng.uniform(-2.5, 2.5))
    size = rng.uniform(0.96, 1.04)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    # Inverse map: for each output pixel, where it comes from. Scale and lean keep the
    # baseline (the ink's bottom) in place.
    sy = (yy - bottom) / size + bottom
    sx = (xx - cx) / size + cx - np.tan(lean) * (yy - bottom)
    sy += dy
    sx += dx + rng.uniform(-3, 3)
    iy = np.clip(np.rint(sy).astype(int), 0, h - 1)
    ix = np.clip(np.rint(sx).astype(int), 0, w - 1)
    inside = (sy >= 0) & (sy < h) & (sx >= 0) & (sx < w)
    out = ink[iy, ix] & inside
    return _clean(out) if out.any() else ink


def read_glyphs(
    pages: list[np.ndarray], neat: float = 0.0, make_variants: bool = False
) -> tuple[list[Glyph], list[str]]:
    """Glyphs for every box with ink, and the main-sheet characters whose boxes were empty.

    Empty variant boxes are skipped without a mention: the main glyph covers them, or with
    `make_variants` a slightly varied copy of it is made (see `_vary`).
    `neat` (0..1) evens out letter heights and baselines; see `neaten`."""
    _check_template_hidden(pages)
    glyphs, missing = [], []
    origin = _ORIGIN
    written = []
    for cell in cells():
        ink = None
        if cell.page < len(pages):
            raw, core = _glyph_ink(pages[cell.page], cell)
            ink = _clean(raw, core=core)
        if (ink is None or not ink.any()) and cell.variant and make_variants:
            main = next((i for c, i in written if c.char == cell.char and not c.variant), None)
            if main is not None:
                ink = _vary(main, seed=ord(cell.char) * 10 + cell.variant)
        if ink is None or not ink.any():
            if not cell.variant:
                missing.append(cell.char)
            continue
        written.append((cell, ink))
    for (cell, _), ink in zip(written, neaten(written, neat), strict=True):
        contours, xmin, xmax = _trace(ink, origin)
        left, right = _profile(ink)
        glyphs.append(Glyph(cell.char, contours, xmin, xmax, cell.variant, left, right))
    return glyphs, missing


# --- writing the font ------------------------------------------------------------------------


def _glyph_name(ch: str) -> str:
    from fontTools.agl import UV2AGL

    return UV2AGL.get(ord(ch), f"uni{ord(ch):04X}")


def build_font(
    pages: list[np.ndarray],
    family: str = "My Handwriting",
    kern: bool = True,
    neat: float = 0.0,
    make_variants: bool = False,
) -> tuple[bytes, list[str]]:
    """An OpenType (CFF) font from written sheets, and the characters left out."""
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.t2CharStringPen import T2CharStringPen

    glyphs, missing = read_glyphs(pages, neat, make_variants)
    have_base = {g.char for g in glyphs if not g.variant}
    glyphs = [g for g in glyphs if not g.variant or g.char in have_base]
    side = SIDE_BEARING
    space = round(0.22 * UPM)

    order = [".notdef", "space"]
    cmap = {0x20: "space"}
    charstrings, metrics = {}, {}

    pen = T2CharStringPen(0, None)
    charstrings[".notdef"] = pen.getCharString()
    metrics[".notdef"] = (space, 0)
    pen = T2CharStringPen(space, None)
    charstrings["space"] = pen.getCharString()
    metrics["space"] = (space, 0)

    for g in glyphs:
        name = _glyph_name(g.char) + (f".alt{g.variant}" if g.variant else "")
        advance = round(g.xmax - g.xmin + 2 * side)
        pen = T2CharStringPen(advance, None)
        for contour in g.contours:
            for op in contour:
                pts = [(round(x + side), round(y)) for x, y in op[1:]]
                if op[0] == "move":
                    pen.moveTo(pts[0])
                elif op[0] == "line":
                    pen.lineTo(pts[0])
                else:
                    pen.curveTo(*pts)
            pen.closePath()
        order.append(name)
        if not g.variant:
            cmap[ord(g.char)] = name
        charstrings[name] = pen.getCharString()
        metrics[name] = (advance, side)

    ascent = round((BASELINE - ASCENDER) * SCALE * 1.15)
    descent = round((DESCENDER - BASELINE) * SCALE * 1.15)
    ps_name = "".join(ch for ch in family if ch.isalnum()) or "Handwriting"

    fb = FontBuilder(UPM, isTTF=False)
    fb.setupGlyphOrder(order)
    fb.setupCharacterMap(cmap)
    fb.setupCFF(ps_name, {"FullName": family}, charstrings, {})
    fb.setupHorizontalMetrics(metrics)
    fb.setupHorizontalHeader(ascent=ascent, descent=-descent)
    fb.setupNameTable({"familyName": family, "styleName": "Regular"})
    fb.setupOS2(
        sTypoAscender=ascent,
        sTypoDescender=-descent,
        sTypoLineGap=0,
        usWinAscent=ascent,
        usWinDescent=descent,
        sxHeight=round((BASELINE - X_HEIGHT) * SCALE),
        sCapHeight=round((BASELINE - ASCENDER) * SCALE),
    )
    fb.setupPost()
    fea = _alternates_feature(glyphs)
    if kern:
        fea += _kerning_feature(glyphs, side)
    if fea:
        fb.addOpenTypeFeatures(fea)
    buf = io.BytesIO()
    fb.save(buf)
    return buf.getvalue(), missing


# Spacing: a small fixed side bearing, then pair kerning that sets the closest ink of every
# letter pair to KERN_GAP. Handwritten letters vary in shape far more than type, so fixed
# bearings alone leave gaps like "W o" and collisions like "r n".
SIDE_BEARING = 20
KERN_GAP = 65
KERN_REACH = 30  # font units up/down that a stroke "shadows" (keeps T-o, V-a from colliding)
KERN_MIN, KERN_MAX = -160, 60
KERN_SKIP = 12  # adjustments smaller than this are left out


# Marks that read as their own character only with clear space around them.
_SMALL_MARKS = set(".,;:!?'\"‘’“”-")


def _shadow(profile: np.ndarray, rows: int, mode: str) -> np.ndarray:
    """Spread each row's extreme over neighbouring rows (min for left edges, max for right)."""
    out = profile.copy()
    for d in range(1, rows + 1):
        for shifted in (np.roll(profile, d), np.roll(profile, -d)):
            if mode == "max":
                out = np.fmax(out, shifted)
            else:
                out = np.fmin(out, shifted)
    return out


def _pair_kern(a_right_gap: np.ndarray, b_left: np.ndarray, side: int) -> int | None:
    """Kerning that brings the closest ink of A then B to KERN_GAP (None: no shared rows)."""
    gaps = a_right_gap + 2 * side + b_left
    if np.all(np.isnan(gaps)):
        return None
    k = KERN_GAP - float(np.nanmin(gaps))
    return round(min(max(k, KERN_MIN), KERN_MAX))


def _kerning_feature(glyphs: list[Glyph], side: int) -> str:
    """`kern` rules between every pair of characters, by class (a char with its copies)."""
    reach = max(1, round(KERN_REACH / SCALE))
    by_char: dict[str, list[Glyph]] = {}
    for g in glyphs:
        if g.left is not None:
            by_char.setdefault(g.char, []).append(g)
    if len(by_char) < 2:
        return ""
    # Per char: the worst case over its copies. Right gap = advance space to the right of ink.
    right_gap, left = {}, {}
    for ch, gs in by_char.items():
        width = [g.xmax - g.xmin for g in gs]
        rg = [w - _shadow(g.right, reach, "max") for g, w in zip(gs, width, strict=True)]
        lf = [_shadow(g.left, reach, "min") for g in gs]
        right_gap[ch] = np.fmin.reduce(rg) if len(rg) > 1 else rg[0]
        left[ch] = np.fmin.reduce(lf) if len(lf) > 1 else lf[0]

    def name(g: Glyph) -> str:
        return _glyph_name(g.char) + (f".alt{g.variant}" if g.variant else "")

    classes = {ch: f"@k{i}" for i, ch in enumerate(by_char)}
    lines = [f"{classes[ch]} = [{' '.join(name(g) for g in gs)}];" for ch, gs in by_char.items()]
    rules = []
    for a in by_char:
        for b in by_char:
            k = _pair_kern(right_gap[a], left[b], side)
            if k is not None and (a in _SMALL_MARKS or b in _SMALL_MARKS):
                k = max(k, -30)  # don't tuck a period under a 4 or 7
            if k is not None and abs(k) >= KERN_SKIP:
                rules.append(f"    pos {classes[a]} {classes[b]} {k};")
    if not rules:
        return ""
    return "\n".join(lines) + "\nfeature kern {\n" + "\n".join(rules) + "\n} kern;\n"


def _alternates_feature(glyphs: list[Glyph]) -> str:
    """`calt` rules that cycle main → copy 1 → copy 2 → main along a run of letters/digits."""
    copies: dict[str, set[int]] = {}
    for g in glyphs:
        if g.char in VARIANT_CHARS:
            copies.setdefault(g.char, set()).add(g.variant)
    if not any(len(v) > 1 for v in copies.values()):
        return ""
    base = {ch: _glyph_name(ch) for ch in copies}
    every = " ".join(
        base[ch] + (f".alt{v}" if v else "") for ch, vs in copies.items() for v in sorted(vs)
    )
    rules = []
    # Later copies first: a glyph after copy N-1 becomes copy N (when it has one).
    for n in range(VARIANTS, 0, -1):
        chars = [ch for ch, vs in copies.items() if {0, n} <= vs]
        if not chars:
            continue
        prev = (
            " ".join(base[c] for c in copies)
            if n == 1
            else " ".join(f"{base[c]}.alt{n - 1}" for c, vs in copies.items() if n - 1 in vs)
        )
        if not prev:
            continue
        src = " ".join(base[c] for c in chars)
        dst = " ".join(f"{base[c]}.alt{n}" for c in chars)
        rules.append(f"    sub [{prev}] [{src}]' by [{dst}];")
    return (
        f"@hand = [{every}];\n"
        "feature calt {\n" + "\n".join(rules) + "\n} calt;\n"
    )


def preview_png(font: bytes, text: str, size: int = 64, width: int = 1600) -> bytes:
    """A sample of text set in the font, to check spacing and baseline."""
    f = ImageFont.truetype(io.BytesIO(font), size)
    lines = text.splitlines() or [text]
    line_h = int(size * 1.6)
    img = Image.new("L", (width, 40 + line_h * len(lines)), 255)
    d = ImageDraw.Draw(img)
    for i, line in enumerate(lines):
        d.text((30, 20 + i * line_h), line, font=f, fill=0)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()
