"""Render a Notion page as an e-ink PDF sized for the Supernote A5 X2 Manta.

The Manta's screen is 2560 x 1920 px at 300 ppi, so the page is 162.6 x 216.7 mm: the PDF
fills the screen with no letterboxing and text prints at its real point size. Everything is
black on white (e-ink shows color as gray mush), with a wide right margin for handwriting.

Phase 4 hooks (reading annotations back):
- Every block's top-left corner is a PDF anchor named `b-<block id>`, and `render()` returns
  the same positions as a page map, so a pen stroke at (page, y) maps back to the block it
  annotates.
- The PDF's metadata names the Notion page and the edit it was rendered from.
- An optional lined "Notes" page at the end collects free-form handwriting.
"""

from __future__ import annotations

import hashlib
import html
import logging
from dataclasses import dataclass, field
from typing import ClassVar

from inkbridge.adapters.notion.reader import PageDoc, plain

log = logging.getLogger(__name__)

PAGE_W_MM = 162.6
PAGE_H_MM = 216.7
MAX_IMAGE_BYTES = 15 * 1024 * 1024
PX_PER_PT = 96 / 72  # WeasyPrint reports anchor positions in CSS px

CSS = f"""
@page {{
  size: {PAGE_W_MM}mm {PAGE_H_MM}mm;
  margin: 13mm 34mm 15mm 12mm;
  @top-left {{ content: string(doctitle); font: 8pt "DejaVu Sans", sans-serif; }}
  @bottom-right {{ content: counter(page) " / " counter(pages);
                   font: 8pt "DejaVu Sans", sans-serif; }}
  @bottom-left {{ content: "{{FOOTER}}"; font: 6.5pt "DejaVu Sans", sans-serif; }}
}}
@page notes {{ @top-left {{ content: "Notes"; }} }}
@page :first {{ @top-left {{ content: none; }} }}
html {{ font-family: "Charis SIL", "Charis", "DejaVu Serif", serif; font-size: 11.5pt;
        line-height: 1.42; color: #000; }}
h1.doctitle {{ string-set: doctitle content(); font-size: 19pt; line-height: 1.2;
               margin: 0 0 3mm; }}
h1, h2, h3 {{ font-family: "DejaVu Sans", sans-serif; break-after: avoid; line-height: 1.25; }}
h1 {{ font-size: 16pt; margin: 6mm 0 2mm; }}
h2 {{ font-size: 13.5pt; margin: 5mm 0 1.5mm; }}
h3 {{ font-size: 12pt; margin: 4mm 0 1mm; }}
p {{ margin: 0 0 2mm; orphans: 2; widows: 2; }}
a {{ color: #000; text-decoration: underline; }}
code {{ font-family: "DejaVu Sans Mono", monospace; font-size: 9.5pt; }}
pre {{ font-family: "DejaVu Sans Mono", monospace; font-size: 8.5pt; line-height: 1.3;
       border: 0.6pt solid #000; padding: 2mm; white-space: pre-wrap;
       overflow-wrap: anywhere; margin: 0 0 2.5mm; }}
ul, ol {{ margin: 0 0 2mm; padding-left: 6mm; }}
li {{ margin: 0 0 0.8mm; }}
li > p {{ margin: 0; }}
ul.todo {{ list-style: none; padding-left: 1mm; }}
ul.todo li .box {{ font-family: "DejaVu Sans", sans-serif; margin-right: 1.5mm; }}
ul.todo li.blank {{ height: 9mm; border-bottom: 0.4pt solid #999; margin-bottom: 1mm; }}
ul.todo li.done .text {{ text-decoration: line-through; }}
blockquote {{ margin: 0 0 2.5mm; padding-left: 3mm; border-left: 1.4pt solid #000; }}
.callout {{ border: 0.8pt solid #000; border-radius: 1.5mm; padding: 2mm 3mm;
            margin: 0 0 2.5mm; }}
.toggle > .summary {{ font-weight: bold; }}
.indent {{ margin-left: 5mm; }}
hr {{ border: 0; border-top: 0.6pt solid #000; margin: 3mm 0; }}
figure {{ margin: 0 0 3mm; break-inside: avoid; }}
figure img {{ max-width: 100%; max-height: 150mm; }}
figcaption, .meta, .note {{ font-size: 8.5pt; }}
table {{ border-collapse: collapse; margin: 0 0 3mm; font-size: 9.5pt; width: 100%; }}
td, th {{ border: 0.5pt solid #000; padding: 1mm 1.5mm; vertical-align: top;
          text-align: left; }}
table.props {{ font-size: 9pt; width: auto; margin-bottom: 4mm; }}
table.props td {{ border: 0; padding: 0 3mm 0.5mm 0; overflow-wrap: anywhere; }}
table.props td.k {{ font-weight: bold; }}
.anchor {{ display: block; height: 0; break-after: avoid; }}
.notes {{ page: notes; break-before: page; }}
.notes .line {{ border-bottom: 0.4pt solid #999; height: 9mm; }}
"""


