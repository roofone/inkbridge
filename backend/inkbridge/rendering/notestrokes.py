"""Claude's notes in small type in the empty part of a page (ADR 0018): typed, so they are told
from the owner's handwriting at a glance and take little room."""

from __future__ import annotations

import re
import unicodedata

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from inkbridge.adapters.supernote.strokes import PAGE_H, PAGE_W, Stroke, make_stroke
from inkbridge.rendering.handstrokes import _has, _outline, thin, trace
from inkbridge.rendering.relayout import margin_line, ruled_lines, writing_rules

TITLE = "Claude's notes"
MORE = "(more in Notion)"
LEFT, RIGHT = 130, PAGE_W - 110
NARROW = 800  # a row with less room than this isn't written on
GAP = 40  # kept clear between a note and the owner's ink
STEP = 106  # row height on a page without ruled lines
FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"  # fonts-dejavu-core (Dockerfile)
# (font size, about how high a row is) in pixels at 300 to the inch, the first that fits:
# a whole number of rows goes in each ruled line
SIZES = ((38, 53), (32, 42))
_SWAPS = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'", "–": "-", "—": "-", "…": "...",
                        "·": "-", "•": "-", "\u00a0": " ", "\u202f": " "})


def note_lines(notes) -> list[str]:
    """What is written for each note: its line, the note, and the name of what it rests on."""
    out = []
    for n in notes:
        line = re.sub(r"^\s*(#+|[-*•]|\d+[.)])\s+(\[[ xX]\]\s*)?", "", n.line)
        words = re.sub(r"\*\*|</?u>|~~", "", line).split()
        quoted = " ".join(words[:7]) + ("..." if len(words) > 7 else "")
        source = f" ({n.links[0][0].strip()[:60]})" if n.links and n.links[0][0].strip() else ""
        out.append(f'- "{quoted}" {n.text}{source}')
    return out


def _writable(text: str, font) -> str:
    """The text in characters the font has: accents dropped, others left out."""
    out = []
    for ch in unicodedata.normalize("NFC", text.translate(_SWAPS)):
        if ch == " " or _has(font, ch):
            out.append(ch)
            continue
        out += [c for c in unicodedata.normalize("NFKD", ch) if _has(font, c)]
    return " ".join("".join(out).split())


def _rows(ink: np.ndarray, rules: list[int], step: float, start: int) -> list[tuple[int, int] | None]:
    """For each row (its baseline), how far right it can be written: (baseline, right), or
    None where the owner's ink leaves too little room."""
    out: list[tuple[int, int] | None] = []
    for base in rules:
        band = ink[max(0, round(base - step)):round(base + 0.3 * step), start - GAP:]
        cols = np.nonzero(band.any(axis=0))[0]
        right = RIGHT if not cols.size else min(RIGHT, int(cols[0]) + start - 2 * GAP)
        out.append((base, right) if right - start >= NARROW else None)
    return out


def _runs(rows) -> list[list[tuple[int, int]]]:
    """Stretches of free rows: the one at the foot of the page first, then the longest."""
    runs: list[list] = [[]]
    for row in rows:
        if row is None:
            runs.append([])
        else:
            runs[-1].append(row)
    last, rest = runs[-1], runs[:-1]
    # a row is left empty under the owner's writing
    return [r[1:] for r in [last, *sorted(rest, key=len, reverse=True)] if len(r) > 1]


def _fit(lines: list[str], rows, font, start: int) -> tuple[list[tuple[str, int, int]], int]:
    """The lines wrapped into the rows: (text, left, baseline) pieces, and how many of the
    lines fitted whole."""
    out: list[tuple[str, int, int]] = []
    at = 0
    for done, line in enumerate(lines):
        words, first, piece = line.split(), True, []
        hang = font.getlength("- ") if line.startswith("- ") else 0
        while words:
            if at >= len(rows):
                return out, done
            base, right = rows[at]
            left = start + (0 if first else round(hang))
            taken = 1
            while taken < len(words) and left + font.getlength(
                    " ".join(words[:taken + 1])) <= right:
                taken += 1
            piece.append((" ".join(words[:taken]), left, base))
            words, first, at = words[taken:], False, at + 1
        out += piece
    return out, len(lines)


