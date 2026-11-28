from __future__ import annotations

import io

from supernote.notebook import ImageConverter, Notebook


def render_page_png(nb: Notebook, index: int) -> bytes:
    """Render the page as the user sees it on the device (all visible layers)."""
    img = ImageConverter(nb).convert(index)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
