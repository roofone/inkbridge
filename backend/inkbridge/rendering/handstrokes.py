"""Text set in the owner's handwriting font, as pen strokes the tablet can edit (ADR 0013).

The font draws filled glyphs; the tablet wants strokes (a centre line plus the outline it
fills). Each line of text is drawn in the font, thinned to one-pixel centre lines, and each
centre line becomes a stroke whose outline is that line drawn at the font's stroke width.
An outline that would enclose a hole (an "o" drawn in one go) is split in two, since a stroke
has a single outline. Numpy and Pillow only.
"""

from __future__ import annotations

import io
import math
import re
from dataclasses import dataclass, replace

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from inkbridge.adapters.supernote.strokes import PAGE_H, PAGE_W, Stroke, make_stroke, render
from inkbridge.models import words_with_marks

MARGIN_X, MARGIN_TOP, MARGIN_BOTTOM = 150, 200, 160
HEADING_PEN = 1.8  # restructured headings: pen width, times the text's
MIN_SIZE = 44  # smallest text before a page is called too long to clean


class TooLong(ValueError):
    """The text doesn't fit on one page even at the smallest size."""


@dataclass
class Line:
    text: str
    scale: float = 1.0  # headings are larger
    indent: int = 0
    hang: float = 0.0  # extra indent of a wrapped line's later rows (past its "- ")
    cont: bool = False  # a wrapped line's later row
    bold: bool = False  # a line written all in bold ("**TL;DR ...**"): the heavier pen
    date: str = ""  # a title's date, written at the right end of its row


# A date at the end of a title, however it is set off: "Title | 12/17/26", "Title - 12/17/26",
# "Title (12/17/26)".
_TITLE_DATE = re.compile(
    r"\s*(?:[|\u2014\u2013-]\s*)?\(?\s*(\d{1,2}[/.-]\d{1,2}(?:[/.-]\d{2,4})?(?: \[\?\])?)\s*\)?\s*$")


# --- marks the font may lack ------------------------------------------------------------
# Handwriting fonts rarely have ① ② ③, ↳ or a box; draw those by hand instead: a number in a
# circle, a hooked arrow, a square (ticked for done), a five-pointed star. "->" is written as
# the font's own → when it has one.
_SPECIAL = re.compile("([\u2460-\u2473]|\\[ \\]|\\[x\\]|->|\u2192|\u21b3|\u2b50)")


def _circled(ch: str) -> str | None:
    if len(ch) != 1:
        return None
    n = ord(ch) - 0x2460 + 1
    return str(n) if 1 <= n <= 20 else None


def _has(font, ch: str) -> bool:
    try:
        return font.getmask(ch).getbbox() is not None
    except Exception:  # noqa: BLE001
        return False


def _parts(text: str, font):
    """(text, kind) pieces: kind "" is plain text in the font; the others are drawn."""
    for part in _SPECIAL.split(text):
        if not part:
            continue
        if (num := _circled(part)) and not _has(font, part):
            yield num, "circle"
        elif part in ("[ ]", "[x]"):
            yield part, "box"
        elif part in ("->", "\u2192"):
            yield ("\u2192", "") if _has(font, "\u2192") else ("->", "")
        elif part == "\u21b3" and not _has(font, part):
            yield part, "hook"
        elif part == "\u2b50":
            yield part, "star"
        else:
            yield part, ""


def _width(s: str, kind: str, font) -> float:
    size = font.size
    if kind == "circle":
        return size * (0.55 + 0.3 * len(s))
    if kind in ("box", "hook"):
        return size * 0.7
    if kind == "star":
        return size * 1.15
    return font.getlength(s)


def _star(x: float, base: float, size: float) -> tuple[float, float, float]:
    """Radius and centre of a drawn ⭐: about as tall as a capital letter."""
    return size * 0.46, x + size * 0.55, base - size * 0.42