def notes_to_strokes(notes, scan: Image.Image, ink: Image.Image) -> tuple[list[Stroke], int]:
    """Strokes typing the notes on the page's free rows, under a heading with a line above it,
    and how many of the notes they hold (0: the page has no room). `scan` is the page with its
    ruled lines, `ink` only what is written on it."""
    rules, step = writing_rules(ruled_lines(scan))
    if not rules:
        rules, step = list(range(2 * STEP, PAGE_H - STEP // 2, STEP)), float(STEP)
    margin = margin_line(scan)
    start = LEFT if margin is None else margin + 28
    dark = np.array(ink.convert("L")) < 128
    best: tuple[int, list, object, float] = (0, [], None, step)
    for size, row in SIZES:
        per_rule = max(1, round(step / row))
        pitch = step / per_rule
        bases = [round(r - pitch * k) for r in rules for k in reversed(range(per_rule))]
        font = ImageFont.truetype(FONT_PATH, min(size, round(0.8 * pitch)))
        lines = [TITLE, *(_writable(t, font) for t in note_lines(notes))]
        for rows in _runs(_rows(dark, bases, pitch, start)):
            pieces, fitted = _fit(lines, rows, font, start)
            if fitted <= len(notes):  # not all: say so on the last row kept for it
                pieces, fitted = _fit(lines, rows[:-1], font, start)
                used = len(pieces)
                if fitted > 1:
                    pieces.append((MORE, start, rows[used][0]))
            if fitted - 1 > best[0]:
                best = (fitted - 1, pieces, font, pitch)
        if best[0] == len(notes):
            break
    count, pieces, font, pitch = best
    if not count:
        return [], 0
    top = pieces[0][2] - round(1.1 * pitch)
    out = [_bar(start, top, 420)]
    for text, left, base in pieces:
        out += _typed(text, left, base - round(0.12 * pitch), font, len(out) + 1)
    return out, count


# --- typed letters ------------------------------------------------------------------------
# The tablet shows a stroke by its outline until the stroke is moved, and then draws it again
# along its centre line at its thickness. So the centre lines alone must make the whole letter.
FINE = 6  # letters are traced this many times larger, for smooth lines


def _bar(x: int, y: int, length: int) -> Stroke:
    ring = [(x, y), (x + length, y), (x + length, y + 2), (x, y + 2)]
    return make_stroke([(x, y + 1), (x + length, y + 1)], ring, 3, 1)


def _pen(font) -> float:
    return max(2.4, font.size / 13)


def _typed(text: str, left: int, base: int, font, seq: int) -> list[Stroke]:
    """The text as strokes, its baseline at `base`."""
    out = []
    shapes: dict[str, list] = {}
    for i, ch in enumerate(text):
        if ch == " ":
            continue
        if ch not in shapes:
            shapes[ch] = _letter(ch, font)
        x = left + round(font.getlength(text[:i + 1]) - font.getlength(ch))
        for centre, ring in shapes[ch]:
            out.append(make_stroke([(x + a, base + b) for a, b in centre],
                                   [(x + a, base + b) for a, b in ring], _pen(font),
                                   seq + len(out)))
    return out


def _letter(ch: str, font) -> list[tuple[list, list]]:
    """(centre line, outline) of each stroke of a letter, from its left end and baseline."""
    large = font.font_variant(size=font.size * FINE)
    pad, ascent = 4 * FINE, large.getmetrics()[0]
    im = Image.new("L", (round(large.getlength(ch)) + 4 * pad, sum(large.getmetrics()) + 2 * pad))
    ImageDraw.Draw(im).text((2 * pad, pad), ch, font=large, fill=255)
    pen = round(_pen(font) * FINE)
    out = []

    def place(points):
        return [((x - 2 * pad) / FINE, (y - pad - ascent) / FINE) for x, y in points]

    def emit(path):
        ring, hole = _outline(path, pen)
        if hole and len(path) >= 6:  # a stroke has a single outline: an o is drawn in two
            half = len(path) // 2
            emit(path[:half + 1])
            emit(path[half:])
            return
        out.append((place(_simpler(path, 1.0)), place(_simpler(ring, 0.8))))

    for part in _parts_of(np.array(im) > 127):
        ys, xs = np.nonzero(part)
        x0, x1, y0, y1 = int(xs.min()), int(xs.max()), int(ys.min()), int(ys.max())
        if max(x1 - x0, y1 - y0) < 1.8 * pen:  # a dot
            x, y = (x0 + x1) // 2, (y0 + y1) // 2
            emit([(x, y - FINE // 2), (x, y + FINE // 2)])
            continue
        paths = trace(thin(part))
        for path in paths:
            if len(path) > pen or len(paths) == 1:  # not a spur at the corner of a line's end
                emit(path)
    return out


def _simpler(points: list, off: float) -> list:
    """The line with the points left out that lie within `off` of it (Douglas-Peucker)."""
    keep, spans = {0, len(points) - 1}, [(0, len(points) - 1)]
    at = np.array(points, float)
    while spans:
        a, b = spans.pop()
        if b - a < 2:
            continue
        along, rest = at[b] - at[a], at[a + 1:b] - at[a]
        length = float(np.hypot(*along))
        far = (np.abs(along[0] * rest[:, 1] - along[1] * rest[:, 0]) / length if length
               else np.hypot(rest[:, 0], rest[:, 1]))
        k = int(far.argmax())
        if far[k] > off:
            keep.add(a + 1 + k)
            spans += [(a, a + 1 + k), (a + 1 + k, b)]
    return [points[i] for i in sorted(keep)]


def _parts_of(mask: np.ndarray) -> list[np.ndarray]:
    """The connected parts of a letter (an i has two)."""
    out = []
    left = Image.fromarray(np.where(mask, 255, 0).astype(np.uint8), "L").copy()
    while (rest := np.argwhere(np.array(left) == 255)).size:
        y, x = rest[0]
        ImageDraw.floodfill(left, (int(x), int(y)), 128)
        part = np.array(left) == 128
        out.append(part)
        left.paste(0, mask=Image.fromarray(np.where(part, 255, 0).astype(np.uint8), "L"))
    return out