@dataclass
class RenderedPdf:
    pdf: bytes
    pages: int
    content_hash: str
    # {pdf page number (1-based): [[block id, y from top in pt], ...]}
    page_map: dict[int, list[list]] = field(default_factory=dict)
    # [[block id, block type, plain text], ...] as printed, for Phase 4 diffs.
    snapshot: list[list[str]] = field(default_factory=list)


def _e(text: str) -> str:
    return html.escape(text, quote=True)


def rich_html(rich: list[dict] | None) -> str:
    out = []
    for r in rich or []:
        text = _e(r.get("plain_text", "")).replace("\n", "<br>")
        a = r.get("annotations") or {}
        if r.get("type") == "equation":
            text = f"<code>{text}</code>"
        if a.get("code"):
            text = f"<code>{text}</code>"
        if a.get("bold"):
            text = f"<b>{text}</b>"
        if a.get("italic"):
            text = f"<i>{text}</i>"
        if a.get("strikethrough"):
            text = f"<s>{text}</s>"
        if a.get("underline"):
            text = f"<u>{text}</u>"
        if href := r.get("href"):
            if href.startswith("/"):
                href = "https://www.notion.so" + href
            text = f'<a href="{_e(href)}">{text}</a>'
        out.append(text)
    return "".join(out)


def _file_url(obj: dict) -> str | None:
    t = obj.get("type")
    return (obj.get(t) or {}).get("url") if t in ("file", "external") else None