def text_length(text: str, font) -> float:
    """Width of `text` as `draw_text` writes it."""
    return sum(_width(s, kind, font) for s, kind in _parts(text, font))


def draw_text(draw, xy, text: str, font, fill=255) -> None:
    """`draw.text`, drawing by hand the marks the font lacks (see `_parts`)."""
    x, y = xy
    size = font.size
    pen = max(2, round(size / 22))
    base = y + font.getmetrics()[0]  # the baseline
    for s, kind in _parts(text, font):
        if kind == "circle":
            small = font.font_variant(size=max(8, round(size * 0.62)))
            w = size * (0.45 + 0.3 * len(s))
            top = y + size * 0.22
            bottom = top + size * 0.78
            draw.ellipse((x + size * 0.05, top, x + size * 0.05 + w, bottom), outline=fill,
                         width=pen)
            tw = small.getlength(s)
            asc = small.getbbox(s)
            draw.text((x + size * 0.05 + (w - tw) / 2,
                       (top + bottom) / 2 - (asc[1] + asc[3]) / 2), s, font=small, fill=fill)
        elif kind == "box":
            side = size * 0.6
            x0, y0 = x + size * 0.04, base - side
            draw.rectangle((x0, y0, x0 + side, base), outline=fill, width=pen)
            if s == "[x]":
                draw.line((x0 + side * 0.2, y0 + side * 0.55, x0 + side * 0.45, base - side * 0.15,
                           x0 + side * 0.95, y0 - side * 0.25), fill=fill, width=pen)
        elif kind == "hook":
            x0 = x + size * 0.1
            draw.line((x0, base - size * 0.7, x0, base - size * 0.25, x0 + size * 0.5,
                       base - size * 0.25), fill=fill, width=pen)
            draw.line((x0 + size * 0.36, base - size * 0.38, x0 + size * 0.5, base - size * 0.25,
                       x0 + size * 0.36, base - size * 0.12), fill=fill, width=pen)
        elif kind == "star":
            r, cx, cy = _star(x, base, size)
            pts = [(cx + (r if k % 2 == 0 else r * 0.42) * math.sin(math.pi * k / 5),
                    cy - (r if k % 2 == 0 else r * 0.42) * math.cos(math.pi * k / 5))
                   for k in range(10)]
            draw.line([*pts, pts[0]], fill=fill, width=pen, joint="curve")
        else:
            draw.text((x, y), s, font=font, fill=fill)
        x += _width(s, kind, font)


def lines_from_markdown(markdown: str) -> list[Line]:
    """The page's transcript as plain lines to write: Markdown marks dropped, list items and
    checkboxes kept as the writer would draw them."""
    out: list[Line] = []
    for raw in markdown.splitlines():
        s = raw.rstrip()
        if not s.strip():
            if out and out[-1].text and out[-1].scale != 1.15:  # none right under a "## "
                out.append(Line(""))
            continue
        indent = (len(s) - len(s.lstrip())) // 2
        s = s.strip()
        scale = 1.0
        if m := re.match(r"^(#{1,6})\s+(.*)", s):
            scale = 1.3 if len(m.group(1)) == 1 else 1.15
            s = m.group(2)
        s = re.sub(r"^[-*•]\s+\[\s\]\s+", "[ ] ", s)
        s = re.sub(r"^[-*•]\s+\[[xX]\]\s+", "[x] ", s)
        s = re.sub(r"^[-*•]\s+(?=[◆?→↳]\s)", "", s)  # margin symbols stand on their own
        s = re.sub(r"^[-*•]\s+", "- ", s)
        s = s.replace("◆", "*", 1) if s.startswith("◆ ") else s
        s = s.replace("◆", "<>").replace("→", "->")
        s = re.sub(r"</?u>", "", s)
        strong = bool(re.fullmatch(r"\*\*[^*].*\*\*|__[^_].*__", s))
        s = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), s)
        s = re.sub(r"(?<!\w)[*_](\S.*?)[*_](?!\w)", r"\1", s)
        s = re.sub(r"\[sketch:[^\]]*\]", "", s).strip()
        date = ""
        if scale > 1 and (m := _TITLE_DATE.search(s)) and m.start() > 0:
            s, date = s[: m.start()].rstrip(" |-\u2014\u2013"), m.group(1)
        out.append(Line(s, scale, indent, bold=strong, date=date))
    while out and not out[-1].text:
        out.pop()
    return out


