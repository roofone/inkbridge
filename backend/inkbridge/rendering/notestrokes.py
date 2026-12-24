"""Claude's notes set in the owner's handwriting font, in the empty part of a page (ADR 0018)."""

from __future__ import annotations

import io
import re
import unicodedata

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from inkbridge.adapters.supernote.strokes import PAGE_H, PAGE_W, Stroke
from inkbridge.rendering.handstrokes import _has, draw_text, ink_to_strokes, text_length
from inkbridge.rendering.relayout import margin_line, ruled_lines, writing_rules

TITLE = "Claude's notes"
MORE = "(more in Notion)"
LEFT, RIGHT = 130, PAGE_W - 110
NARROW = 800  # a row with less room than this isn't written on
GAP = 40  # kept clear between a note and the owner's ink
STEP = 106  # row height on a page without ruled lines
# (font size as a share of the row height, rows per ruled line), the first that fits
SIZES = ((0.58, 1), (0.88, 2), (0.76, 2))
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
        hang = text_length("- ", font) if line.startswith("- ") else 0
        while words:
            if at >= len(rows):
                return out, done
            base, right = rows[at]
            left = start + (0 if first else round(hang))
            taken = 1
            while taken < len(words) and left + text_length(
                    " ".join(words[:taken + 1]), font) <= right:
                taken += 1
            piece.append((" ".join(words[:taken]), left, base))
            words, first, at = words[taken:], False, at + 1
        out += piece
    return out, len(lines)


def notes_to_strokes(notes, font_bytes: bytes, scan: Image.Image, ink: Image.Image
                     ) -> tuple[list[Stroke], int]:
    """Strokes writing the notes on the page's free rows, under a heading with a line above it,
    and how many of the notes they hold (0: the page has no room). `scan` is the page with its
    ruled lines, `ink` only what is written on it."""
    rules, step = writing_rules(ruled_lines(scan))
    if not rules:
        rules, step = list(range(2 * STEP, PAGE_H - STEP // 2, STEP)), float(STEP)
    margin = margin_line(scan)
    start = LEFT if margin is None else margin + 28
    dark = np.array(ink.convert("L")) < 128
    best: tuple[int, list, object, float] = (0, [], None, step)
    for share, per_rule in SIZES:
        pitch = step / per_rule
        bases = [round(r - pitch * k) for r in rules for k in reversed(range(per_rule))]
        font = ImageFont.truetype(io.BytesIO(font_bytes), round(share * pitch))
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
    page = Image.new("L", (PAGE_W, PAGE_H), 0)
    draw = ImageDraw.Draw(page)
    ascent = font.getmetrics()[0]
    pen = max(3, round(font.size / 16))
    top = pieces[0][2] - round(0.95 * pitch)
    draw.line((start, top, start + 420, top), fill=255, width=pen)
    for text, left, base in pieces:
        draw_text(draw, (left, base - round(0.08 * pitch) - ascent), text, font)
    strokes, _ = ink_to_strokes(np.array(page) > 127)
    return strokes, count