class _Writer:
    LISTS: ClassVar[dict[str, str]] = {"bulleted_list_item": "ul", "numbered_list_item": "ol", "to_do": "ul"}

    def __init__(self, image_src=None) -> None:
        self.snapshot: list[list[str]] = []
        self.image_src = image_src or stable_url

    def blocks(self, blocks: list[dict]) -> str:
        out, i = [], 0
        while i < len(blocks):
            t = blocks[i]["type"]
            if t in self.LISTS:
                j = i
                while j < len(blocks) and blocks[j]["type"] == t:
                    j += 1
                tag = self.LISTS[t]
                cls = ' class="todo"' if t == "to_do" else ""
                items = "".join(self.item(b) for b in blocks[i:j])
                out.append(f"<{tag}{cls}>{items}</{tag}>")
                i = j
            else:
                out.append(self.block(blocks[i]))
                i += 1
        return "".join(out)

    def _anchor(self, b: dict, text: str) -> str:
        self.snapshot.append([b["id"], b["type"], text])
        return f'<a class="anchor" id="b-{b["id"]}"></a>'

    def _kids(self, b: dict, wrap: str = "") -> str:
        kids = b.get("children") or []
        if not kids:
            return ""
        inner = self.blocks(kids)
        return f'<div class="{wrap}">{inner}</div>' if wrap else inner

    def item(self, b: dict) -> str:
        t = b["type"]
        d = b[t]
        body = rich_html(d.get("rich_text"))
        anchor = self._anchor(b, plain(d.get("rich_text")))
        if t == "to_do":
            done = d.get("checked")
            box = "☑" if done else "☐"
            cls = ' class="done"' if done else "" if body else ' class="blank"'
            head = f'<span class="box">{box}</span><span class="text">{body}</span>'
            return f"<li{cls}>{anchor}{head}{self._kids(b)}</li>"
        return f"<li>{anchor}{body}{self._kids(b)}</li>"

    def block(self, b: dict) -> str:
        t = b["type"]
        d = b.get(t) or {}
        rich = d.get("rich_text") if isinstance(d, dict) else None
        text = rich_html(rich)
        anchor = self._anchor(b, plain(rich))
        if t == "paragraph":
            return f"{anchor}<p>{text or '&nbsp;'}</p>{self._kids(b, 'indent')}"
        if t in ("heading_1", "heading_2", "heading_3"):
            n = t[-1]
            return f"{anchor}<h{n}>{text}</h{n}>{self._kids(b)}"
        if t == "quote":
            return f"{anchor}<blockquote><p>{text}</p>{self._kids(b)}</blockquote>"
        if t == "callout":
            return f'{anchor}<div class="callout"><p>{text}</p>{self._kids(b)}</div>'
        if t == "toggle":
            return (
                f'{anchor}<div class="toggle"><p class="summary">▸ {text}</p>'
                f'{self._kids(b, "indent")}</div>'
            )
        if t == "code":
            lang = d.get("language", "")
            cap = rich_html(d.get("caption"))
            note = f'<div class="note">{_e(lang)} {cap}</div>' if (cap or lang) else ""
            return f"{anchor}<pre>{_e(plain(rich))}</pre>{note}"
        if t == "equation":
            self.snapshot[-1][2] = d.get("expression", "")
            return f"{anchor}<p><code>{_e(d.get('expression', ''))}</code></p>"
        if t == "divider":
            return f"{anchor}<hr>"
        if t == "image":
            url = _file_url(d)
            cap = rich_html(d.get("caption"))
            capt = f"<figcaption>{cap}</figcaption>" if cap else ""
            src = self.image_src(url) if url else ""
            img = f'<img src="{_e(src)}">' if src else '<p class="note">[image]</p>'
            return f"{anchor}<figure>{img}{capt}</figure>"
        if t == "table":
            return anchor + self.table(b)
        if t in ("column_list", "column", "synced_block"):
            return anchor + self._kids(b)
        if t == "child_page":
            return f'{anchor}<p><b>{_e(d.get("title", ""))}</b> <span class="note">(sub-page)</span></p>'
        if t == "child_database":
            return f'{anchor}<p><b>{_e(d.get("title", ""))}</b> <span class="note">(database)</span></p>'
        if t in ("bookmark", "embed", "link_preview", "video", "audio", "file", "pdf"):
            url = d.get("url") or _file_url(d) or ""
            cap = rich_html(d.get("caption")) or _e(url)
            return f'{anchor}<p class="note">[{t.replace("_", " ")}] <a href="{_e(url)}">{cap}</a></p>'
        if t == "link_to_page":
            return f'{anchor}<p class="note">[link to another page]</p>'
        if t in ("table_of_contents", "breadcrumb", "unsupported"):
            return ""
        return f'{anchor}<p class="note">[{_e(t)}]</p>{self._kids(b)}'

    def table(self, b: dict) -> str:
        d = b["table"]
        rows = [r for r in b.get("children") or [] if r["type"] == "table_row"]
        out = []
        for i, r in enumerate(rows):
            cells = r["table_row"]["cells"]
            self.snapshot.append([r["id"], "table_row", " | ".join(plain(c) for c in cells)])
            tag = "th" if i == 0 and d.get("has_column_header") else "td"
            out.append(
                f'<tr id="b-{r["id"]}">'
                + "".join(f"<{tag}>{rich_html(c)}</{tag}>" for c in cells)
                + "</tr>"
            )
        return f"<table>{''.join(out)}</table>"


def stable_url(url: str) -> str:
    """Notion signs uploaded-file URLs afresh on every read; the path alone is stable."""
    return url.split("?")[0]


def image_urls(blocks: list[dict]) -> list[str]:
    out = []
    for b in blocks:
        if b["type"] == "image" and (url := _file_url(b["image"])):
            out.append(url)
        out.extend(image_urls(b.get("children") or []))
    return out


