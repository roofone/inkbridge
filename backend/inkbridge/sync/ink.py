"""Geometry for annotation return: new strokes, stroke groups, and which block they touch.

Coordinates: a `.mark` layer covers the whole PDF page (the PDF is the Manta's screen shape,
so it fills the screen), so pixel (x, y) on the layer is (x / w, y / h) of the PDF page.
The page map from rendering stores each block's top in points from the top of its page.
"""

from __future__ import annotations

import io
from dataclasses import dataclass

import numpy as np

from inkbridge.rendering.pdf import PAGE_H_MM, PAGE_W_MM

PT_PER_MM = 72 / 25.4
PAGE_W_PT = PAGE_W_MM * PT_PER_MM
PAGE_H_PT = PAGE_H_MM * PT_PER_MM
# Body text ends where the wide right margin starts (see the @page margins in pdf.py).
TEXT_RIGHT_PT = (PAGE_W_MM - 34) * PT_PER_MM
BODY_BOTTOM_PT = (PAGE_H_MM - 15) * PT_PER_MM

MIN_NEW_PIXELS = 120  # less than this is a dot or a smudge, not an annotation
CELL = 12  # grouping grid in px; strokes closer than ~2 cells join one group


@dataclass(frozen=True)
class Box:
    x0: int
    y0: int
    x1: int
    y1: int

    def pad(self, n: int, w: int, h: int) -> Box:
        return Box(max(0, self.x0 - n), max(0, self.y0 - n), min(w, self.x1 + n), min(h, self.y1 + n))

    def as_list(self) -> list[int]:
        return [self.x0, self.y0, self.x1, self.y1]


def new_ink(current: np.ndarray, previous: np.ndarray | None) -> np.ndarray:
    """Strokes added since the last look. Erased strokes are ignored."""
    if previous is None or previous.shape != current.shape:
        return current.copy()
    return current & ~previous


def groups(mask: np.ndarray, cell: int = CELL, gap: int = 2) -> list[Box]:
    """Bounding boxes of stroke clusters, top to bottom."""
    h, w = mask.shape
    gh, gw = -(-h // cell), -(-w // cell)
    padded = np.zeros((gh * cell, gw * cell), dtype=bool)
    padded[:h, :w] = mask
    grid = padded.reshape(gh, cell, gw, cell).any(axis=(1, 3))
    # Dilate so nearby strokes (letters of one word, a word and its strike line) merge.
    dil = grid.copy()
    for dy in range(-gap, gap + 1):
        for dx in range(-gap, gap + 1):
            dil |= np.roll(np.roll(grid, dy, axis=0), dx, axis=1)
    seen = np.zeros_like(dil)
    boxes = []
    for sy, sx in zip(*np.nonzero(dil & grid), strict=True):
        if seen[sy, sx]:
            continue
        stack, cells = [(sy, sx)], []
        seen[sy, sx] = True
        while stack:
            y, x = stack.pop()
            cells.append((y, x))
            for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                if 0 <= ny < gh and 0 <= nx < gw and dil[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    stack.append((ny, nx))
        real = [(y, x) for y, x in cells if grid[y, x]]
        ys = [y for y, _ in real]
        xs = [x for _, x in real]
        b = Box(min(xs) * cell, min(ys) * cell, min(w, (max(xs) + 1) * cell),
                min(h, (max(ys) + 1) * cell))
        if mask[b.y0:b.y1, b.x0:b.x1].sum() >= MIN_NEW_PIXELS // 4:
            boxes.append(b)
    return sorted(boxes, key=lambda b: (b.y0, b.x0))


@dataclass(frozen=True)
class Region:
    """Where a printed block sits on a page, in layer pixels."""

    block_id: str
    type: str
    text: str
    top: int
    bottom: int


def regions(rows: list[list], snapshot: dict[str, tuple[str, str]], w: int, h: int) -> list[Region]:
    """Block bands on one page. A block runs from its top to the next block's top."""
    scale = h / PAGE_H_PT
    rows = sorted(rows, key=lambda r: r[1])
    out = []
    for i, (bid, y) in enumerate(rows):
        nxt = rows[i + 1][1] if i + 1 < len(rows) else BODY_BOTTOM_PT
        btype, text = snapshot.get(bid, ("unknown", ""))
        out.append(Region(bid, btype, text, int(y * scale), max(int(y * scale) + 1, int(nxt * scale))))
    return out


def in_margin(box: Box, w: int) -> bool:
    return box.x0 >= TEXT_RIGHT_PT / PAGE_W_PT * w - 4


def near(box: Box, regs: list[Region]) -> list[Region]:
    """Blocks a stroke group overlaps vertically, or the closest one."""
    hit = [r for r in regs if r.top < box.y1 and r.bottom > box.y0]
    if hit or not regs:
        return hit
    mid = (box.y0 + box.y1) / 2
    return [min(regs, key=lambda r: min(abs(r.top - mid), abs(r.bottom - mid)))]


def mask_png(mask: np.ndarray) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.fromarray(mask.astype(np.uint8) * 255, mode="L").convert("1").save(buf, "PNG")
    return buf.getvalue()


def png_mask(data: bytes) -> np.ndarray:
    from PIL import Image

    return np.asarray(Image.open(io.BytesIO(data)).convert("L")) > 127


def overlay(page_img, old: np.ndarray, new: np.ndarray):
    """The printed page with earlier ink in gray and new ink in red, for the model."""
    from PIL import Image

    base = page_img.convert("RGB").resize((new.shape[1], new.shape[0]))
    arr = np.asarray(base).copy()
    arr[old & ~new] = (150, 150, 150)
    arr[new] = (220, 0, 0)
    return Image.fromarray(arr)


def crop_png(page_img, ink: np.ndarray, box: Box, pad: int = 30) -> bytes:
    """Printed page plus all ink, the full width of the page around one annotation (so the
    whole printed line shows), for the review row."""
    from PIL import Image

    h, w = ink.shape
    b = box.pad(pad, w, h)
    b = Box(0, b.y0, w, b.y1)
    base = page_img.convert("L").resize((w, h))
    arr = np.asarray(base).copy()
    arr[ink] = 0
    img = Image.fromarray(arr).crop((b.x0, b.y0, b.x1, b.y1))
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    return buf.getvalue()
