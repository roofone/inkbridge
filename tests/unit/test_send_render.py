"""Notion reader, PDF rendering, and the Drive OAuth helpers (no network)."""

import json

import pytest

from inkbridge.adapters.gdrive import writer as w
from inkbridge.adapters.notion.reader import (
    SEND_PROP,
    NotionReader,
    PageDoc,
    notion_id,
    page_properties,
)
from inkbridge.rendering.pdf import PAGE_H_MM, PAGE_W_MM, content_hash, page_html, render


def rt(text, **ann):
    return [{"type": "text", "plain_text": text, "annotations": ann, "href": None}]


def blk(bid, t, text="", **extra):
    d = {"rich_text": rt(text)}
    d.update(extra)
    return {"id": bid, "type": t, t: d, "has_children": False}


# --- reader ---------------------------------------------------------------------------
class Endpoint:
    def __init__(self, **fns):
        self.__dict__.update(fns)


class FakeNotion:
    def __init__(self):
        self.updated = []
        self.children = {
            "inbox": [
                {"id": "c1", "type": "child_page", "child_page": {"title": "Sub"}},
                {"id": "x", "type": "link_to_page",
                 "link_to_page": {"type": "page_id", "page_id": "p2"}},
                {"id": "y", "type": "paragraph", "paragraph": {"rich_text": [
                    {"type": "mention", "plain_text": "P3",
                     "mention": {"type": "page", "page": {"id": "p3"}}},
                    {"type": "mention", "plain_text": "P2 again",
                     "mention": {"type": "page", "page": {"id": "p2"}}},
                ]}},
            ],
            "p2": [
                {"id": "t", "type": "toggle", "has_children": True,
                 "toggle": {"rich_text": rt("More")}},
            ],
            "t": [blk("inner", "paragraph", "hidden text")],
        }
        self.data_sources = Endpoint(
            retrieve=self._ds_retrieve, update=self._ds_update, query=self._ds_query
        )
        self.databases = Endpoint(
            retrieve=lambda database_id: {"data_sources": [{"id": "ds-1"}]}
        )
        self.pages = Endpoint(retrieve=self._page, update=self._page_update)
        self.blocks = Endpoint(children=Endpoint(list=self._list))

    def _ds_retrieve(self, data_source_id):
        if data_source_id != "ds-1".ljust(0) and not data_source_id.startswith("ds"):
            raise RuntimeError("404")
        return {"properties": {"Name": {"type": "title"}}}

    def _ds_update(self, data_source_id, properties):
        self.updated.append((data_source_id, sorted(properties)))

    def _ds_query(self, data_source_id, filter, page_size, start_cursor=None):
        assert filter["property"] == SEND_PROP
        return {"results": [self._page("p1")], "has_more": False}

    def _page(self, page_id):
        return {
            "object": "page", "id": page_id, "url": f"https://notion.so/{page_id}",
            "last_edited_time": "2026-11-28T10:00:00.000Z",
            "properties": {
                "Name": {"type": "title", "title": rt(f"Title {page_id}")},
                "Status": {"type": "status", "status": {"name": "Doing"}},
                "Empty": {"type": "rich_text", "rich_text": []},
                SEND_PROP: {"type": "checkbox", "checkbox": True},
            },
        }

    def _page_update(self, page_id, properties):
        return {"last_edited_time": "2026-11-28T10:05:00.000Z"}

    def _list(self, block_id, page_size, start_cursor=None):
        return {"results": [dict(b) for b in self.children.get(block_id, [])], "has_more": False}


def test_notion_id_from_urls():
    raw = "0123456789ab4cdef0123456789abcde"
    want = "01234567-89ab-4cde-f012-3456789abcde"
    assert notion_id(raw) == want
    assert notion_id(f"https://app.notion.com/p/Some-Title-{raw}?pvs=4") == want
    assert notion_id(want) == want
    with pytest.raises(ValueError):
        notion_id("not an id")


def test_ensure_schema_resolves_database_and_adds_columns():
    n = FakeNotion()
    added = NotionReader(n).ensure_send_schema("0123456789ab4cdef0123456789abcde")
    assert added == ["Send to Supernote", "Sent to Supernote"]
    assert n.updated[0][0] == "ds-1"