# Body text size the typed font is set at, and its x-height (Charis) as a share of the em.
_BODY_PT = 11.5
_TYPED_X_HEIGHT = 0.47


def font_css(font: bytes) -> str:
    """CSS that sets body text and headings in a handwriting font (embedded as a data URL),
    sized so its small letters match the typed text's. Characters it lacks fall back."""
    import base64
    import io

    from fontTools.pens.boundsPen import BoundsPen
    from fontTools.ttLib import TTFont

    f = TTFont(io.BytesIO(font))
    upm = f["head"].unitsPerEm
    scale = 1.25
    name = f.getBestCmap().get(ord("x"))
    if name:
        gs = f.getGlyphSet()
        pen = BoundsPen(gs)
        gs[name].draw(pen)
        if pen.bounds and pen.bounds[3] > pen.bounds[1]:
            scale = _TYPED_X_HEIGHT * upm / (pen.bounds[3] - pen.bounds[1])
    scale = min(max(scale, 1.0), 1.6)
    fmt = "opentype" if font[:4] == b"OTTO" else "truetype"
    data = base64.b64encode(font).decode()
    fam = '"InkBridge Hand"'
    return (
        f"@font-face {{ font-family: {fam}; src: url(data:font/otf;base64,{data}) "
        f'format("{fmt}"); }}\n'
        f'html {{ font-family: {fam}, "Charis SIL", "DejaVu Serif", serif; '
        f"font-size: {_BODY_PT * scale:.1f}pt; line-height: 1.3; }}\n"
        f'h1, h2, h3, h1.doctitle {{ font-family: {fam}, "DejaVu Sans", sans-serif; }}\n'
        + "".join(
            f"{sel} {{ font-size: {pt * scale:.1f}pt; }}\n"
            for sel, pt in (("h1.doctitle", 19), ("h1", 16), ("h2", 13.5), ("h3", 12))
        )
    )


def page_html(
    doc: PageDoc, notes_page: bool = True, image_src=None, extra_css: str = ""
) -> tuple[str, list[list[str]]]:
    """HTML for the page. `image_src(url)` gives each image's src (default: the stable URL,
    which is what content_hash sees, so re-signed Notion URLs don't count as changes)."""
    w = _Writer(image_src)
    body = w.blocks(doc.blocks)
    props = ""
    if doc.properties:
        rows = "".join(
            f'<tr><td class="k">{_e(k)}</td><td>{_e(v)}</td></tr>' for k, v in doc.properties
        )
        props = f'<table class="props">{rows}</table>'
    trunc = (
        '<p class="note">[Page cut short: it has more blocks than InkBridge prints.]</p>'
        if doc.truncated else ""
    )
    notes = ""
    if notes_page:
        notes = '<div class="notes"><h2>Notes</h2>' + '<div class="line"></div>' * 19 + "</div>"
    footer = f"InkBridge · edited {doc.last_edited[:16].replace('T', ' ')} UTC"
    css = CSS.replace("{FOOTER}", footer) + extra_css
    meta = (
        f'<meta name="description" content="inkbridge notion-page={_e(doc.page_id)} '
        f'edited={_e(doc.last_edited)}">'
        f'<meta name="keywords" content="inkbridge, notion:{_e(doc.page_id)}">'
        f'<meta name="generator" content="InkBridge">'
    )
    out = (
        f"<!doctype html><html><head><meta charset='utf-8'><title>{_e(doc.title)}</title>"
        f"{meta}<style>{css}</style></head><body>"
        f'<h1 class="doctitle">{_e(doc.title)}</h1>{props}{body}{trunc}{notes}</body></html>'
    )
    return out, w.snapshot


def content_hash(page_html_text: str) -> str:
    """Hash of what would print, minus the footer's edit time (a property tick isn't a change)."""
    import re

    stable = re.sub(r"InkBridge · edited [^\"]*UTC", "", page_html_text)
    stable = re.sub(r'edited=[^"]*"', '"', stable)
    return hashlib.sha256(stable.encode()).hexdigest()


MAX_REDIRECTS = 5


