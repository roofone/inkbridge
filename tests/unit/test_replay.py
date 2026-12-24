import io
import zipfile

import pytest
from fastapi.testclient import TestClient

from inkbridge.api.app import app
from inkbridge.models import Transcript
from inkbridge.sync.cleanup import CleanupPass
from inkbridge.sync.replay import ReplayError, first_archive, replay_note, unzip_note
from tests.unit.test_cleanup import FONT, _notebook


class Writes:
    def transcribe(self, page, png):
        return Transcript("# My page\n\nclean me\n[restructure]", "test")


def _cleanup():
    return CleanupPass(None, None, lambda: None, lambda: False, lambda: FONT)


def test_replay_runs_the_clean_up_in_memory():
    data = _notebook(1)
    before = bytes(data)
    out = replay_note(data, "My Notebook.note", Writes(), _cleanup())
    assert data == before  # nothing is changed
    assert out["style"] == "restructure"  # the page's own mark
    assert out["transcript"] == "# My page\n\nclean me"
    assert out["png_base64"]
    assert replay_note(data, "My Notebook.note", Writes(), _cleanup(), "layout")["style"] \
        == "layout"


def test_replay_uses_the_first_archive_not_an_undo():
    page = {"properties": {"Original": {"files": [
        {"name": "p3 undo.zip"}, {"name": "p3 20261219.png"}, {"name": "p3 20261219.zip"},
        {"name": "p3 20261220.zip"}]}}}
    assert first_archive(page) == "p3 20261219.zip"
    assert first_archive({"properties": {}}) is None


def test_unzip_needs_one_notebook():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("My Notebook.note", b"x")
    assert unzip_note(buf.getvalue()) == ("My Notebook.note", b"x")
    with pytest.raises(ReplayError):
        unzip_note(io.BytesIO(b"PK\x05\x06" + b"\0" * 18).getvalue())


def test_replay_endpoint_is_off_by_default(monkeypatch):
    monkeypatch.delenv("INKBRIDGE_DEV_REPLAY", raising=False)
    r = TestClient(app).post("/replay", json={"record": "abc"})
    assert r.status_code == 404


def test_a_posted_replay_puts_its_picture_on_the_scratch_page():
    from inkbridge.sync.replay import post_result

    class Blocks:
        def __init__(self):
            self.children = self
            self.sent = None

        def append(self, block_id, children):
            self.sent = (block_id, children)
            return {"results": [{"id": "h"}, {"id": "img"}] + [{"id": "c"}] * 9}

    class Pub:
        def __init__(self):
            self.client = type("C", (), {})()
            self.client.blocks = Blocks()

        def _upload_png(self, png, name):
            return "up1"

    pub = Pub()
    out = post_result(pub, "scratch", {"source": "My Notebook.note", "style": "layout",
                                       "transcript": "x" * 2500, "png_base64": "aGk="})
    assert "png_base64" not in out and out["image_block"] == "img"
    block_id, children = pub.client.blocks.sent
    assert block_id == "scratch" and children[1]["image"]["file_upload"]["id"] == "up1"


def test_transcript_replay_reads_the_records_scan_again(monkeypatch):
    from types import SimpleNamespace

    import httpx

    from inkbridge.sync.replay import replay_transcript

    got = []
    monkeypatch.setattr(httpx, "get", lambda url, **kw: got.append(url) or SimpleNamespace(
        content=b"png", raise_for_status=lambda: None))
    blocks = [{"id": "b0", "type": "paragraph", "paragraph": {}},
              {"id": "b1", "type": "image", "image": {"type": "external",
                                                      "external": {"url": "https://x.test/a"}}},
              {"id": "b2", "type": "image", "image": {"type": "file",
                                                      "file": {"url": "https://n.test/scan"}}}]
    client = SimpleNamespace(
        pages=SimpleNamespace(retrieve=lambda page_id: {"id": page_id}),
        blocks=SimpleNamespace(children=SimpleNamespace(
            list=lambda **kw: {"results": blocks, "has_more": False})))
    out = replay_transcript(SimpleNamespace(client=client), "rec", Writes())
    assert got == ["https://n.test/scan"]
    assert out == {"record": "rec", "transcripts": ["# My page\n\nclean me\n[restructure]"]}