def _wrap(lines: list[Line], font_bytes: bytes, size: int,
          width: int = PAGE_W - 2 * MARGIN_X) -> list[tuple[Line, str, object]]:
    """Each line broken to fit `width`, with the font to draw it in."""
    fonts: dict[float, ImageFont.FreeTypeFont] = {}
    out = []
    for line in lines:
        f = fonts.setdefault(
            line.scale, ImageFont.truetype(io.BytesIO(font_bytes), round(size * line.scale))
        )
        room = width - line.indent * size
        if line.date:  # the date keeps the right end of the title's first row
            room -= text_length(line.date, f) + size
        words = words_with_marks(line.text)
        if not words:
            out.append((line, "", f))
            continue
        hang = _hang(line, f)
        rows: list[str] = []
        cur = ""
        for w in words:
            nxt = f"{cur} {w}" if cur else w
            if cur and text_length(nxt, f) > room - (hang if rows else 0):
                rows.append(cur)
                cur = w
            else:
                cur = nxt
        rows.append(cur)
        for k, text in enumerate(rows):
            out.append((line if k == 0 else replace(line, hang=hang, date="", cont=True),
                        text, f))
    return out


def _hang(line: Line, f) -> float:
    """How far a wrapped list item's later rows are indented: past its bullet or box."""
    m = re.match(r"^(- |\[ \] |\[x\] |-> |<> |\? |\* )", line.text)
    return text_length(m.group(1), f) if m else 0.0


def layout(lines: list[Line], font_bytes: bytes, size: int = 76) -> Image.Image:
    """The text drawn white on black (ink = 255) on a page-sized image, shrunk until it fits."""
    while True:
        rows = _wrap(lines, font_bytes, size)
        step = round(size * 1.75)
        need = sum(round(step * (r[0].scale if r[1] else 0.6)) for r in rows)
        if MARGIN_TOP + need <= PAGE_H - MARGIN_BOTTOM:
            break
        if size <= MIN_SIZE:
            raise TooLong(f"text needs {need}px of height")
        size = max(MIN_SIZE, size - 6)
    img = Image.new("L", (PAGE_W, PAGE_H), 0)
    d = ImageDraw.Draw(img)
    y = MARGIN_TOP
    for line, text, f in rows:
        if text:
            draw_text(d, (MARGIN_X + line.indent * size + line.hang, y), text, f)
            if line.date and not line.cont:
                draw_text(d, (PAGE_W - MARGIN_X - text_length(line.date, f), y), line.date, f)
            y += round(step * line.scale)
        else:
            y += round(step * 0.6)
    return img


# --- centre lines -----------------------------------------------------------------------
def thin(ink: np.ndarray) -> np.ndarray:
    """Zhang-Suen thinning: one-pixel-wide centre lines of a boolean image."""
    img = np.pad(ink.astype(np.uint8), 1)
    changed = True
    while changed:
        changed = False
        for step in (0, 1):
            p = img
            n = [
                p[:-2, 1:-1], p[:-2, 2:], p[1:-1, 2:], p[2:, 2:],
                p[2:, 1:-1], p[2:, :-2], p[1:-1, :-2], p[:-2, :-2],
            ]  # P2..P9 clockwise from north
            b = sum(n)
            a = sum(((n[i] == 0) & (n[(i + 1) % 8] == 1)).astype(np.uint8) for i in range(8))
            if step == 0:
                c1, c2 = n[0] * n[2] * n[4], n[2] * n[4] * n[6]
            else:
                c1, c2 = n[0] * n[2] * n[6], n[0] * n[4] * n[6]
            kill = (p[1:-1, 1:-1] == 1) & (b >= 2) & (b <= 6) & (a == 1) & (c1 == 0) & (c2 == 0)
            if kill.any():
                img = img.copy()
                img[1:-1, 1:-1][kill] = 0
                changed = True
    return img[1:-1, 1:-1].astype(bool)


