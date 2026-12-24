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
import itertools
import math
import re
from dataclasses import dataclass, field
from typing import Protocol

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from inkbridge.adapters.supernote.strokes import PAGE_H, PAGE_W, Stroke, render
from inkbridge.models import drop_unsure, words_with_marks
from inkbridge.rendering.handstrokes import draw_text, ink_to_strokes, pen_width, text_length

TURNED = 6.0  # degrees; a line tilted less than this is written level
DRIFT = 30.0  # degrees; tidy writes a line Claude reads as level, sloping less, level
SHORT = 3.0  # a line less than this many times as long as it is tall is written level
#             unless Claude says it is turned: one short word gives no reliable slope
BOX = 0.55  # checkbox side, times the page's usual text size
BOLD = 1.8  # heading pen width, times the text's
SIZE_BAND = (0.6, 1.5)  # sizes within this share of the page's usual size use the usual size
TIDY_BIG = 1.8  # tidy writes everything at the usual size unless this much bigger
RULE_SIZE = 1.0  # tidy: font size at most this share of the rule pitch (fits one line)
WIDE_SIZE = 0.6  # two-rule lines: font size as a share of the (doubled) rule pitch
TIDY_ROOM = 1.5  # tidy lets a line grow to this share of its written width before shrinking it
BIG = 1.3  # a line written clearly bigger is drawn at most this much bigger than usual
MIN_SHRINK = 0.7  # a line shrinks to fit its original width, but not below this share


class LayoutError(ValueError):
    """The page's layout couldn't be read."""


class Labeller(Protocol):
    def label(self, image_png: bytes, transcript: str) -> list[dict]:
        """Items for the numbered boxes on the image (see `ITEM_PROMPT` in ai/layout.py)."""

    def drawn(self, image_png: bytes) -> list[int]:
        """Numbers of the boxed strokes that belong to a drawing, not to letters."""

    # Optional: proofread(lines) -> the same lines with spelling and slips fixed.


@dataclass
class Item:
    kind: str  # text | drawing | mark
    strokes: list[int]  # indexes into the page's drawn strokes
    text: str = ""
    drawn: list[int] = field(default_factory=list)  # strokes of a text item that are drawing
    box: list[int] = field(default_factory=list)  # its checkbox strokes: an action item
    angle: float = 0.0  # Claude's reading of how far the line is turned, degrees clockwise


# --- grouping ---------------------------------------------------------------------------
def stroke_box(s: Stroke) -> tuple[float, float, float, float]:
    xs = [x for r in s.rings for x, _ in r]
    ys = [y for r in s.rings for _, y in r]
    return min(xs), min(ys), max(xs), max(ys)


def group(strokes: list[Stroke], gap: float = 16, rules: list[int] | None = None) -> list[list[int]]:
    """Clusters of strokes that touch or nearly touch side by side on the same line (letters
    of a word), ordered top to bottom, left to right. With ruled lines, strokes whose middles
    sit in different rows never join (a descender doesn't pull in the line below)."""
    boxes = [stroke_box(s) for s in strokes]
    import bisect

    row = [bisect.bisect_left(rules, (b[1] + b[3]) / 2) if rules else 0 for b in boxes]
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
            if row[i] != row[j]:
                continue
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
    clusters = group(strokes, rules=ruled_lines(scan))
    cboxes = [box_of(boxes, c) for c in clusters]
    raw = labeller.label(numbered(scan, cboxes), transcript)
    if not isinstance(raw, list):
        raise LayoutError("layout reply is not a list")

    # checkboxes belong to their text line (an action), not to a drawing
    boxed: dict[int, int] = {}
    for n, it in enumerate(raw):
        c = it.get("checkbox") if isinstance(it, dict) else None
        if isinstance(c, int) and 0 <= c < len(clusters) and it.get("kind") == "text":
            boxed.setdefault(c, n)

    used: set[int] = set(boxed)
    items: list[Item] = []
    for n, it in enumerate(raw):
        if not isinstance(it, dict):
            continue
        kind = it.get("kind")
        ids = [c for c in it.get("ids") or [] if isinstance(c, int) and 0 <= c < len(clusters)
               and c not in used]
        if not ids or kind not in ("text", "drawing", "mark"):
            continue
        text = str(it.get("text") or "").strip()
        if kind == "text" and not text:
            kind = "drawing"
        if kind == "mark" and not _in_corner(box_of(cboxes, ids)):
            kind = "drawing"  # only the corner mark may be removed
        used.update(ids)
        try:
            angle = float(it.get("angle") or 0.0)
        except (TypeError, ValueError):
            angle = 0.0
        level = abs(angle) < 20
        parts = _split_rows(ids, text, cboxes) if kind == "text" and level else [(ids, text)]
        for k, (p_ids, p_text) in enumerate(parts):
            item = Item(kind, [i for c in p_ids for i in clusters[c]], p_text,
                        angle=angle if kind == "text" else 0.0)
            if kind == "text":
                for c in (m for m in it.get("mixed") or [] if m in p_ids):
                    item.drawn += _drawn_in(clusters[c], boxes, scan, labeller)
                if k == 0:
                    item.box = [i for c, owner in boxed.items() if owner == n for i in clusters[c]]
            items.append(item)
    for c in boxed:  # a checkbox whose line was dropped stays as drawn
        if not any(it.box and set(clusters[c]) <= set(it.box) for it in items):
            items.append(Item("drawing", list(clusters[c])))
    proofread = getattr(labeller, "proofread", None)
    texts = [it for it in items if it.kind == "text"]
    if proofread and texts:  # spelling and slips of the pen, line by line
        for it, fixed in zip(texts, proofread([it.text for it in texts]), strict=False):
            if isinstance(fixed, str) and (m := _LIST_MARK.match(it.text.strip())) \
                    and not _LIST_MARK.match(fixed.strip()):
                fixed = m.group(0) + fixed.strip()  # proofreading never drops "1." or "-"
            if isinstance(fixed, str) and fixed.strip() and fixed.lower() != it.text.lower():
                it.text = fixed  # a change of capitals alone is the writer's choice
    _numbers_back(texts, transcript)
    placed = {i for it in items for i in it.strokes + it.box}
    left = [i for i in range(len(strokes)) if i not in placed]
    if left:
        items.append(Item("drawing", left))  # unread ink stays as drawn
    return items


