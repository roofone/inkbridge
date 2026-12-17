"""Clean a page while keeping its layout (ADR 0013).

The owner's pen strokes are grouped into word-sized clusters. Claude, shown the page with the
clusters boxed and numbered, sorts them into items: a line of text (with its words), a drawing
(arrows, lines, boxes, sketches) or the clean-up mark. A cluster that mixes words and a drawing
gets a second look, stroke by stroke. Then:

- each text line is written in the handwriting font where it was written: same left edge, same
  band, same slope when it is turned 6 degrees or more (else level, sitting on the nearest
  ruled line), the page's usual size unless it was written clearly bigger or smaller, and
  never wider than the original, so nothing runs into its neighbours;
- drawings stay exactly as drawn (the original strokes are kept);
- the circled-c mark is dropped, but only when it sits in the bottom-right corner.

Anything Claude leaves out stays as drawn, so ink is never lost by a bad answer.
"""

from __future__ import annotations

import io
import math
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from inkbridge.adapters.supernote.strokes import PAGE_H, PAGE_W, Stroke, render
from inkbridge.rendering.handstrokes import ink_to_strokes

TURNED = 6.0  # degrees; a line tilted less than this is written level
SIZE_BAND = (0.6, 1.5)  # sizes within this share of the page's usual size use the usual size
MIN_SHRINK = 0.7  # a line shrinks to fit its original width, but not below this share


class LayoutError(ValueError):
    """The page's layout couldn't be read."""


class Labeller(Protocol):
    def label(self, image_png: bytes, transcript: str) -> list[dict]:
        """Items for the numbered boxes on the image (see `ITEM_PROMPT` in ai/layout.py)."""

    def drawn(self, image_png: bytes) -> list[int]:
        """Numbers of the boxed strokes that belong to a drawing, not to letters."""


@dataclass
class Item:
    kind: str  # text | drawing | mark
    strokes: list[int]  # indexes into the page's drawn strokes
    text: str = ""
    drawn: list[int] = field(default_factory=list)  # strokes of a text item that are drawing


# --- grouping ---------------------------------------------------------------------------
def stroke_box(s: Stroke) -> tuple[float, float, float, float]:
    xs = [x for r in s.rings for x, _ in r]
    ys = [y for r in s.rings for _, y in r]
    return min(xs), min(ys), max(xs), max(ys)