_NB = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]


def trace(skeleton: np.ndarray) -> list[list[tuple[int, int]]]:
    """Centre lines as paths of (x, y), each starting at a line end where there is one and
    going straight on at forks."""
    ys, xs = np.nonzero(skeleton)
    pix = set(zip(xs.tolist(), ys.tolist(), strict=True))

    def nbrs(p):
        return [(p[0] + dx, p[1] + dy) for dx, dy in _NB if (p[0] + dx, p[1] + dy) in pix]

    seen: set[tuple[int, int]] = set()
    paths = []
    for start in sorted(pix, key=lambda p: (len(nbrs(p)) != 1, p[0], p[1])):
        if start in seen:
            continue
        path, cur, prev = [start], start, None
        seen.add(start)
        while True:
            options = [q for q in nbrs(cur) if q not in seen]
            if not options:
                break
            if prev is not None:
                dx, dy = cur[0] - prev[0], cur[1] - prev[1]
                options.sort(key=lambda q, dx=dx, dy=dy: -((q[0] - cur[0]) * dx + (q[1] - cur[1]) * dy))
            prev, cur = cur, options[0]
            path.append(cur)
            seen.add(cur)
        if len(path) >= 3:
            paths.append(path)
    return paths


# --- outlines ---------------------------------------------------------------------------
def _boundary(mask: np.ndarray) -> list[tuple[int, int]]:
    """Outer boundary of the one blob in `mask`, clockwise (Moore neighbour tracing)."""
    h, w = mask.shape
    ys, xs = np.nonzero(mask)
    i = np.lexsort((xs, ys))[0]
    start = (int(xs[i]), int(ys[i]))
    dirs = [(1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1)]

    def on(x, y):
        return 0 <= x < w and 0 <= y < h and mask[y, x]

    ring = [start]
    cur, back = start, 4  # came from the west
    for _ in range(4 * mask.size):
        for k in range(8):
            d = (back + 1 + k) % 8
            nx, ny = cur[0] + dirs[d][0], cur[1] + dirs[d][1]
            if on(nx, ny):
                back = (d + 4) % 8
                cur = (nx, ny)
                break
        else:
            break  # a single pixel
        if cur == start:
            break
        ring.append(cur)
    # drop points in the middle of straight runs
    out = []
    for j, p in enumerate(ring):
        a, b = ring[j - 1], ring[(j + 1) % len(ring)]
        if (p[0] - a[0], p[1] - a[1]) != (b[0] - p[0], b[1] - p[1]):
            out.append(p)
    return out or ring


def _outline(points, width: int):
    """(outline ring, has a hole) of a polyline drawn `width` wide with round ends."""
    pad = width + 2
    x0 = min(p[0] for p in points) - pad
    y0 = min(p[1] for p in points) - pad
    x1 = max(p[0] for p in points) + pad
    y1 = max(p[1] for p in points) + pad
    img = Image.new("L", (x1 - x0 + 1, y1 - y0 + 1), 0)
    d = ImageDraw.Draw(img)
    local = [(x - x0, y - y0) for x, y in points]
    if len(local) > 1:
        d.line(local, fill=255, width=width, joint="curve")
    r = width / 2
    for x, y in (local[0], local[-1]):
        d.ellipse((x - r, y - r, x + r, y + r), fill=255)
    mask = np.array(img) > 0
    filled = img.copy()
    ImageDraw.floodfill(filled, (0, 0), 128)
    has_hole = bool((np.array(filled) == 0).any())
    ring = [(float(x + x0), float(y + y0)) for x, y in _boundary(mask)]
    return ring, has_hole


