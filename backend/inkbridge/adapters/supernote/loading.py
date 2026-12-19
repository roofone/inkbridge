"""Loading a `.note` file, with fixes for what the tablet writes that the library misreads."""

from __future__ import annotations

import io

from supernote.notebook import load

_PREFIX = len("KEYWORD_")


def load_notebook(data: bytes, **kwargs):
    """`supernote.notebook.load` on bytes, then `fix_keyword_pages`."""
    nb = load(io.BytesIO(data), **kwargs)
    fix_keyword_pages(nb)
    return nb


def fix_keyword_pages(nb) -> None:
    """Keywords the tablet saved with KEYWORDPAGE 0 get their page from the file's index key
    (KEYWORD_<page4><top4>, page 1-based). The library reads page 0 as page index -1, which
    Python takes as the last page: such a keyword showed on no page and moved to whatever
    page was last when the notebook was written again."""
    keywords = getattr(nb, "keywords", None) or []
    if not any(k.page_number < 0 for k in keywords):
        return
    addresses = getattr(nb.metadata.footer, "keyword_addresses", None) or {}
    keys = [key for key, addrs in addresses.items() for _ in addrs]
    if len(keys) != len(keywords):
        return  # can't pair them up safely
    for key, kw in zip(keys, keywords, strict=True):
        if kw.page_number >= 0:
            continue
        try:
            page = int(key[_PREFIX:_PREFIX + 4])
        except ValueError:
            continue
        if 1 <= page <= len(nb.pages):
            kw.page_number = page - 1
