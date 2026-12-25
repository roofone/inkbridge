"""Read and write the tablet's pen strokes (a page's `TOTALPATH` block). See ADR 0013.

The tablet draws a page from its strokes, not from the page bitmap: a page with ink in its
bitmap but no strokes loses that ink the first time it is erased on. So a page InkBridge
rewrites carries real strokes, which the owner can lasso, move and erase like their own.

`TOTALPATH` layout (little-endian; worked out from the owner's own files and checked against
github.com/philips/supernote-typescript `plans/vector-format-spec.md`):

    u32 stroke count, then per stroke: u32 size + record
    record:
      0x00  u32 pen, u32 colour (0 black, 255 eraser), u32 thickness (1/100 px)
      0x30  "others" in a 52-byte field
      0x64  i32 x0, y0, x_mid, y_mid, x1, y1  bounding box in page pixels
      0x7c  u32 26, u32 21632, u32 16224     stroke space (Manta portrait)
      0x88  "superNoteNote" in a 52-byte field
      0xd0  u32 k, k x 24 bytes: areas closed to the pen while it was drawn (toolbars and open
            menus: x, y, width, height, two zeros). Usually none
      then  u32 n, n x (i32 y, i32 x) points in stroke space (y down, x from the right)
            u32 n, n x u16 pressure; u32 n, n x u32 tilt; u32 n, n x u8 flags
      then  74 bytes: i32 status at +8 (0 drawn; -99 erased, -16 deleted, -3 moved, ...),
            u32 sequence number at +16
            u32 ring count, then per ring u32 m + m x (f32 x, f32 y): the filled outline, in
            page pixels. A stroke moved with the lasso is drawn again from its points and
            thickness instead, so those must make the same shape
            a fixed trailer

Only Manta portrait pages (1920 x 2560) are written; anything else is refused.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

PAGE_W, PAGE_H = 1920, 2560
SPACE_H, SPACE_W = 21632, 16224  # stroke-space height and width for a Manta portrait page
SCALE = SPACE_H / PAGE_H

_PEN_INK = 16  # the pen InkBridge writes with (the owner's own pen type, round tip)
_PRESSURE = 1881
_TILT = 0x09C40640
# Fixed parts of a stroke record, as the tablet writes them for a plain ink stroke (the
# bounding box and sequence number are zeroed and filled in per stroke).
_HEAD = bytes.fromhex(
    "1000000000000000580200000a0000000000000020000000ffffffff01000000000000000000000088130000"
    "000000006f746865727300000000000000000000000000000000000000000000000000000000000000000000"
    "0000000000000000000000000000000000000000000000000000000000000000000000001a00000080540000"
    "603f000073757065724e6f74654e6f7465000000000000000000000000000000000000000000000000000000"
    "000000000000000000000000010000000000000000000000000000000000000000000000"
)
_MID = bytes(36) + struct.pack("<2I", 1, 1) + bytes(8) + struct.pack("<2I", 1, 1) + bytes(14)
_TRAILER = bytes.fromhex(
    "01000000ffffffffffffffffffffffffffffffffffffffff000000000000f03f000000000000000000800700"
    "00000a00000000000000040000006e6f6e65040000006e6f6e65000000000300000002000000000000000000"
    "000000000000000000000000000000"
)
assert len(_HEAD) == 0xD4 and len(_MID) == 74 and len(_TRAILER) == 103


class StrokeFormatError(ValueError):
    """The stroke block isn't laid out as expected; don't write anything based on it."""


@dataclass
class Stroke:
    raw: bytes

    @property
    def pen(self) -> int:
        return struct.unpack_from("<I", self.raw, 0)[0]

    @property
    def colour(self) -> int:
        return struct.unpack_from("<I", self.raw, 4)[0]

    @property
    def thickness(self) -> int:
        return struct.unpack_from("<I", self.raw, 8)[0]

    @property
    def bbox(self) -> tuple[int, int, int, int]:
        x0, y0, _, _, x1, y1 = struct.unpack_from("<6i", self.raw, 0x64)
        return x0, y0, x1, y1

    @property
    def _points_at(self) -> int:
        """Where the point count is: after the list of areas closed to the pen."""
        areas = struct.unpack_from("<I", self.raw, 0xD0)[0]
        at = 0xD4 + 24 * areas
        if at + 4 > len(self.raw):
            raise StrokeFormatError(f"{areas} closed areas don't fit the stroke record")
        return at

    def _offsets(self) -> tuple[int, int]:
        """(start of the 74-byte block after the per-point arrays, start of the rings)."""
        r = self.raw
        at = self._points_at
        n = struct.unpack_from("<I", r, at)[0]
        p = at + 4 + 8 * n
        for width in (2, 4, 1):  # pressure, tilt, flags
            count = struct.unpack_from("<I", r, p)[0]
            if count != n:
                raise StrokeFormatError(f"per-point array of {count}, expected {n}")
            p += 4 + width * n
        if p + 82 > len(r):
            raise StrokeFormatError("stroke record too short")
        return p, p + 74

    @property
    def status(self) -> int:
        return struct.unpack_from("<i", self.raw, self._offsets()[0] + 8)[0]

    def moved(self, dx: float, dy: float) -> Stroke:
        """The same stroke shifted by (dx, dy) page pixels: points, box and outline."""
        r = bytearray(self.raw)
        at = self._points_at
        n = struct.unpack_from("<I", r, at)[0]
        for i in range(n):
            y, x = struct.unpack_from("<2i", r, at + 4 + 8 * i)
            struct.pack_into("<2i", r, at + 4 + 8 * i, round(y + dy * SCALE), round(x - dx * SCALE))
        box = list(struct.unpack_from("<6i", r, 0x64))
        struct.pack_into("<6i", r, 0x64,
                         *[round(v + (dx if k % 2 == 0 else dy)) for k, v in enumerate(box)])
        _, q = self._offsets()
        k = struct.unpack_from("<I", r, q)[0]
        q += 4
        for _ in range(k if k <= 1000 else 0):
            m = struct.unpack_from("<I", r, q)[0]
            for j in range(m):
                x, y = struct.unpack_from("<2f", r, q + 4 + 8 * j)
                struct.pack_into("<2f", r, q + 4 + 8 * j, x + dx, y + dy)
            q += 4 + 8 * m
        return Stroke(bytes(r))

    def with_seq(self, seq: int) -> Stroke:
        """The same stroke under another sequence number."""
        r = bytearray(self.raw)
        struct.pack_into("<I", r, self._offsets()[0] + 16, seq)
        return Stroke(bytes(r))

    @property
    def seq(self) -> int:
        """The stroke's sequence number on the page."""
        return struct.unpack_from("<I", self.raw, self._offsets()[0] + 16)[0]

    @property
    def points(self) -> list[tuple[float, float]]:
        """Centre line in page pixels."""
        at = self._points_at
        n = struct.unpack_from("<I", self.raw, at)[0]
        out = []
        for i in range(n):
            y, x = struct.unpack_from("<2i", self.raw, at + 4 + 8 * i)
            out.append(((SPACE_W - x) / SCALE, y / SCALE))
        return out

    @property
    def rings(self) -> list[list[tuple[float, float]]]:
        """The outline the tablet fills, in page pixels. Empty for strokes it doesn't draw
        (eraser and selection traces)."""
        _, q = self._offsets()
        k = struct.unpack_from("<I", self.raw, q)[0]
        if k > 1000:
            return []
        q += 4
        out = []
        for _ in range(k):
            m = struct.unpack_from("<I", self.raw, q)[0]
            if q + 4 + 8 * m > len(self.raw):
                return []
            vals = struct.unpack_from(f"<{2 * m}f", self.raw, q + 4)
            out.append(list(zip(vals[0::2], vals[1::2], strict=True)))
            q += 4 + 8 * m
        return out

    @property
    def readable(self) -> bool:
        """Whether the record has the layout this module knows (the tablet writes a rare
        other kind now and then)."""
        try:
            self._offsets()
            return True
        except (StrokeFormatError, struct.error):
            return False

    @property
    def drawn(self) -> bool:
        """Ink that shows on the page: not erased, deleted or moved, and not a tool trace.
        False for a record this module can't read (see `readable`)."""
        if not self.readable:
            return False
        return self.status == 0 and self.colour != 255 and bool(self.rings)