def layout_ruled(lines: list[Line], font_bytes: bytes, rules: list[int], step: float,
                 left: int | None = None, size: int = 76,
                 bold: Image.Image | None = None,
                 placed: list | None = None,
                 stars: list | None = None) -> Image.Image | None:
    """The text written one line per ruled line, sitting on it, from the top rule down; a
    blank line, and the rule above each heading, is left empty when there is room. Headings
    go on `bold` when given (to be drawn with a heavier pen). None when it won't fit the
    page's rules even without the empty rules and at the smallest size."""
    if not rules or step <= 0:
        return None
    x0 = left if left is not None else MARGIN_X
    width = PAGE_W - MARGIN_X - x0
    size = min(size, round(step * 0.72))
    while True:
        rows = _wrap(lines, font_bytes, size, width)
        for gaps in (True, False):
            plan = []
            for row in rows:
                if row[1]:
                    heading = row[0].scale > 1 and not row[0].cont
                    if gaps and heading and plan and plan[-1] is not None:
                        plan.append(None)
                    plan.append(row)
                elif gaps and plan and plan[-1] is not None:
                    plan.append(None)
            while plan and plan[-1] is None:
                plan.pop()
            if len(plan) <= len(rules):
                break
        else:
            if size <= MIN_SIZE:
                return None
            size = max(MIN_SIZE, size - 6)
            continue
        break
    img = Image.new("L", (PAGE_W, PAGE_H), 0)
    d = ImageDraw.Draw(img)
    heavy = ImageDraw.Draw(bold) if bold is not None else d
    lift = max(4, round(step * 0.08))
    for rule, row in zip(rules, plan):
        if row is None:
            continue
        line, text, f = row
        top = rule - lift - f.getmetrics()[0]
        x = x0 + line.indent * size + line.hang
        draw_text(heavy if line.scale > 1 or line.bold else d, (x, top), text, f)
        if line.date and not line.cont:  # right-aligned on the title's first row
            draw_text(d, (PAGE_W - MARGIN_X - text_length(line.date, f), top), line.date, f)
        if stars is not None and "\u2b50" in text:  # where each drawn star went
            for k, ch in enumerate(text):
                if ch == "\u2b50":
                    sx = x + text_length(text[:k], f)
                    base = rule - lift
                    r, cx, cy = _star(sx, base, f.size)
                    stars.append((round(cx - r), round(cy - r), round(cx + r), round(cy + r)))
        if placed is not None:  # (line, its text on this row, box drawn)
            placed.append((line, text, (round(x), round(rule - lift - f.size * 0.8),
                                        round(x + text_length(text, f)), round(rule))))
    return img


def text_to_strokes(markdown: str, font_bytes: bytes, size: int = 76, rules: list[int] | None = None,
                    step: float = 0.0, left: int | None = None,
                    placed: list | None = None,
                    stars: list | None = None) -> tuple[list[Stroke], Image.Image]:
    """Strokes writing the transcript in the font, and the page as they draw it (for the
    page bitmap). With the template's ruled lines (`rules`, spaced `step`), each line sits
    on one, starting at `left`. Raises TooLong if it won't fit one page."""
    lines = lines_from_markdown(markdown)
    bold = Image.new("L", (PAGE_W, PAGE_H), 0)
    img = layout_ruled(lines, font_bytes, rules or [], step, left, size, bold,
                       placed, stars) if rules else None
    if img is None:
        return ink_to_strokes(np.array(layout(lines, font_bytes, size)) > 127)
    ink, heavy = np.array(img) > 127, np.array(bold) > 127
    if not heavy.any():
        return ink_to_strokes(ink)
    width = pen_width(ink | heavy)
    made, _ = ink_to_strokes(ink, width=width)
    more, _ = ink_to_strokes(heavy, first_seq=len(made) + 1, width=round(width * HEADING_PEN))
    final = made + more
    return final, render(final)


