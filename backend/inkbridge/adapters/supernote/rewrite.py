"""Replace the ink on chosen pages of a notebook, leaving everything else as it was (ADR 0013).

Used only by the clean-up pass, for pages the owner marked. The new file is checked before it
is returned: same pages in the same order, and every other page byte-for-byte the same in its
strokes, layers and recognition data. Anything else raises RewriteError and nothing is written.
"""

from __future__ import annotations

import io

from PIL import Image
from supernote.notebook import load
from supernote.notebook.author import NotebookAuthor

from .strokes import PAGE_H, PAGE_W, Stroke, write_strokes


class RewriteError(RuntimeError):
    """The page can't be rewritten safely; the notebook is left alone."""


def check_page(nb, page_id: str) -> int:
    """Index of the page, if InkBridge can rewrite it. Raises RewriteError with the reason."""
    for i, page in enumerate(nb.pages):
        if page.page_id != page_id:
            continue
        if page.is_horizontal():
            raise RewriteError("landscape pages aren't cleaned")
        if not page.is_layer_supported():
            raise RewriteError("old page format")
        for n in (1, 2, 3):
            layer = page.layer(n)
            if layer.name is not None and layer.has_ink:
                raise RewriteError("the page has ink on extra layers")
        if page.has_textbox:
            raise RewriteError("the page has text boxes")
        return i
    raise RewriteError("page not in the notebook any more")


def replace_ink(data: bytes, pages: dict[str, tuple[list[Stroke], Image.Image]]) -> bytes:
    """The notebook with each listed page's ink (strokes + main layer) replaced.
    `pages` maps PAGEID to (strokes, page image: black ink on white, 1920 x 2560)."""
    nb = load(io.BytesIO(data))
    if str(nb.metadata.header.apply_equipment or "") != "N5":
        raise RewriteError("only Manta notebooks are cleaned")
    targets = {check_page(nb, pid): pid for pid in pages}
    author = NotebookAuthor.from_notebook(nb, upgrade_signature=False)
    work = author._notebook
    for i, pid in targets.items():
        strokes, image = pages[pid]
        if image.size != (PAGE_W, PAGE_H):
            raise RewriteError("page image has the wrong size")
        page = work.pages[i]
        page.layer(0).content = author._rle_encoder.encode(
            image.convert("L"), white_is_transparent=True
        )
        page.totalpath = write_strokes(strokes)
        # The tablet's own recognized text described the old ink.
        page.recogn_text = None
        page.recogn_file = None
        page.metadata.recogn_status = 0
    out = author.to_bytes()
    _verify(nb, load(io.BytesIO(out)), set(targets))
    return out


def _verify(before, after, changed: set[int]) -> None:
    if [p.page_id for p in before.pages] != [p.page_id for p in after.pages]:
        raise RewriteError("pages changed order")
    if before.metadata.header.file_id != after.metadata.header.file_id:
        raise RewriteError("notebook ID changed")
    for attr in ("titles", "keywords", "links"):
        if len(getattr(before, attr, []) or []) != len(getattr(after, attr, []) or []):
            raise RewriteError(f"{attr} changed")
    for i, (a, b) in enumerate(zip(before.pages, after.pages, strict=True)):
        if a.style != b.style:
            raise RewriteError(f"page {i + 1} template changed")
        if i in changed:
            continue
        same = (
            a.totalpath == b.totalpath
            and a.recogn_text == b.recogn_text
            and a.recogn_file == b.recogn_file
            and all(x.content == y.content for x, y in zip(a.layers, b.layers, strict=True))
        )
        if not same:
            raise RewriteError(f"page {i + 1} would change")
