"""Add pages at the end of a notebook, each with a picture as its page background (ADR 0014).

Used only to file a Notion page sent to the tablet into a notebook: each printed page becomes
a new last page whose template (BGLAYER) is the printed page, so the owner writes on it like
any other page. Nothing before the new pages changes, and the result is checked before it is
returned: the same pages in the same order first, each byte-for-byte the same (strokes,
layers, recognition data, template), the same notebook ID, and titles, keywords and links
where they were. Anything else raises RewriteError and nothing is written.
"""

from __future__ import annotations

import hashlib
import io
import secrets

from PIL import Image
from supernote.notebook.author import NotebookAuthor

from .loading import load_notebook
from .rewrite import RewriteError, _page_id, _same, _to_bytes
from .strokes import PAGE_H, PAGE_W

STYLE_PREFIX = "user_inkbridge_"


def style_name(image: Image.Image) -> str:
    """A template name per picture, so the tablet can't mix two pages' backgrounds up."""
    digest = hashlib.md5(image.convert("L").tobytes()).hexdigest()[:12]
    return f"inkbridge_{digest}"


def append_pages(data: bytes, images: list[Image.Image]) -> tuple[bytes, list[str]]:
    """The notebook with one new page per image added at the end, the image as its
    background. Returns the new bytes and the new pages' PAGEIDs, in order."""
    if not images:
        raise RewriteError("nothing to add")
    nb = load_notebook(data)
    if str(nb.metadata.header.apply_equipment or "") != "N5":
        raise RewriteError("only Manta notebooks take filed pages")
    for img in images:
        if img.size != (PAGE_W, PAGE_H):
            raise RewriteError("page picture has the wrong size")
    author = NotebookAuthor.from_notebook(nb, upgrade_signature=False)
    ids = [
        author.add_page(custom_background=img.convert("RGB"), custom_style_name=style_name(img))
        for img in images
    ]
    out = _to_bytes(author)
    verify_appended(nb, load_notebook(out), ids)
    return out, ids


def new_notebook(images: list[Image.Image]) -> tuple[bytes, str, list[str]]:
    """A Manta notebook of its own with one page per image, the image as its background.
    Returns its bytes, FILE_ID and PAGEIDs."""
    if not images:
        raise RewriteError("nothing to print")
    if any(img.size != (PAGE_W, PAGE_H) for img in images):
        raise RewriteError("page picture has the wrong size")
    author = NotebookAuthor(equipment="N5", seed=secrets.randbits(64))
    ids = [
        author.add_page(custom_background=img.convert("RGB"), custom_style_name=style_name(img))
        for img in images
    ]
    out = _to_bytes(author)
    nb = load_notebook(out)
    if [p.page_id for p in nb.pages] != ids or any(page_background(p) is None for p in nb.pages):
        raise RewriteError("the new notebook doesn't read back as written")
    return out, nb.metadata.header.file_id, ids


def verify_appended(before, after, added: list[str]) -> None:
    n = len(before.pages)
    if [p.page_id for p in after.pages] != [p.page_id for p in before.pages] + added:
        raise RewriteError("pages changed order")
    if before.metadata.header.file_id != after.metadata.header.file_id:
        raise RewriteError("notebook ID changed")
    for i, (a, b) in enumerate(zip(before.pages, after.pages[:n], strict=True)):
        if a.style != b.style or not _same(a, b):
            raise RewriteError(f"page {i + 1} would change")
    for page in after.pages[n:]:
        if not str(page.style or "").startswith(STYLE_PREFIX):
            raise RewriteError("a new page lost its background")
    for attr in ("titles", "keywords", "links"):
        old = sorted(_page_id(before, x) for x in getattr(before, attr, None) or [])
        new = sorted(_page_id(after, x) for x in getattr(after, attr, None) or [])
        if old != new:
            raise RewriteError(f"{attr} changed")


def page_background(page) -> Image.Image | None:
    """A filed page's background picture (its BGLAYER PNG), or None."""
    for layer in page.layers:
        if layer.name == "BGLAYER" and layer.content:
            try:
                return Image.open(io.BytesIO(layer.content)).convert("RGB")
            except Exception:  # noqa: BLE001 - an RLE template, not one of ours
                return None
    return None
