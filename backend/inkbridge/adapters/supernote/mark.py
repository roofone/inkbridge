"""Read the Supernote's annotation file for a PDF (`<name>.pdf.mark`).

The tablet never writes into a PDF. Handwriting on a document goes into a sidecar `.mark`
file, which has the same container format as a `.note` (signature `mark`), with one page per
annotated PDF page. Read-only: the bytes are parsed in memory and never written back.
"""

from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass

import numpy as np

log = logging.getLogger(__name__)

# Pen pixels are black or one of the grays; a transparent/white background is not ink.
INK_THRESHOLD = 200


@dataclass
class MarkPage:
    pdf_page: int  # 1-based page of the PDF this layer sits on
    ink: np.ndarray  # bool, shape (height, width): True where there is pen

    @property
    def size(self) -> tuple[int, int]:
        h, w = self.ink.shape
        return w, h


def _page_numbers(data: bytes, count: int) -> list[int]:
    """PDF page per mark page. The footer keys pages as PAGE<n>; n is the PDF page."""
    from supernote.notebook import parse_metadata

    try:
        meta = parse_metadata(io.BytesIO(data), policy="loose")
        keys = list(meta.footer.page_addresses.keys())
    except Exception:  # noqa: BLE001 - fall back to file order
        keys = []
    nums = []
    for i in range(count):
        m = re.fullmatch(r"PAGE(\d+)", keys[i]) if i < len(keys) else None
        nums.append(int(m.group(1)) if m else i + 1)
    return nums


def ink_mask(img) -> np.ndarray:
    """True where the rendered layer has pen strokes."""
    if img.mode in ("RGBA", "LA"):
        alpha = np.asarray(img.getchannel("A")) > 0
        gray = np.asarray(img.convert("L")) < INK_THRESHOLD
        return alpha & gray
    return np.asarray(img.convert("L")) < INK_THRESHOLD


def read_mark(data: bytes) -> list[MarkPage]:
    from supernote.notebook import ImageConverter, load
    from supernote.notebook.converter import VisibilityOverlay, build_visibility_overlay

    nb = load(io.BytesIO(data), policy="loose")
    overlay = build_visibility_overlay(background=VisibilityOverlay.INVISIBLE)
    conv = ImageConverter(nb)
    numbers = _page_numbers(data, nb.total_pages)
    out = []
    for i in range(nb.total_pages):
        try:
            img = conv.convert(i, overlay)
        except Exception as exc:  # noqa: BLE001 - one bad page shouldn't hide the others
            log.warning("mark page %d unreadable: %s", i + 1, exc)
            continue
        out.append(MarkPage(pdf_page=numbers[i], ink=ink_mask(img)))
    return out


def read_filed(data: bytes, page_ids: set[str]) -> dict:
    """Pen ink and background picture of pages InkBridge filed into a notebook (ADR 0014):
    PAGEID -> (ink mask, background image or None). Read-only, like `read_mark`."""
    from supernote.notebook import ImageConverter
    from supernote.notebook.converter import VisibilityOverlay, build_visibility_overlay

    from .append import page_background
    from .loading import load_notebook

    nb = load_notebook(data, policy="loose")
    overlay = build_visibility_overlay(background=VisibilityOverlay.INVISIBLE)
    conv = ImageConverter(nb)
    out = {}
    for i, page in enumerate(nb.pages):
        if page.page_id not in page_ids:
            continue
        try:
            img = conv.convert(i, overlay)
        except Exception as exc:  # noqa: BLE001 - one bad page shouldn't hide the others
            log.warning("filed page %d unreadable: %s", i + 1, exc)
            continue
        out[page.page_id] = (ink_mask(img), page_background(page))
    return out
