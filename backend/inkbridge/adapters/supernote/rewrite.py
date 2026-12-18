"""Replace the ink on chosen pages of a notebook, leaving everything else as it was (ADR 0013).

Used only by the clean-up pass, for pages the owner marked. With `keep_original` the marked
page stays and the new ink goes on a new page right after it (same template). The new file is
checked before it is returned: the same pages in the same order (plus any added ones), every
other page byte-for-byte the same in its strokes, layers and recognition data, and titles,
keywords and links still on the same pages. Anything else raises RewriteError and nothing is
written.
"""

from __future__ import annotations

import io

from PIL import Image
from supernote.notebook import fileformat, load, schema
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


def replace_ink(
    data: bytes, pages: dict[str, tuple[list[Stroke], Image.Image]], keep_original: bool = False
) -> bytes:
    """The notebook with each listed page's ink (strokes + main layer) replaced, or with
    `keep_original` a new page holding it added right after each listed page.
    `pages` maps PAGEID to (strokes, page image: black ink on white, 1920 x 2560)."""
    nb = load(io.BytesIO(data))
    if str(nb.metadata.header.apply_equipment or "") != "N5":
        raise RewriteError("only Manta notebooks are cleaned")
    targets = {check_page(nb, pid): pid for pid in pages}
    author = NotebookAuthor.from_notebook(nb, upgrade_signature=False)
    work = author._notebook
    added: dict[int, str] = {}  # original index -> PAGEID of the page added after it
    for i in sorted(targets, reverse=True):  # back to front, so earlier indexes stay put
        strokes, image = pages[targets[i]]
        if image.size != (PAGE_W, PAGE_H):
            raise RewriteError("page image has the wrong size")
        page = work.pages[i]
        if keep_original:
            page = _copy_after(author, i)
            added[i] = page.page_id
        page.layer(0).content = author._rle_encoder.encode(
            image.convert("L"), white_is_transparent=True
        )
        page.totalpath = write_strokes(strokes)
        # The tablet's own recognized text described the old ink.
        page.recogn_text = None
        page.recogn_file = None
        page.metadata.recogn_status = 0
    out = author.to_bytes()
    _verify(nb, load(io.BytesIO(out)), set(targets), added)
    return out


def _copy_after(author: NotebookAuthor, index: int):
    """A copy of page `index` (template, layers, ink) under a new PAGEID, inserted after it.
    Titles, keywords and links on later pages move down one page with their pages."""
    work = author._notebook
    original = work.pages[index]
    params = original.metadata.to_params()
    params["PAGEID"] = author._next_page_id()
    params[schema.KEY_LAYERS] = [layer.to_wire_dict() for layer in original.metadata.layers]
    page = fileformat.Page(params, page_number=index + 1, notebook=work)
    for n, layer in enumerate(original.layers):
        page.layer(n).content = layer.content
    page.totalpath = original.totalpath
    for attr in ("titles", "keywords", "links"):
        for item in getattr(work, attr, None) or []:
            if item.page_number > index:
                item.page_number += 1
    work.pages.insert(index + 1, page)
    work.metadata.pages.insert(index + 1, page.metadata)
    for n, p in enumerate(work.pages):
        p._page_index = n
    work.metadata.header.final_operation_page = index + 2
    return page


def _verify(before, after, changed: set[int], added: dict[int, str] | None = None) -> None:
    added = added or {}
    # Where each original page sits in the new file.
    where, expected = {}, []
    for i, page in enumerate(before.pages):
        where[i] = len(expected)
        expected.append(page.page_id)
        if i in added:
            expected.append(added[i])
    if [p.page_id for p in after.pages] != expected:
        raise RewriteError("pages changed order")
    if before.metadata.header.file_id != after.metadata.header.file_id:
        raise RewriteError("notebook ID changed")
    for attr in ("titles", "keywords", "links"):
        old = [before.pages[x.page_number].page_id for x in getattr(before, attr, None) or []]
        new = [after.pages[x.page_number].page_id for x in getattr(after, attr, None) or []]
        if sorted(old) != sorted(new):
            raise RewriteError(f"{attr} changed")
    for i, a in enumerate(before.pages):
        b = after.pages[where[i]]
        if a.style != b.style:
            raise RewriteError(f"page {i + 1} template changed")
        if i in added:
            new_page = after.pages[where[i] + 1]
            if new_page.style != a.style:
                raise RewriteError(f"page {i + 1}: the clean copy has another template")
        elif i in changed:
            continue
        same = (
            a.totalpath == b.totalpath
            and a.recogn_text == b.recogn_text
            and a.recogn_file == b.recogn_file
            and all(x.content == y.content for x, y in zip(a.layers, b.layers, strict=True))
        )
        if not same:
            raise RewriteError(f"page {i + 1} would change")