def check_public_url(url: str, resolve=None) -> None:
    """Refuse URLs that would make InkBridge call into the home network (SSRF): an image
    link in a Notion page must be https and every address its host resolves to public."""
    import ipaddress
    import socket
    from urllib.parse import urlparse

    p = urlparse(url)
    if p.scheme != "https" or not p.hostname:
        raise ValueError("only https image links are fetched")
    resolve = resolve or (lambda h, port: [i[4][0] for i in socket.getaddrinfo(h, port)])
    addrs = resolve(p.hostname, p.port or 443)
    if not addrs:
        raise ValueError(f"{p.hostname} doesn't resolve")
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if not ip.is_global:
            raise ValueError(f"{p.hostname} points into a private network ({ip})")


def _download(url: str, timeout: float, resolve=None) -> bytes:
    """GET with redirects followed by hand, so each hop is checked too."""
    from urllib.parse import urljoin

    import httpx

    for _ in range(MAX_REDIRECTS + 1):
        check_public_url(url, resolve)
        with httpx.stream("GET", url, timeout=timeout, follow_redirects=False) as r:
            if r.is_redirect:
                url = urljoin(url, r.headers["location"])
                continue
            r.raise_for_status()
            data = bytearray()
            for chunk in r.iter_bytes():
                data += chunk
                if len(data) > MAX_IMAGE_BYTES:
                    raise ValueError("image too large")
            return bytes(data)
    raise ValueError("too many redirects")


def fetch_image(url: str, timeout: float = 30) -> str | None:
    """Download an image and return a grayscale PNG/JPEG data URI no wider than the screen.

    Images are embedded up front (not fetched by WeasyPrint) because Notion's signed URLs
    expire in an hour, and grayscale at screen size keeps PDFs small. None on failure.
    """
    import base64
    import io

    from PIL import Image

    try:
        data = _download(url, timeout)
        img = Image.open(io.BytesIO(data))
        img.thumbnail((1600, 2200))
        img = img.convert("L")
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception as exc:  # noqa: BLE001 - print the page without this image
        log.warning("image skipped (%s): %s", exc, url.split("?")[0][:120])
        return None


def _data_only_fetcher():
    """WeasyPrint may load only the data: URIs InkBridge embedded; never file:// or the
    network, whatever ends up in the HTML."""
    try:
        from weasyprint import URLFetcher

        return URLFetcher(allowed_protocols=["data"])
    except ImportError:  # WeasyPrint < 67
        from weasyprint import default_url_fetcher

        def fetch(url, *args, **kwargs):
            if not url.startswith("data:"):
                raise ValueError(f"InkBridge doesn't let the PDF load {url[:60]}")
            return default_url_fetcher(url, *args, **kwargs)

        return fetch


def render(
    doc: PageDoc, notes_page: bool = True, fetch=fetch_image, font: bytes | None = None
) -> RenderedPdf:
    """`font`: a handwriting font for the text. It isn't part of the content hash, so turning
    it on or off doesn't send every page again; pages pick it up when they next change."""
    from weasyprint import HTML

    stable, snapshot = page_html(doc, notes_page)
    images = {u: fetch(u) for u in dict.fromkeys(image_urls(doc.blocks))}
    extra = ""
    if font:
        try:
            extra = font_css(font)
        except Exception as e:  # noqa: BLE001 - a broken font file mustn't stop sending
            log.warning("handwriting font unusable, using typed text: %s", e)
    markup, _ = page_html(
        doc, notes_page, image_src=lambda u: images.get(u) or "", extra_css=extra
    )
    rendered = HTML(string=markup, url_fetcher=_data_only_fetcher()).render()
    page_map: dict[int, list[list]] = {}
    for n, page in enumerate(rendered.pages, start=1):
        rows = [
            [name[2:], round(pos[1] / PX_PER_PT, 1)]  # (x, y) or (x1, y1, x2, y2)
            for name, pos in page.anchors.items()
            if name.startswith("b-")
        ]
        if rows:
            page_map[n] = sorted(rows, key=lambda r: r[1])
    pdf = rendered.write_pdf()
    return RenderedPdf(
        pdf=pdf,
        pages=len(rendered.pages),
        content_hash=content_hash(stable),
        page_map=page_map,
        snapshot=snapshot,
    )