def test_inbox_collects_children_links_and_mentions_once():
    r = NotionReader(FakeNotion())
    assert [c.page_id for c in r.inbox("0123456789ab4cdef0123456789abcde")] == []  # empty page
    r.client.children["01234567-89ab-4cde-f012-3456789abcde"] = r.client.children["inbox"]
    got = r.inbox("0123456789ab4cdef0123456789abcde")
    assert [c.page_id for c in got] == ["c1", "p2", "p3"]
    assert got[0].via == "inbox" and not got[0].has_sent_prop


def test_inbox_skips_a_page_it_cannot_read():
    n = FakeNotion()
    n.children["01234567-89ab-4cde-f012-3456789abcde"] = n.children["inbox"]
    good = n._page

    def page(page_id):
        if page_id == "p2":
            raise RuntimeError("Could not find page with ID: p2. Make sure ... shared")
        return good(page_id)

    n.pages = Endpoint(retrieve=page, update=n._page_update)
    r = NotionReader(n)
    with pytest.raises(RuntimeError):
        r.inbox("0123456789ab4cdef0123456789abcde")
    errors: list[str] = []
    got = r.inbox("0123456789ab4cdef0123456789abcde", errors)
    assert [c.page_id for c in got] == ["c1", "p3"]
    assert len(errors) == 1 and "p2" in errors[0] and "Connections" in errors[0]


def test_fetch_expands_children_and_skips_send_columns():
    doc = NotionReader(FakeNotion()).fetch("p2")
    assert doc.title == "Title p2"
    assert doc.properties == [("Status", "Doing")]
    assert doc.blocks[0]["children"][0]["id"] == "inner"


def test_page_properties_formats():
    page = {"properties": {
        "Tags": {"type": "multi_select", "multi_select": [{"name": "a"}, {"name": "b"}]},
        "When": {"type": "date", "date": {"start": "2026-12-01", "end": None}},
        "Done": {"type": "checkbox", "checkbox": False},
    }}
    assert page_properties(page) == [("Tags", "a, b"), ("When", "2026-12-01")]


# --- rendering ------------------------------------------------------------------------
def sample_doc(text="Body"):
    blocks = [
        blk("h", "heading_1", "Plan"),
        blk("p", "paragraph", text),
        blk("t1", "to_do", "Done thing", checked=True),
        blk("t2", "to_do", "Open thing", checked=False),
        blk("n1", "numbered_list_item", "first"),
        blk("n2", "numbered_list_item", "second"),
        blk("c", "code", "x = 1 < 2", language="python"),
        {"id": "tb", "type": "table", "table": {"has_column_header": True}, "children": [
            {"id": "r1", "type": "table_row", "table_row": {"cells": [rt("A"), rt("B")]}},
            {"id": "r2", "type": "table_row", "table_row": {"cells": [rt("1"), rt("2")]}},
        ]},
        {"id": "img", "type": "image", "image": {"type": "external",
                                                 "external": {"url": "https://x/i.png"}}},
    ]
    return PageDoc("page-1", "Trip <plan>", "", "2026-11-28T10:00:00.000Z",
                   [("Status", "Doing")], blocks)


def test_html_escapes_and_structures():
    markup, snap = page_html(sample_doc())
    assert "Trip &lt;plan&gt;" in markup
    assert "x = 1 &lt; 2" in markup
    assert markup.count("<ol>") == 1 and "☑" in markup and "☐" in markup
    assert 'id="b-p"' in markup and 'id="b-r2"' in markup
    assert ["p", "paragraph", "Body"] in snap
    assert "notion-page=page-1" in markup


def test_hash_ignores_edit_time_but_not_content():
    a = sample_doc()
    b = sample_doc()
    b.last_edited = "2026-11-29T10:00:00.000Z"
    assert content_hash(page_html(a)[0]) == content_hash(page_html(b)[0])
    assert content_hash(page_html(a)[0]) != content_hash(page_html(sample_doc("Other"))[0])