def ink_to_strokes(
    ink: np.ndarray, first_seq: int = 1, width: int | None = None
) -> tuple[list[Stroke], Image.Image]:
    """Pen strokes drawing a page-sized boolean ink image (text set in the font), and the
    page as they draw it. `width` sets the pen width; by default it is the ink's own."""
    if not ink.any():
        return [], Image.new("L", (PAGE_W, PAGE_H), 255)
    skeleton = thin(ink)
    # stroke width = twice the typical distance from the centre line to the edge
    width = width or pen_width(ink, skeleton)
    strokes: list[Stroke] = []
    page = Image.new("L", (PAGE_W, PAGE_H), 255)
    draw = ImageDraw.Draw(page)

    def emit(points):
        ring, hole = _outline(points, width)
        if hole and len(points) >= 6:
            k = len(points) // 2
            emit(points[: k + 1])
            emit(points[k:])
            return
        if len(ring) < 3:
            return
        ring = [(min(max(x, 0.0), PAGE_W), min(max(y, 0.0), PAGE_H)) for x, y in ring]
        strokes.append(make_stroke([(float(x), float(y)) for x, y in points], ring, width,
                                   first_seq + len(strokes)))
        draw.polygon(ring, fill=0)

    covered: set[tuple[int, int]] = set()
    for path in trace(skeleton):
        covered.update((int(x), int(y)) for x, y in path)
        pts = path[::2]
        if pts[-1] != path[-1]:
            pts.append(path[-1])
        emit(pts)
    for x, y in _dots(skeleton, covered):  # a dot (of an i, a colon) thins to a pixel or two
        x, y = round(x), round(y)
        emit([(x - 1, y), (x + 1, y)])
    return strokes, page


def _dots(skeleton: np.ndarray, covered: set[tuple[int, int]]) -> list[tuple[float, float]]:
    """Centres of the skeleton's tiny pieces that no traced path covers."""
    ys, xs = np.nonzero(skeleton)
    left = [(int(x), int(y)) for x, y in zip(xs, ys, strict=True) if (x, y) not in covered]
    groups: list[list[tuple[int, int]]] = []
    for x, y in left:
        for g in groups:
            if any(abs(x - a) <= 3 and abs(y - b) <= 3 for a, b in g):
                g.append((x, y))
                break
        else:
            groups.append([(x, y)])
    def near_path(x, y):
        return any((x + dx, y + dy) in covered for dx in range(-2, 3) for dy in range(-2, 3))

    return [(sum(a for a, _ in g) / len(g), sum(b for _, b in g) / len(g)) for g in groups
            if not any(near_path(x, y) for x, y in g)]  # not a gap at a joint of a line


def pen_width(ink: np.ndarray, skeleton: np.ndarray | None = None) -> int:
    """The pen width that draws this ink."""
    return max(3, _stroke_width(ink, thin(ink) if skeleton is None else skeleton))


def _stroke_width(ink: np.ndarray, skeleton: np.ndarray) -> int:
    """Typical stroke width: for centre-line pixels, the shortest run of ink across them."""
    ys, xs = np.nonzero(skeleton)
    if len(xs) > 4000:
        pick = np.linspace(0, len(xs) - 1, 4000).astype(int)
        ys, xs = ys[pick], xs[pick]
    h, w = ink.shape
    widths = []
    for y, x in zip(ys.tolist(), xs.tolist(), strict=True):
        best = 99
        for dx, dy in ((1, 0), (0, 1), (1, 1), (1, -1)):
            n = 1
            for sgn in (1, -1):
                k = 1
                while 0 <= x + sgn * k * dx < w and 0 <= y + sgn * k * dy < h and \
                        ink[y + sgn * k * dy, x + sgn * k * dx] and k < 40:
                    k += 1
                n += k - 1
            best = min(best, n)
        widths.append(best)
    return round(float(np.median(widths)))
