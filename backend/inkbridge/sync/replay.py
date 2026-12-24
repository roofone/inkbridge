"""Development replay of a clean-up (option `dev_replay`, off by default).

Takes a page's archived original from its Notion record's "Original" column, transcribes it
again, runs the clean-up or restructure on it in memory and returns what the clean page would
be: its picture, its transcript, and the tablet titles, keywords and stars it would get.
Nothing is written: not the notebook on Drive, not the record, not the sync state. It exists
so the clean-up can be tried on real pages again after a change, without a new page from the
tablet each time.
"""

from __future__ import annotations

import base64
import io
import zipfile

from inkbridge.adapters.notion.publisher import ORIGINAL_COLUMN
from inkbridge.adapters.supernote.loading import load_notebook
from inkbridge.adapters.supernote.parser import parse_notebook
from inkbridge.adapters.supernote.rewrite import replace_ink
from inkbridge.models import RESTRUCTURE_MARK, PageRecord, split_marks
from inkbridge.rendering.png import render_page_png


class ReplayError(ValueError):
    pass


def first_archive(page: dict, want: str | None = None) -> str | None:
    """The name of the record's first archived original (the page as written), not an undo;
    with `want`, the first whose name holds it (a split notebook's record keeps several pages:
    "p14 ")."""
    for f in (page.get("properties", {}).get(ORIGINAL_COLUMN) or {}).get("files") or []:
        name = f.get("name") or ""
        if name.endswith(".zip") and "undo" not in name.lower() and (not want or want in name):
            return name
    return None


def unzip_note(archive: bytes) -> tuple[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(archive)) as z:
        names = [n for n in z.namelist() if n.lower().endswith(".note")]
        if len(names) != 1:
            raise ReplayError("the archive should hold one .note file")
        return names[0], z.read(names[0])


class _Recording:
    """The layout reader, keeping what the restructure wrote."""

    def __init__(self, inner):
        self._inner = inner
        self.restructured: str | None = None

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def restructure(self, markdown, max_lines=30, **kw):
        self.restructured = self._inner.restructure(markdown, max_lines=max_lines, **kw)
        return self.restructured


def replay_note(data: bytes, name: str, transcriber, cleanup, style: str | None = None) -> dict:
    """The clean-up of the notebook's first page, run in memory (see the module notes)."""
    parsed = parse_notebook(data, name)
    if not parsed.pages:
        raise ReplayError("the archived notebook has no page")
    page = parsed.pages[0]
    nb = parsed.notebook
    png = render_page_png(nb, 0)
    t = transcriber.transcribe(page, png)
    if t is None or not t.markdown.strip():
        raise ReplayError("no transcript")
    text, found = split_marks(t.markdown)
    style = style or ("restructure" if RESTRUCTURE_MARK in found else "layout")
    if cleanup.labeller is not None:
        cleanup.labeller = _Recording(cleanup.labeller)
    font = cleanup.font()
    if not font:
        raise ReplayError("the handwriting font isn't available")
    strokes, image, marks = cleanup._write(nb, 0, text, font, style)
    pid = nb.pages[0].page_id
    out = load_notebook(replace_ink(data, {pid: (strokes, image)},
                                    marks={pid: marks} if marks else None))
    return {
        "source": name,
        "style": style,
        "transcript": text,
        "restructured": getattr(cleanup.labeller, "restructured", None),
        "titles": [{"rect": list(t.rect), "style": t.metadata.style} for t in out.titles],
        "keywords": [{"word": k.keyword, "rect": list(k.rect)} for k in out.keywords],
        "stars": len(marks.stars or []) if marks else 0,
        "png_base64": base64.standard_b64encode(render_page_png(out, 0)).decode(),
    }


def post_result(publisher, page_id: str, out: dict) -> dict:
    """The replay added to a scratch Notion page (one the developer keeps for this, never a
    synced record): a heading, the clean page's picture and the details. The picture leaves
    the reply, which stays small."""
    import base64 as b64
    import json

    png = b64.standard_b64decode(out.pop("png_base64"))
    upload = publisher._upload_png(png, f"replay {out['source']}.png")
    details = json.dumps({k: v for k, v in out.items() if k != "transcript"}, indent=1)
    text = [out["transcript"], out.get("restructured") or "", details]
    blocks = [{"object": "block", "type": "heading_3", "heading_3": {"rich_text": [
        {"type": "text", "text": {"content": f"Replay: {out['source']} ({out['style']})"}}]}},
              {"object": "block", "type": "image",
               "image": {"type": "file_upload", "file_upload": {"id": upload}}}]
    for chunk in text:
        for n in range(0, len(chunk), 1900):
            blocks.append({"object": "block", "type": "code", "code": {
                "language": "markdown",
                "rich_text": [{"type": "text", "text": {"content": chunk[n:n + 1900]}}]}})
    added = publisher.client.blocks.children.append(block_id=page_id, children=blocks)
    out["image_block"] = added["results"][1]["id"]
    return out


def replay_record(publisher, record_id: str, transcriber, cleanup,
                  style: str | None = None, archive: str | None = None) -> dict:
    page = publisher.client.pages.retrieve(page_id=record_id)
    archive_name = first_archive(page, archive)
    if archive_name is None:
        raise ReplayError("the record has no archived original")
    archive = publisher.original_file(record_id, archive_name)
    if archive is None:
        raise ReplayError("couldn't download the archived original")
    name, data = unzip_note(archive)
    return replay_note(data, name, transcriber, cleanup, style)


def replay_transcript(publisher, record_id: str, transcriber) -> dict:
    """The record's scan (or, in a split notebook, each of its scans) transcribed again with
    the current prompt. The tablet's own heading and star boxes aren't in a scan, so headings
    may differ from a real sync."""
    import httpx

    page = publisher.client.pages.retrieve(page_id=record_id)
    texts: list[str] = []
    cursor = None
    while True:
        more = {"start_cursor": cursor} if cursor else {}
        res = publisher.client.blocks.children.list(block_id=record_id, page_size=100, **more)
        for b in res["results"]:
            url = ((b.get("image") or {}).get("file") or {}).get("url")  # Notion's own files only
            if not url:
                continue
            r = httpx.get(url, timeout=120, follow_redirects=True)
            r.raise_for_status()
            blank = PageRecord(
                notebook_file_id="replay", notebook_name="", notebook_rel_path="replay.note",
                page_id=b["id"], page_index=len(texts), headings=(), keywords=(),
                recognized_text=None, content_hash="",
            )
            t = transcriber.transcribe(blank, r.content)
            texts.append(t.markdown if t else "")
        if not res.get("has_more"):
            break
        cursor = res["next_cursor"]
    if not texts:
        raise ReplayError("the record has no scan")
    return {"record": page["id"], "transcripts": texts}