def test_render_pdf_size_and_block_map():
    seen = []

    def offline(url):
        seen.append(url)

    out = render(sample_doc(), fetch=offline)
    assert seen == ["https://x/i.png"]
    assert out.pdf.startswith(b"%PDF")
    assert out.pages == 2  # content + Notes page
    ids = [row[0] for row in out.page_map[1]]
    assert ids.index("h") < ids.index("p") < ids.index("c")
    import io

    from pypdf import PdfReader

    box = PdfReader(io.BytesIO(out.pdf)).pages[0].mediabox
    mm = 25.4 / 72
    assert abs(float(box.width) * mm - PAGE_W_MM) < 0.5
    assert abs(float(box.height) * mm - PAGE_H_MM) < 0.5


# --- Drive OAuth helpers --------------------------------------------------------------
CLIENT = {"installed": {"client_id": "cid", "client_secret": "sec"}}


def test_load_client_from_file_and_base64(tmp_path):
    import base64

    f = tmp_path / "c.json"
    f.write_text(json.dumps(CLIENT))
    assert w.load_client(str(f))["client_id"] == "cid"
    b64 = base64.b64encode(json.dumps(CLIENT).encode()).decode()
    assert w.load_client(None, b64)["client_secret"] == "sec"
    assert w.load_client(str(tmp_path / "missing.json")) is None


def test_auth_round_trip(tmp_path):
    url, pending = w.start_auth(CLIENT["installed"])
    assert "drive.file" in url and "code_challenge=" in url and "access_type=offline" in url
    pasted = f"http://127.0.0.1:8765/inkbridge?state={pending['state']}&code=4/abc&scope=x"
    assert w.parse_pasted(pasted, pending["state"]) == "4/abc"
    with pytest.raises(ValueError):
        w.parse_pasted(pasted.replace(pending["state"], "old"), pending["state"])
    with pytest.raises(ValueError):
        w.parse_pasted("http://127.0.0.1:8765/inkbridge?error=access_denied&code=", None)

    class Resp:
        status_code = 200

        def json(self):
            return {"refresh_token": "rt", "scope": w.SCOPE}

    sent = {}

    def post(url, data, timeout):
        sent.update(data)
        return Resp()

    token = w.finish_auth(CLIENT["installed"], "4/abc", pending["verifier"], post=post)
    assert sent["code_verifier"] == pending["verifier"]
    store = w.TokenStore(tmp_path / "t.json")
    store.save(token)
    assert store.load()["refresh_token"] == "rt"
    assert (tmp_path / "t.json").stat().st_mode & 0o077 == 0


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, timeout=None, **kw):
        self.calls.append((method, url, kw))
        return self.responses.pop(0)

    def get(self, url, params=None, timeout=None):
        self.calls.append(("GET", url, {"params": params}))
        return self.responses.pop(0)


class R:
    def __init__(self, status, data=None):
        self.status_code = status
        self._data = data or {}
        self.content = json.dumps(self._data).encode()
        self.text = self.content.decode()

    def json(self):
        return self._data


def test_writer_upload_is_multipart_pdf():
    s = FakeSession([R(200, {"id": "f1"})])
    out = w.DriveWriter(s).upload("folder", "A.pdf", b"%PDF-1", {"inkbridge_page": "p"})
    method, url, kw = s.calls[0]
    assert out["id"] == "f1" and method == "POST" and "upload/drive/v3/files" in url
    assert kw["params"]["uploadType"] == "multipart"
    assert b'"parents": ["folder"]' in kw["data"] and b"%PDF-1" in kw["data"]


def test_writer_get_treats_trash_and_404_as_gone():
    s = FakeSession([R(404), R(200, {"id": "f", "trashed": True}), R(200, {"id": "f"})])
    wr = w.DriveWriter(s)
    assert wr.get("f") is None and wr.get("f") is None and wr.get("f") == {"id": "f"}


def test_annotation_names_unknown_when_folder_not_shared():
    assert w.annotation_names(FakeSession([R(404)]), "folder") is None
    s = FakeSession([R(200, {"id": "folder"}), R(200, {"files": [{"name": "A.pdf.mark"}]})])
    assert w.annotation_names(s, "folder") == {"A.pdf.mark"}