# --- undo (ADR 0013) -------------------------------------------------------------------
def remove_page(data: bytes, page_id: str) -> bytes:
    """The notebook without the page (a clean page InkBridge added). Titles, keywords and
    links on that page go with it; those on later pages move up one page with their pages.
    Every other page is checked to be byte-for-byte the same."""
    nb = load(io.BytesIO(data))
    index = next((i for i, p in enumerate(nb.pages) if p.page_id == page_id), None)
    if index is None:
        raise RewriteError("page not in the notebook any more")
    if len(nb.pages) < 2:
        raise RewriteError("it is the notebook's only page")
    author = NotebookAuthor.from_notebook(nb, upgrade_signature=False)
    work = author._notebook
    for attr in ("titles", "keywords", "links"):
        items = getattr(work, attr, None)
        if items is None:
            continue
        items[:] = [x for x in items if x.page_number != index]
        for item in items:
            if item.page_number > index:
                item.page_number -= 1
    del work.pages[index]
    del work.metadata.pages[index]
    for n, p in enumerate(work.pages):
        p._page_index = n
    work.metadata.header.final_operation_page = max(1, index)
    out = author.to_bytes()
    after = load(io.BytesIO(out))
    kept = [p for p in nb.pages if p.page_id != page_id]
    if [p.page_id for p in after.pages] != [p.page_id for p in kept]:
        raise RewriteError("pages changed order")
    if nb.metadata.header.file_id != after.metadata.header.file_id:
        raise RewriteError("notebook ID changed")
    for a, b in zip(kept, after.pages, strict=True):
        if not _same(a, b):
            raise RewriteError(f"page {after.pages.index(b) + 1} would change")
    for attr in ("titles", "keywords", "links"):
        old = sorted(nb.pages[x.page_number].page_id for x in getattr(nb, attr, None) or []
                     if x.page_number != index)
        new = sorted(after.pages[x.page_number].page_id for x in getattr(after, attr, None) or [])
        if old != new:
            raise RewriteError(f"{attr} changed")
    return out


def restore_page(data: bytes, page_id: str, original: bytes) -> bytes:
    """The notebook with one page's ink (strokes, layers, recognition) put back as it is in
    `original` (the archived notebook from before clean-up). Every other page is checked to
    be byte-for-byte the same."""
    nb = load(io.BytesIO(data))
    old = load(io.BytesIO(original))
    index = next((i for i, p in enumerate(nb.pages) if p.page_id == page_id), None)
    src = next((p for p in old.pages if p.page_id == page_id), None)
    if index is None:
        raise RewriteError("page not in the notebook any more")
    if src is None:
        raise RewriteError("the archived notebook doesn't have this page")
    if src.style != nb.pages[index].style:
        raise RewriteError("the page's template changed since it was cleaned")
    author = NotebookAuthor.from_notebook(nb, upgrade_signature=False)
    page = author._notebook.pages[index]
    if len(page.layers) != len(src.layers):
        raise RewriteError("the page's layers changed since it was cleaned")
    for mine, theirs in zip(page.layers, src.layers, strict=True):
        mine.content = theirs.content
    page.totalpath = src.totalpath
    page.recogn_text = src.recogn_text
    page.recogn_file = src.recogn_file
    page.metadata.recogn_status = src.metadata.recogn_status
    out = author.to_bytes()
    after = load(io.BytesIO(out))
    _verify(nb, after, {index})
    if not _same(src, after.pages[index]):
        raise RewriteError("the page didn't come back as it was")
    return out


def _same(a, b) -> bool:
    return (
        a.totalpath == b.totalpath
        and a.recogn_text == b.recogn_text
        and a.recogn_file == b.recogn_file
        and len(a.layers) == len(b.layers)
        and all(x.content == y.content for x, y in zip(a.layers, b.layers, strict=True))
    )