def group(strokes: list[Stroke], gap: float = 16) -> list[list[int]]:
    """Clusters of strokes that touch or nearly touch side by side on the same line (letters
    of a word), ordered top to bottom, left to right."""
    boxes = [stroke_box(s) for s in strokes]
    parent = list(range(len(strokes)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i, a in enumerate(boxes):
        for j in range(i + 1, len(boxes)):
            b = boxes[j]
            overlap = min(a[3], b[3]) - max(a[1], b[1])
            shorter = max(12.0, min(a[3] - a[1], b[3] - b[1]))
            if a[0] - gap <= b[2] and b[0] - gap <= a[2] and overlap >= 0.35 * shorter:
                parent[find(i)] = find(j)
    found: dict[int, list[int]] = {}
    for i in range(len(strokes)):
        found.setdefault(find(i), []).append(i)

    def key(g):
        x0 = min(boxes[i][0] for i in g)
        y0 = min(boxes[i][1] for i in g)
        return (round(y0 / 60), x0)

    return sorted(found.values(), key=key)


def box_of(boxes, idx) -> tuple[float, float, float, float]:
    return (min(boxes[i][0] for i in idx), min(boxes[i][1] for i in idx),
            max(boxes[i][2] for i in idx), max(boxes[i][3] for i in idx))


def _label_font(size: int):
    try:
        return ImageFont.truetype("DejaVuSans-Bold.ttf", size)
    except OSError:
        return ImageFont.load_default(size)


def numbered(scan: Image.Image, boxes, crop=None, scale: float = 1.0) -> bytes:
    """The page (or a crop of it) with each box drawn and numbered, as PNG."""
    img = scan.convert("RGB")
    ox = oy = 0
    if crop:
        img = img.crop(crop)
        ox, oy = crop[0], crop[1]
    if scale != 1.0:
        img = img.resize((round(img.width * scale), round(img.height * scale)))
    d = ImageDraw.Draw(img)
    f = _label_font(round(28 * max(1.0, scale / 1.5)))
    for k, b in enumerate(boxes):
        r = [(b[0] - ox) * scale, (b[1] - oy) * scale, (b[2] - ox) * scale, (b[3] - oy) * scale]
        d.rectangle(r, outline=(220, 0, 0), width=3)
        d.text((r[0], r[1] - 32), str(k), fill=(0, 0, 220), font=f)
    if not crop:
        img = img.resize((960, 1280))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def read_layout(strokes: list[Stroke], scan: Image.Image, transcript: str,
                labeller: Labeller) -> list[Item]:
    """Ask Claude what each cluster is; return items covering every stroke once."""
    boxes = [stroke_box(s) for s in strokes]
    clusters = group(strokes)
    cboxes = [box_of(boxes, c) for c in clusters]
    raw = labeller.label(numbered(scan, cboxes), transcript)
    if not isinstance(raw, list):
        raise LayoutError("layout reply is not a list")

    used: set[int] = set()
    items: list[Item] = []
    for it in raw:
        if not isinstance(it, dict):
            continue
        kind = it.get("kind")
        ids = [c for c in it.get("ids", []) if isinstance(c, int) and 0 <= c < len(clusters)
               and c not in used]
        if not ids or kind not in ("text", "drawing", "mark"):
            continue
        text = str(it.get("text") or "").strip()
        if kind == "text" and not text:
            kind = "drawing"
        if kind == "mark" and not _in_corner(box_of(cboxes, ids)):
            kind = "drawing"  # only the corner mark may be removed
        used.update(ids)
        for part in (_split_rows(ids, text, cboxes) if kind == "text" else [(ids, text)]):
            p_ids, p_text = part
            item = Item(kind, [i for c in p_ids for i in clusters[c]], p_text)
            if kind == "text":
                for c in (m for m in it.get("mixed", []) if m in p_ids):
                    item.drawn += _drawn_in(clusters[c], boxes, scan, labeller)
            items.append(item)
    left = [i for c in range(len(clusters)) if c not in used for i in clusters[c]]
    if left:
        items.append(Item("drawing", left))  # unread ink stays as drawn
    return items


def _in_corner(b) -> bool:
    return b[0] > PAGE_W * 0.6 and b[1] > PAGE_H * 0.75


def _split_rows(ids, text, cboxes):
    """One item per physical line: a text item spanning lines is split, its words shared out
    by the lines' widths."""
    rows: list[list[int]] = []
    for c in sorted(ids, key=lambda c: (cboxes[c][1] + cboxes[c][3]) / 2):
        mid = (cboxes[c][1] + cboxes[c][3]) / 2
        if rows:
            last = rows[-1]
            centre = float(np.mean([(cboxes[k][1] + cboxes[k][3]) / 2 for k in last]))
            height = float(np.median([cboxes[k][3] - cboxes[k][1] for k in last]))
            if abs(mid - centre) < 0.6 * max(40.0, height):
                last.append(c)
                continue
        rows.append([c])
    if len(rows) == 1:
        return [(ids, text)]
    words = text.split()
    widths = [sum(cboxes[c][2] - cboxes[c][0] for c in r) for r in rows]
    total = sum(widths) or 1
    out, start = [], 0
    for k, (r, w) in enumerate(zip(rows, widths, strict=True)):
        n = len(words) - start if k == len(rows) - 1 else max(1, round(len(words) * w / total))
        part = " ".join(words[start : start + n])
        start += n
        out.append((r, part))
    return [(r, t) for r, t in out if t] or [(ids, text)]


def _drawn_in(idx, boxes, scan, labeller) -> list[int]:
    b = box_of(boxes, idx)
    pad = 40
    crop = (max(0, int(b[0]) - pad), max(0, int(b[1]) - pad),
            min(PAGE_W, int(b[2]) + pad), min(PAGE_H, int(b[3]) + pad))
    png = numbered(scan, [boxes[i] for i in idx], crop=crop, scale=2.0)
    picked = labeller.drawn(png)
    return [idx[n] for n in picked if isinstance(n, int) and 0 <= n < len(idx)]


# --- writing ----------------------------------------------------------------------------
def ruled_lines(scan: Image.Image) -> list[int]:
    """Rows of the page template's ruled lines: rows dark across nearly the whole width."""
    g = np.array(scan.convert("L"))
    dark = (g[:, PAGE_W // 5 : PAGE_W - PAGE_W // 16] < 200).mean(axis=1) > 0.9
    rows: list[int] = []
    for y in np.nonzero(dark)[0].tolist():
        if not rows or y - rows[-1] > 3:
            rows.append(y)
    return rows


def _slope(mask: np.ndarray) -> float:
    """Slope of the writing in degrees: a line through each column's ink centre."""
    ys, xs = np.nonzero(mask)
    if xs.max() - xs.min() < 120:
        return 0.0
    cols: dict[int, list[int]] = {}
    for x, y in zip((xs // 8).tolist(), ys.tolist(), strict=True):
        cols.setdefault(x, []).append(y)
    cx = np.array([k * 8 for k in cols], float)
    cy = np.array([np.mean(v) for v in cols.values()])
    return math.degrees(math.atan(np.polyfit(cx, cy, 1)[0]))


def _measure(mask: np.ndarray, angle: float):
    """(left, right along the line, body band top, bottom across it) of the ink."""
    ys, xs = np.nonzero(mask)
    t = math.radians(angle)
    along = xs * math.cos(t) + ys * math.sin(t)
    across = -xs * math.sin(t) + ys * math.cos(t)
    return (float(along.min()), float(along.max()),
            float(np.percentile(across, 25)), float(np.percentile(across, 85)))


class _Fonts:
    def __init__(self, font_bytes: bytes):
        self.data = font_bytes
        self.cache: dict[int, ImageFont.FreeTypeFont] = {}

    def text(self, text: str, size: int) -> Image.Image:
        f = self.cache.get(size) or self.cache.setdefault(
            size, ImageFont.truetype(io.BytesIO(self.data), size))
        im = Image.new("L", (round(f.getlength(text)) + 2 * size, 3 * size), 0)
        ImageDraw.Draw(im).text((size, size), text, font=f, fill=255)
        return im


def relayout(strokes: list[Stroke], items: list[Item], font_bytes: bytes,
             scan: Image.Image) -> tuple[list[Stroke], Image.Image]:
    """New strokes for the page and the page as they draw it."""
    fonts = _Fonts(font_bytes)
    rules = ruled_lines(scan)
    keep: list[Stroke] = []
    plan = []
    for it in items:
        if it.kind == "drawing":
            keep += [strokes[i] for i in it.strokes]
            continue
        if it.kind != "text":
            continue
        keep += [strokes[i] for i in it.drawn]
        letters = [i for i in it.strokes if i not in set(it.drawn)]
        if not letters:
            continue
        mask = np.array(render([strokes[i] for i in letters])) < 128
        angle = _slope(mask)
        if abs(angle) < TURNED:
            angle = 0.0
        left, right, lo, hi = _measure(mask, angle)
        ref = np.array(fonts.text(it.text, 100)) > 127
        _, _, rlo, rhi = _measure(ref, 0.0)
        plan.append((it, angle, left, right, lo, hi, 100 * (hi - lo) / max(1.0, rhi - rlo)))
    if not plan and not keep:
        return [], Image.new("L", (PAGE_W, PAGE_H), 255)

    canvas = Image.new("L", (PAGE_W, PAGE_H), 0)
    usual = float(np.median([p[6] for p in plan])) if plan else 0.0
    for it, angle, left, right, lo, hi, size in plan:
        if SIZE_BAND[0] * usual <= size <= SIZE_BAND[1] * usual:
            size = usual
        floor = min(size, MIN_SHRINK * usual)
        while True:  # never wider than the original line
            im = fonts.text(it.text, max(12, round(size)))
            a = np.array(im) > 127
            tl, tr, tlo, thi = _measure(a, 0.0)
            if tr - tl <= (right - left) * 1.08 or size * 0.94 < floor:
                break
            size *= 0.94
        centre = (lo + hi) / 2
        if angle == 0.0 and rules:  # sit on a ruled line when close to one
            near = min(rules, key=lambda y: abs(y - hi))
            if abs(near - hi) < 30:
                centre += (near - 8) - hi
        sx, sy = tl, (tlo + thi) / 2
        turned = im.rotate(-angle, resample=Image.BICUBIC, center=(sx, sy))
        t = math.radians(angle)
        x = left * math.cos(t) - centre * math.sin(t)
        y = left * math.sin(t) + centre * math.cos(t)
        canvas.paste(255, (round(x - sx), round(y - sy)), turned.point(lambda v: 255 if v > 127 else 0))

    first = max((s.seq for s in keep), default=0) + 1
    made, _ = ink_to_strokes(np.array(canvas) > 127, first_seq=first)
    final = made + keep
    return final, render(final)