def read_strokes(totalpath: bytes | None, strict: bool = True) -> list[Stroke]:
    """The page's stroke records. `strict`: every record must have the layout this module
    knows; otherwise records of another kind come back too, with `readable` False."""
    if not totalpath:
        return []
    if len(totalpath) < 4:
        raise StrokeFormatError("stroke block too short")
    n = struct.unpack_from("<I", totalpath, 0)[0]
    out, o = [], 4
    for _ in range(n):
        if o + 4 > len(totalpath):
            raise StrokeFormatError("stroke block ends early")
        size = struct.unpack_from("<I", totalpath, o)[0]
        out.append(Stroke(bytes(totalpath[o + 4 : o + 4 + size])))
        o += 4 + size
    if o != len(totalpath):
        raise StrokeFormatError("stroke block has trailing bytes")
    if strict:
        for s in out:
            if not s.readable:
                raise StrokeFormatError("a stroke record has a layout InkBridge doesn't know")
    return out


def write_strokes(strokes: list[Stroke]) -> bytes:
    return struct.pack("<I", len(strokes)) + b"".join(
        struct.pack("<I", len(s.raw)) + s.raw for s in strokes
    )


def make_stroke(
    points: list[tuple[float, float]],
    ring: list[tuple[float, float]],
    thickness_px: float,
    seq: int,
) -> Stroke:
    """A black ink stroke: `points` is its centre line and `ring` its filled outline, both in
    page pixels (portrait, 1920 x 2560)."""
    if len(points) < 1 or len(ring) < 3:
        raise ValueError("a stroke needs a point and an outline")
    for x, y in [*points, *ring]:
        if not (0 <= x <= PAGE_W and 0 <= y <= PAGE_H):
            raise ValueError(f"point {x:.0f},{y:.0f} is off the page")
    head = bytearray(_HEAD)
    struct.pack_into("<3I", head, 0, _PEN_INK, 0, round(thickness_px * 100))
    xs = [x for x, _ in ring]
    ys = [y for _, y in ring]
    x0, y0, x1, y1 = int(min(xs)), int(min(ys)), int(max(xs)) + 1, int(max(ys)) + 1
    struct.pack_into("<6i", head, 0x64, x0, y0, (x0 + x1) // 2, (y0 + y1) // 2, x1, y1)
    n = len(points)
    body = bytearray(head)
    body += struct.pack("<I", n) + b"".join(
        struct.pack("<2i", round(y * SCALE), round(SPACE_W - x * SCALE)) for x, y in points
    )
    body += struct.pack("<I", n) + struct.pack(f"<{n}H", *([_PRESSURE] * n))
    body += struct.pack("<I", n) + struct.pack(f"<{n}I", *([_TILT] * n))
    body += struct.pack("<I", n) + b"\x01" * n
    mid = bytearray(_MID)
    struct.pack_into("<I", mid, 16, seq)
    body += mid + struct.pack("<II", 1, len(ring))
    body += b"".join(struct.pack("<2f", x, y) for x, y in ring)
    body += _TRAILER
    return Stroke(bytes(body))


def render(strokes: list[Stroke], size: tuple[int, int] = (PAGE_W, PAGE_H)):
    """The page as the tablet draws it from these strokes: black on white (PIL "L").

    A stroke's outline rings are filled even-odd, so an inner ring (the inside of a drawn box
    or loop) stays white."""
    import numpy as np
    from PIL import Image, ImageDraw

    ink = np.zeros((size[1], size[0]), bool)
    for s in strokes:
        if not s.drawn:
            continue
        rings = s.rings
        xs = [x for r in rings for x, _ in r]
        ys = [y for r in rings for _, y in r]
        x0, y0 = max(0, int(min(xs))), max(0, int(min(ys)))
        x1, y1 = min(size[0], int(max(xs)) + 2), min(size[1], int(max(ys)) + 2)
        if x1 <= x0 or y1 <= y0:
            continue
        mask = np.zeros((y1 - y0, x1 - x0), bool)
        for ring in rings:
            if len(ring) < 3:
                continue
            im = Image.new("1", (x1 - x0, y1 - y0), 0)
            ImageDraw.Draw(im).polygon([(x - x0, y - y0) for x, y in ring], fill=1)
            mask ^= np.array(im)
        ink[y0:y1, x0:x1] |= mask
    return Image.fromarray(np.where(ink, 0, 255).astype(np.uint8), "L")