def test_drive_page_without_client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("INKBRIDGE_DB_PATH", str(tmp_path / "s.db"))
    monkeypatch.setenv("INKBRIDGE_OPTIONS_FILE", str(tmp_path / "none.json"))
    monkeypatch.setenv("INKBRIDGE_GOOGLE_OAUTH_CLIENT", str(tmp_path / "missing.json"))
    from inkbridge.api.app import app

    c = TestClient(app)
    assert "google-oauth-client.json" in c.get("/drive").text
    (tmp_path / "c.json").write_text(json.dumps(CLIENT))
    monkeypatch.setenv("INKBRIDGE_GOOGLE_OAUTH_CLIENT", str(tmp_path / "c.json"))
    page = c.get("/drive").text
    assert "accounts.google.com" in page and "/drive/finish" in page
    assert 'method="post"' in page
    bad = c.post("/drive/finish", data={"url": "http://127.0.0.1:8765/inkbridge?state=x&code=y"})
    assert bad.status_code == 400 and "older attempt" in bad.text


def _test_font() -> bytes:
    from inkbridge.fonts import handwriting as h
    from tests.unit.test_handwriting_font import _written_pages

    return h.build_font(_written_pages(), family="Test Hand")[0]


def test_render_with_handwriting_font_embeds_it_and_keeps_the_hash():
    import io

    from pypdf import PdfReader

    font = _test_font()
    plain = render(sample_doc(), fetch=lambda u: None)
    hand = render(sample_doc(), fetch=lambda u: None, font=font)
    assert plain.content_hash == hand.content_hash  # turning it on doesn't resend pages

    def fonts(pdf: bytes) -> set[str]:
        names = set()
        for page in PdfReader(io.BytesIO(pdf)).pages:
            for f in (page["/Resources"].get("/Font") or {}).values():
                names.add(str(f.get_object()["/BaseFont"]))
        return names

    assert any("InkBridge-Hand" in n for n in fonts(hand.pdf))
    assert not any("InkBridge-Hand" in n for n in fonts(plain.pdf))


def test_broken_font_falls_back_to_typed_text():
    out = render(sample_doc(), fetch=lambda u: None, font=b"not a font")
    assert out.pages >= 1


def test_font_loader_off_and_bad_file(tmp_path):
    from dataclasses import replace

    from inkbridge.config import Settings as _S
    from inkbridge.runtime import handwriting_font_loader

    def Settings(**kw):
        return replace(_S.from_env(), **kw)

    assert handwriting_font_loader(Settings(handwriting=False, handwriting_font="x"))() is None
    bad = tmp_path / "f.otf"
    bad.write_bytes(b"nope")
    assert handwriting_font_loader(Settings(handwriting=True, handwriting_font=str(bad)))() is None
    good = tmp_path / "g.otf"
    good.write_bytes(_test_font())
    loaded = handwriting_font_loader(Settings(handwriting=True, handwriting_font=str(good)))()
    assert loaded and loaded[:4] == b"OTTO"


def test_unlink_removes_only_lines_that_just_link_the_page():
    n = FakeNotion()
    deleted = []
    n.blocks.delete = lambda block_id: deleted.append(block_id)
    n.children["01234567-89ab-4cde-f012-3456789abcde"] = n.children["inbox"] + [
        {"id": "z", "type": "paragraph", "has_children": False, "paragraph": {"rich_text": [
            {"type": "mention", "plain_text": "P4",
             "mention": {"type": "page", "page": {"id": "p4"}}}]}},
        {"id": "w", "type": "paragraph", "has_children": False, "paragraph": {"rich_text": [
            {"type": "text", "plain_text": "read "},
            {"type": "mention", "plain_text": "P5",
             "mention": {"type": "page", "page": {"id": "p5"}}}]}},
    ]
    r = NotionReader(n)
    r.inbox("0123456789ab4cdef0123456789abcde")
    assert r.unlink("c1") == 0  # a sub-page of the inbox stays
    assert r.unlink("p2") == 1 and deleted == ["x"]  # the link_to_page line
    assert r.unlink("p4") == 1 and deleted[-1] == "z"  # a line holding only the mention
    assert r.unlink("p5") == 0  # a mention inside other text stays
    assert r.unlink("p3") == 0  # shares its line with another mention