def _numbers_back(texts: list[Item], transcript: str) -> None:
    """A line the transcript numbers ("2. Undo on cleaned version") keeps its number when the
    layout reading left it out."""
    numbered = {}
    for line in transcript.splitlines():
        m = re.match(r"^\s*(?:[-*]\s+)?(\d{1,2}[.)])\s+(.+)$", line)
        if m:
            numbered.setdefault(_plain(m.group(2)), m.group(1))
    for it in texts:
        mine = _plain(it.text)
        mark = numbered.get(mine) or next(  # the first line of a numbered point that wraps
            (m for rest, m in numbered.items() if len(mine) >= 8 and rest.startswith(mine + " ")),
            None)
        if mark and not re.match(r"^\s*\d{1,2}[.),]", it.text):
            it.text = f"{mark} {it.text.strip()}"


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s&]", "", text.lower()).split())


def _in_corner(b) -> bool:
    return b[0] > PAGE_W * 0.6 and b[1] > PAGE_H * 0.75


def _split_rows(ids, text, cboxes):
    """One item per physical line: a text item spanning lines is split, its words shared out
    by the lines' widths. Groups whose heights overlap are on the same line. No ink is lost:
    a line left without words joins the line above it."""
    rows: list[list[int]] = []
    spans: list[list[float]] = []
    tall = float(np.median([cboxes[c][3] - cboxes[c][1] for c in ids]))
    big = [c for c in ids if cboxes[c][3] - cboxes[c][1] >= 0.35 * tall]
    for c in sorted(big, key=lambda c: (cboxes[c][1] + cboxes[c][3]) / 2):
        top, bottom = cboxes[c][1], cboxes[c][3]
        shared = min(bottom, spans[-1][1]) - max(top, spans[-1][0]) if spans else 0.0
        if spans and shared >= 0.35 * min(bottom - top, tall):  # not just a descender
            rows[-1].append(c)
            spans[-1] = [min(spans[-1][0], top), max(spans[-1][1], bottom)]
        else:
            rows.append([c])
            spans.append([top, bottom])
    for c in ids:  # dots, commas and accents join the line nearest them, never make one
        if c not in big:
            mid = (cboxes[c][1] + cboxes[c][3]) / 2
            k = min(range(len(rows)), key=lambda k: max(spans[k][0] - mid, mid - spans[k][1], 0))
            rows[k].append(c)
    if len(rows) <= 1:
        return [(ids, text)]
    lefts = [min(cboxes[c][0] for c in r) for r in rows]
    rights = [max(cboxes[c][2] for c in r) for r in rows]
    if all(lefts[k] >= rights[k - 1] - 0.5 * tall for k in range(1, len(rows))):
        return [(ids, text)]  # one line written sloping down the page, word by word
    words = words_with_marks(text)
    widths = [sum(cboxes[c][2] - cboxes[c][0] for c in r) for r in rows]
    counts = [sum(1 for c in r if c in big) for r in rows]
    if abs(sum(counts) - len(words)) <= max(2, len(words) // 4):
        widths = counts  # about one group per word: share the words out by groups
    total = sum(widths) or 1
    out: list[tuple[list[int], str]] = []
    start = 0
    for k, (r, w) in enumerate(zip(rows, widths, strict=True)):
        n = len(words) - start if k == len(rows) - 1 else max(1, round(len(words) * w / total))
        part = " ".join(words[start : start + n])
        start += n
        if part or not out:
            out.append((list(r), part))
        else:
            out[-1][0].extend(r)
    if not out[0][1]:  # the first line got no words: give its ink to the next line
        first = out.pop(0)
        if not out:
            return [(ids, text)]
        out[0] = (first[0] + out[0][0], out[0][1])
    return out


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


def writing_rules(rules: list[int]) -> tuple[list[int], float]:
    """The evenly spaced ruled lines that writing sits on, and their spacing. The first line
    of the run is left out: writing sits on a line with a ruled line above it (a header
    bar or the top line is not a baseline)."""
    if len(rules) < 3:
        return [], 0.0
    gaps = np.diff(rules)
    step = float(np.median(gaps))
    run = [i for i in range(1, len(rules)) if abs(gaps[i - 1] - step) <= 0.1 * step]
    return [rules[i] for i in run], step


def every_other(rules: list[int], step: float, every: int = 1) -> tuple[list[int], float]:
    """Every `every`-th writing rule, as if the page were ruled that much wider."""
    if every <= 1 or not rules:
        return rules, step
    return rules[::every], step * every


def _letters(text: str) -> int:
    """How many letters the writer wrote: a " [?]" is InkBridge's own."""
    return len(drop_unsure(text).replace(" ", ""))


def _short_readings(plan) -> list[dict]:
    """Lines whose ink holds clearly more letters than their text: Claude left words out
    (a list number, a word it skipped). Measured in inked columns, so gaps between words
    don't count."""
    sized = [p["inked"] / n for p in plan
             if (n := _letters(p["it"].text)) >= 4 and p["angle"] == 0.0]
    if len(sized) < 3:
        return []
    per = float(np.median(sized))
    out = []
    for p in plan:
        n = _letters(p["it"].text)
        want = max(1, n) * per
        if p["inked"] - want >= 2.0 * per and p["inked"] >= 1.35 * want:
            out.append(p)
    return out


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


def _angle(mask: np.ndarray, hint: float) -> float:
    """How far the line is turned. Near level: the slope of the writing. Turned (Claude's
    hint of 20 degrees or more): the ink's long axis, taken in the hint's direction; the hint
    itself when the ink is too short to tell (one short word)."""
    if abs(hint) < 20:
        return _slope(mask)
    ys, xs = np.nonzero(mask)
    pts = np.stack([xs, ys], 1).astype(float)
    pts -= pts.mean(0)
    vals, vecs = np.linalg.eigh(np.cov(pts.T))
    if vals[1] < 2.0 * max(vals[0], 1.0):
        return hint
    v = vecs[:, 1]
    a = math.degrees(math.atan2(v[1], v[0]))
    candidates = [a, a + 180, a - 180, a - 360, a + 360]
    best = min(candidates, key=lambda c: abs(c - hint))
    return best if abs(best - hint) <= 30 else hint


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

    def font(self, size: int) -> ImageFont.FreeTypeFont:
        return self.cache.get(size) or self.cache.setdefault(
            size, ImageFont.truetype(io.BytesIO(self.data), size))

    def text(self, text: str, size: int) -> Image.Image:
        f = self.font(size)
        im = Image.new("L", (round(text_length(text, f)) + 2 * size, 3 * size), 0)
        draw_text(ImageDraw.Draw(im), (size, size), text, f)
        return im


@dataclass
class _Line:
    """A text line ready to draw: the turned text image and where its anchor goes."""
    item: Item | None
    image: Image.Image
    anchor: tuple[float, float]  # point of the image placed at `at`
    at: list  # [x, y] on the page
    angle: float
    left: float
    base: float  # band bottom (where it sits), level lines only
    drawn: list[Stroke] = field(default_factory=list)  # its arrows
    box: list[Stroke] = field(default_factory=list)  # its checkbox, as written
    bold: bool = False
    under: float | None = None  # underlined: how far below the base the line goes
    remake: object = None  # scale -> (image, anchor, at): the line redrawn smaller

    def ink_box(self):
        ys, xs = np.nonzero(np.array(self.image) > 127)
        if not len(xs):
            return None
        dx, dy = self.at[0] - self.anchor[0], self.at[1] - self.anchor[1]
        return (xs.min() + dx, ys.min() + dy, xs.max() + dx, ys.max() + dy)

    def shrink(self, scale: float) -> None:
        image, anchor, at = self.remake(scale)
        # keep every shift made since it was first drawn
        moved = (self.at[0] - self._at0[0], self.at[1] - self._at0[1])
        self.image, self.anchor = image, anchor
        self._at0 = list(at)
        self.at = [at[0] + moved[0], at[1] + moved[1]]

    def text_span(self):
        """(left, right) of the drawn words alone."""
        xs = np.nonzero((np.array(self.image) > 127).any(axis=0))[0]
        dx = self.at[0] - self.anchor[0]
        return (xs.min() + dx, xs.max() + dx) if len(xs) else None

    def bbox(self):
        ys, xs = np.nonzero(np.array(self.image) > 127)
        dx, dy = self.at[0] - self.anchor[0], self.at[1] - self.anchor[1]
        boxes = [(xs.min() + dx, ys.min() + dy, xs.max() + dx, ys.max() + dy)] if len(xs) else []
        boxes += [stroke_box(s) for s in self.drawn + self.box]
        if self.under is not None and len(xs):
            boxes.append((xs.min() + dx, self.base, xs.max() + dx, self.base + self.under + 4))
        return (min(b[0] for b in boxes), min(b[1] for b in boxes),
                max(b[2] for b in boxes), max(b[3] for b in boxes))

    def shift(self, dx: float, dy: float) -> None:
        self.at = [self.at[0] + dx, self.at[1] + dy]
        self.base += dy
        self.left += dx
        self.drawn = [s.moved(dx, dy) for s in self.drawn]
        self.box = [s.moved(dx, dy) for s in self.box]


def _text_line(fonts, text, size, angle, left, centre, max_width=None, floor=None):
    # never wider than the original line (down to `floor`), and never off the page
    room = (PAGE_W - 80 - left) if angle == 0.0 else None
    while True:
        im = fonts.text(text, max(12, round(size)))
        a = np.array(im) > 127
        tl, tr, tlo, thi = _measure(a, 0.0)
        fits = max_width is None or tr - tl <= max_width * 1.08 or size * 0.94 < floor
        on_page = room is None or tr - tl <= room or size < 16
        if fits and on_page:
            break
        size *= 0.94
    sx, sy = tl, (tlo + thi) / 2
    t = math.radians(angle)
    turned = im
    if angle:  # turn clockwise around the image centre, keeping it all; follow the anchor
        turned = im.rotate(-angle, resample=Image.BICUBIC, expand=True)
        cx, cy = im.width / 2, im.height / 2
        dx, dy = sx - cx, sy - cy
        sx = dx * math.cos(t) - dy * math.sin(t) + turned.width / 2
        sy = dx * math.sin(t) + dy * math.cos(t) + turned.height / 2
    at = [left * math.cos(t) - centre * math.sin(t), left * math.sin(t) + centre * math.cos(t)]
    return turned, (sx, sy), at, (thi - tlo) / 2


def relayout(strokes: list[Stroke], items: list[Item], font_bytes: bytes,
             scan: Image.Image, tidy: bool = True, line_rules: int = 1,
             placed: list | None = None) -> tuple[list[Stroke], Image.Image]:
    """New strokes for the page and the page as they draw it.

    With `tidy`, the page is also tidied: level lines that start nearly together start
    together, two lines on one ruled line are spread out, big blank gaps are closed (blocks
    move up by whole ruled lines), and checkbox lines are gathered under an "Actions" heading
    at the foot of the page. `line_rules` 2 writes each line over two ruled lines (bigger).
    A line whose ink holds clearly more letters than its text (words were left out of the
    reading) stays as written. `placed`, when given, gets (item, new box) for each line."""
    fonts = _Fonts(font_bytes)
    rules, step = every_other(*writing_rules(ruled_lines(scan)), line_rules)
    drawings: list[list[Stroke]] = []
    plan = []
    for it in items:
        if it.kind == "drawing":
            drawings.append([strokes[i] for i in it.strokes])
            continue
        if it.kind != "text":
            continue
        letters = [i for i in it.strokes if i not in set(it.drawn)]
        extra = [strokes[i] for i in it.drawn if i not in set(it.box)]
        box = [strokes[i] for i in it.box]
        if not letters:
            drawings.append(extra + box)
            continue
        mask = np.array(render([strokes[i] for i in letters])) < 128
        angle = _angle(mask, it.angle)
        # level when barely sloped; also when Claude reads it as level and it is one short
        # word, or (tidy) a line that only drifts down the page as it was written
        if abs(angle) < TURNED or (abs(it.angle) < TURNED and (
                _short(mask, angle) or (tidy and abs(angle) < DRIFT))):
            angle = 0.0
        left, right, lo, hi = _measure(mask, angle)
        ref = np.array(fonts.text(it.text, 100)) > 127
        _, _, rlo, rhi = _measure(ref, 0.0)
        plan.append({"it": it, "angle": angle, "left": left, "right": right, "lo": lo,
                     "inked": int(mask.any(axis=0).sum()), "letters": letters,
                     "hi": hi, "size": 100 * (hi - lo) / max(1.0, rhi - rlo), "band": rhi - rlo,
                     "extra": extra,
                     "box": box})
    for p in _short_readings(plan):  # keep it as written rather than lose words
        plan.remove(p)
        drawings.append([strokes[i] for i in p["letters"]] + p["extra"] + p["box"])
    if not plan and not drawings:
        return [], Image.new("L", (PAGE_W, PAGE_H), 255)

    usual = written = float(np.median([p["size"] for p in plan])) if plan else 0.0
    if tidy and rules and plan:  # tidy: a line fits between two ruled lines
        usual = min(usual, RULE_SIZE * step)
        if line_rules > 1:  # written over two ruled lines: bigger, like most handwriting
            usual = WIDE_SIZE * step
    _find_underlines(plan, drawings)
    if tidy:
        level = [p for p in plan if p["angle"] == 0.0]
        _sentence_lefts(level)
        _even_lefts(level)
        _to_margin(level, margin_line(scan))
        f = fonts.font(max(1, round(usual)))
        _hang_lefts(level, lambda mark: text_length(mark, f))
    lines: list[_Line] = []
    for p in plan:
        # the page's usual size, unless written clearly bigger (smaller is usually a misread)
        size = min(p["size"], BIG * usual) if p["size"] > SIZE_BAND[1] * usual else usual
        if tidy:  # one size for all but clearly bigger writing (a title)
            size = BIG * usual if p["size"] > TIDY_BIG * written else usual
        centre, base = (p["lo"] + p["hi"]) / 2, p["hi"]
        if p["angle"] == 0.0 and rules:  # sit on a ruled line when close to one
            near = min(rules, key=lambda y: abs(y - p["hi"]))
            if abs(near - p["hi"]) < 0.35 * step or tidy:  # tidy: every level line
                centre += (near - 8) - p["hi"]
                base = near - 8
                if tidy:  # the redrawn body sits on the rule, whatever its new size
                    centre = base - p["band"] * size / 200
        # a " [?]" wasn't in the written line: it gets room of its own
        plain = drop_unsure(p["it"].text)
        f = fonts.font(100)
        grown = text_length(p["it"].text, f) / max(1.0, text_length(plain, f)) if plain else 1.0

        def remake(scale, p=p, size=size, centre=centre, grown=grown):
            image, anchor, at, _ = _text_line(fonts, p["it"].text, size * scale, p["angle"],
                                              p["left"], centre,
                                              (p["right"] - p["left"]) * grown
                                              * (TIDY_ROOM if tidy else 1.0),
                                              min(size, MIN_SHRINK * usual) * scale)
            return image, anchor, at

        image, anchor, at = remake(1.0)
        ln = _Line(p["it"], image, anchor, at, p["angle"], p["left"], base, p["extra"],
                   p["box"], under=p.get("under"), remake=remake)
        ln._at0 = list(at)
        lines.append(ln)
    for d in drawings:
        if d:
            lines.append(_Line(None, Image.new("L", (1, 1), 0), (0, 0), [0, 0], 0.0, 0.0, 0.0, d))

    if tidy and rules:
        _one_per_rule(lines, step)
        actions = [ln for ln in lines if ln.item is not None and ln.item.box]
        rest = [ln for ln in lines if ln not in actions]
        _close_gaps([ln for ln in rest if ln.angle == 0.0], rules, step)  # turned text stays
        heading = _gather_actions(actions, rest, rules, step, fonts, usual)
        if heading is not None:
            lines.append(heading)

    _keep_on_page(lines)
    _no_overlaps(lines)
    if placed is not None:
        for ln in lines:
            if ln.item is not None and ln.item.kind == "text" and ln.image.size != (1, 1):
                x0 = ln.at[0] - ln.anchor[0]
                y0 = ln.at[1] - ln.anchor[1]
                b = ln.image.point(lambda v: 255 if v > 127 else 0).getbbox()
                if b:
                    placed.append((ln.item, (x0 + b[0], y0 + b[1], x0 + b[2], y0 + b[3])))
    canvas = Image.new("L", (PAGE_W, PAGE_H), 0)
    bold = Image.new("L", (PAGE_W, PAGE_H), 0)
    keep: list[Stroke] = []
    for ln in lines:
        keep += ln.drawn
        if ln.item is None and ln.image.size == (1, 1):
            continue
        pos = (round(ln.at[0] - ln.anchor[0]), round(ln.at[1] - ln.anchor[1]))
        (bold if ln.bold else canvas).paste(255, pos, ln.image.point(lambda v: 255 if v > 127 else 0))
    ink = np.array(canvas) > 127
    width = pen_width(ink) if ink.any() else 4
    keep += _checkboxes(lines, canvas, usual, width)
    _underlines(lines, canvas, width)
    keep = [s for s in keep if _on_page(s)]
    first = max((s.seq for s in keep), default=0) + 1
    made, _ = ink_to_strokes(np.array(canvas) > 127, first_seq=first, width=width)
    heavy, _ = ink_to_strokes(np.array(bold) > 127, first_seq=first + len(made),
                              width=round(width * BOLD))
    final = made + heavy + keep
    return final, render(final)


def _find_underlines(plan, drawings) -> None:
    """Flat lines drawn just under a level line's words are its underline: they are taken out
    of the drawings and redrawn straight under the new words (`_underlines`)."""
    level = [p for p in plan if p["angle"] == 0.0]
    for group in [*drawings, *(p["extra"] for p in plan)]:
        for s in list(group):
            x0, y0, x1, y1 = stroke_box(s)
            w = x1 - x0
            if w < 60 or (y1 - y0) > max(0.2 * w, 12):
                continue
            best = None
            for p in level:
                band = p["hi"] - p["lo"]
                span = p["right"] - p["left"]
                over = min(x1, p["right"]) - max(x0, p["left"])
                mid = (y0 + y1) / 2
                if over < 0.3 * span or (over < 0.5 * w and over < 0.6 * span):
                    continue
                if not (p["lo"] + 0.5 * band <= mid <= p["hi"] + 1.5 * band):
                    continue
                if best is None or abs(mid - p["hi"]) < abs(best[1] - best[0]["hi"]):
                    best = (p, mid)
            if best is not None:
                p, mid = best
                group.remove(s)
                p["under"] = float(min(max(mid - p["hi"], 6.0), 30.0))


def _underlines(lines: list[_Line], canvas: Image.Image, width: int) -> None:
    draw = ImageDraw.Draw(canvas)
    for ln in lines:
        span = ln.text_span() if ln.under is not None else None
        if span:
            y = round(ln.base + ln.under)
            draw.line((round(span[0]) - 6, y, round(span[1]) + 6, y), fill=255, width=width)


def _no_overlaps(lines: list[_Line], tries: int = 4) -> None:
    """Two redrawn lines whose words would overlap: the smaller (else the later) one is
    redrawn smaller, a little at a time, until they clear."""
    text = [ln for ln in lines if ln.item is not None and ln.remake is not None]

    def hit(a, b):
        if a.angle == 0.0 == b.angle and abs(a.base - b.base) > 40:
            return False  # level lines on different ruled lines: a descender may touch
        ba, bb = a.ink_box(), b.ink_box()
        if ba is None or bb is None:
            return False
        w = min(ba[2], bb[2]) - max(ba[0], bb[0])
        h = min(ba[3], bb[3]) - max(ba[1], bb[1])
        if w <= 4 or h <= 4:
            return False
        # boxes meet (a descender reaching into the line below is normal): only ink that
        # would touch counts
        x0, y0 = max(ba[0], bb[0]) - 6, max(ba[1], bb[1]) - 6
        x1, y1 = min(ba[2], bb[2]) + 6, min(ba[3], bb[3]) + 6
        return bool((_ink_in(a, x0, y0, x1, y1) & _ink_in(b, x0, y0, x1, y1, grow=6)).any())

    for i, a in enumerate(text):
        for b in text[i + 1 :]:
            for k in range(1, tries + 1):
                if not hit(a, b):
                    break
                small = b if b.image.size[0] * b.image.size[1] <= a.image.size[0] * a.image.size[1] else a
                small.shrink(0.88 ** k)


def _ink_in(ln: _Line, x0, y0, x1, y1, grow: int = 0) -> np.ndarray:
    """The line's ink inside a page rectangle, as a boolean array (optionally thickened)."""
    x0, y0, x1, y1 = (round(v) for v in (x0, y0, x1, y1))
    out = np.zeros((max(1, y1 - y0), max(1, x1 - x0)), bool)
    img = np.array(ln.image) > 127
    dx = round(ln.at[0] - ln.anchor[0])
    dy = round(ln.at[1] - ln.anchor[1])
    sy0, sx0 = max(0, y0 - dy), max(0, x0 - dx)
    sy1, sx1 = min(img.shape[0], y1 - dy), min(img.shape[1], x1 - dx)
    if sy1 > sy0 and sx1 > sx0:
        out[sy0 + dy - y0 : sy1 + dy - y0, sx0 + dx - x0 : sx1 + dx - x0] = img[sy0:sy1, sx0:sx1]
    if grow and out.any():
        from PIL import ImageFilter

        im = Image.fromarray(out.astype(np.uint8) * 255).filter(ImageFilter.MaxFilter(2 * grow + 1))
        out = np.array(im) > 127
    return out


def _keep_on_page(lines: list[_Line], pad: float = 12) -> None:
    """A line that would run off the page moves back onto it."""
    for ln in lines:
        if ln.item is None:
            continue
        x0, y0, x1, y1 = ln.bbox()
        dx = max(0.0, pad - x0) - max(0.0, x1 - (PAGE_W - pad))
        dy = max(0.0, pad - y0) - max(0.0, y1 - (PAGE_H - pad))
        if dx or dy:
            ln.shift(dx, dy)


def _short(mask: np.ndarray, angle: float) -> bool:
    """Too short for its slope to mean anything (one short word)."""
    ys, xs = np.nonzero(mask)
    if not len(xs):
        return True
    t = math.radians(angle)
    along = xs * math.cos(t) + ys * math.sin(t)
    across = -xs * math.sin(t) + ys * math.cos(t)
    return np.ptp(along) < SHORT * (np.ptp(across) + 1)


def _checkboxes(lines: list[_Line], canvas: Image.Image, usual: float, width: int):
    """Each level action line's checkbox redrawn as a square: all the same size, lined up on
    one right edge, sitting on the line. Boxes on turned lines stay as written."""
    level = [ln for ln in lines if ln.box and ln.angle == 0.0]
    if not level:
        return [s for ln in lines for s in ln.box]
    side = max(16, round(BOX * usual))
    right = float(np.median([max(stroke_box(s)[2] for s in ln.box) for ln in level]))
    draw = ImageDraw.Draw(canvas)
    for ln in level:
        x1, y1 = round(right), round(ln.base)
        draw.rectangle((x1 - side, y1 - side, x1, y1), outline=255, width=width)
    return [s for ln in lines if ln.box and ln.angle != 0.0 for s in ln.box]


def _on_page(s: Stroke) -> bool:
    b = stroke_box(s)
    return b[0] >= 0 and b[1] >= 0 and b[2] <= PAGE_W and b[3] <= PAGE_H


def margin_line(scan: Image.Image) -> int | None:
    """x of the template's vertical margin line (dark down most of the page), if any."""
    g = np.array(scan.convert("L"))
    dark = (g[PAGE_H // 8 : PAGE_H - PAGE_H // 8, : PAGE_W // 3] < 200).mean(axis=0) > 0.85
    xs = np.nonzero(dark)[0]
    return int(xs.max()) if len(xs) else None


def _to_margin(plan, margin: int | None, reach: float = 160, gap: float = 28) -> None:
    """Level lines starting a little right of the margin line start just right of it."""
    if margin is None:
        return
    for p in plan:
        if margin < p["left"] <= margin + reach:
            p["right"] += margin + gap - p["left"]
            p["left"] = margin + gap


def _sentence_lefts(plan) -> None:
    """A sentence carried on down the page, each line starting further right (written word by
    word as it drifted), starts every line at its first line's left edge. A line carries on
    the one above when that one doesn't end a sentence and it starts in lower case."""
    order = sorted(plan, key=lambda p: p["lo"])
    was = {id(p): (p["left"], p["right"]) for p in order}  # where each line was written
    for a, b in itertools.pairwise(order):
        prev, text = drop_unsure(a["it"].text).strip(), b["it"].text.strip()
        if not prev or not text or prev[-1] in ".!?:;" or not text[0].islower():
            continue
        (al, ar), (bl, _) = was[id(a)], was[id(b)]
        if b["extra"] or bl <= al or bl >= ar:
            continue  # a list mark of its own, or not under the line above
        if b["lo"] - a["hi"] > 2.5 * (a["hi"] - a["lo"]):
            continue
        b["right"] += a["left"] - b["left"]
        b["left"] = a["left"]
        b["carries"] = a  # _hang_lefts keeps it there once lefts are evened


_LIST_MARK = re.compile(r"^(\d{1,2}[.)]|[a-z][.)]|[-*•□◆?→↳]|\[[ x]\])\s+")


def _hang_lefts(plan, width) -> None:
    """A carried-on line starts where the line above does, or under its text when that line
    starts with a list mark ("3. Orig page ...": the next line starts under "Orig")."""
    for b in sorted(plan, key=lambda p: p["lo"]):
        a = b.pop("carries", None)
        if a is None:
            continue
        m = _LIST_MARK.match(a["it"].text.strip())
        x = a["left"] + (width(m.group(0)) if m else 0.0)
        b["right"] += x - b["left"]
        b["left"] = x


def _even_lefts(plan) -> None:
    """Level lines starting within 30 px of each other start at the leftmost of them."""
    order = sorted(plan, key=lambda p: p["left"])
    group: list[dict] = []
    for p in [*order, None]:
        if p is not None and group and p["left"] - group[0]["left"] <= 30:
            group.append(p)
            continue
        if len(group) > 1:
            x = group[0]["left"]
            for g in group:
                g["right"] += x - g["left"]
                g["left"] = x
        group = [p] if p is not None else []


def _overlap_x(a, b) -> bool:
    return a[0] < b[2] and b[0] < a[2]


def _one_per_rule(lines: list[_Line], step: float) -> None:
    """A level line that lands on a ruled line another line above it already sits on (they
    overlap side to side) moves down to the next ruled line."""
    level = sorted((ln for ln in lines if ln.item is not None and ln.angle == 0.0),
                   key=lambda ln: ln.base)
    for i, ln in enumerate(level):
        for other in level[:i]:
            if abs(other.base - ln.base) < 0.5 * step and _overlap_x(other.bbox(), ln.bbox()):
                ln.shift(0, step)


def _blocks(lines: list[_Line]) -> list[list[_Line]]:
    """Lines whose heights overlap (a line and the arrows beside it) move together."""
    boxes = {id(ln): ln.bbox() for ln in lines}
    order = sorted(lines, key=lambda ln: boxes[id(ln)][1])
    out: list[list[_Line]] = []
    bottom = -1.0
    for ln in order:
        b = boxes[id(ln)]
        if out and b[1] < bottom:
            out[-1].append(ln)
            bottom = max(bottom, b[3])
        else:
            out.append([ln])
            bottom = b[3]
    return out


def _close_gaps(lines: list[_Line], rules: list[int], step: float, blank: int = 0) -> None:
    """Move blocks up by whole ruled lines so they sit on consecutive ruled lines (`blank`
    empty lines between them), the first starting on the second writing line (or the first,
    if the page was written from there). A block's rows
    are taken from its box, ignoring the parts of letters that reach into the next row."""

    def row(y: float) -> int:
        return math.ceil((y - rules[0]) / step - 1e-6)

    blocks = _blocks(lines)
    if not blocks:
        return
    # the row under the header stays free unless the page was written from there
    next_row = min(1, row(min(ln.bbox()[1] for ln in blocks[0]) + 0.3 * step))
    for block in blocks:
        top = min(ln.bbox()[1] for ln in block)
        bottom = max(ln.bbox()[3] for ln in block)
        first, last = row(top + 0.3 * step), max(row(top + 0.3 * step), row(bottom - 0.3 * step))
        k = first - next_row
        if k > 0:
            for ln in block:
                ln.shift(0, -k * step)
            last -= k
        next_row = max(next_row, last + 1 + blank)


def _gather_actions(actions, rest, rules, step, fonts, usual):
    """Checkbox lines under an "Actions" heading on the last ruled lines (or just below the
    rest when that is lower). Left where they are if they don't fit."""
    if not actions or not all(ln.angle == 0.0 for ln in actions):
        return None
    bottom = max((ln.bbox()[3] for ln in rest), default=rules[0] - step)
    first_free = next((i for i, r in enumerate(rules) if r - step >= bottom + step * 0.5), None)
    need = len(actions) + 1
    if first_free is None or first_free + need > len(rules):
        return None
    start = max(first_free, len(rules) - need)
    actions.sort(key=lambda ln: ln.base)
    x = min(ln.left for ln in actions)
    heading_size = max(12, round(usual * 1.1))
    image, anchor, _, half = _text_line(fonts, "Actions", heading_size, 0.0, x, 0)
    heading = _Line(Item("text", [], "Actions"), image, anchor,
                    [x, rules[start] - 8 - half], 0.0, x, rules[start] - 8, bold=True)
    for k, ln in enumerate(actions, start=1):
        ln.shift(0, (rules[start + k] - 8) - ln.base)
    return heading
