from types import SimpleNamespace

from inkbridge.adapters.notion.preferences import (
    META_KEY,
    TITLE,
    Preferences,
    blocks_to_text,
    template_blocks,
)
from inkbridge.ai.annotations import ClaudeAnnotationReader


def _rt(text):
    return [{"plain_text": text}]


def _block(kind, text):
    return {"type": kind, kind: {"rich_text": _rt(text)}}


def test_template_reads_as_empty():
    blocks = [
        {"type": b["type"], b["type"]: {"rich_text": _rt(b[b["type"]]["rich_text"][0]["text"]["content"])}}
        for b in template_blocks()
    ]
    assert blocks_to_text(blocks) == ""


def test_text_keeps_headings_and_bullets_but_not_callouts():
    blocks = [
        _block("callout", "guide"),
        _block("heading_2", "About me"),
        _block("heading_2", "Handwriting"),
        _block("bulleted_list_item", "My 1 has a flag and a foot."),
        _block("heading_2", "Words"),
        _block("paragraph", ""),
        {"type": "image", "image": {}},
    ]
    assert blocks_to_text(blocks) == "## Handwriting\n- My 1 has a flag and a foot."


class FakeState:
    def __init__(self, meta=None):
        self.meta = dict(meta or {})

    def get_meta(self):
        return dict(self.meta)

    def set_meta(self, **kw):
        self.meta.update(kw)


def _client(children, created=None, retrieve=None):
    calls = []

    def list_children(block_id, **_):
        calls.append(("list", block_id))
        return {"results": children.get(block_id, []), "has_more": False}

    def create(**kw):
        calls.append(("create", kw))
        children[created] = []
        return {"id": created}

    def retrieve_page(page_id):
        if retrieve is None:
            raise RuntimeError("404")
        return retrieve

    client = SimpleNamespace(
        blocks=SimpleNamespace(children=SimpleNamespace(list=list_children)),
        pages=SimpleNamespace(create=create, retrieve=retrieve_page),
        data_sources=SimpleNamespace(
            retrieve=lambda data_source_id: {"parent": {"type": "page_id", "page_id": "home"}}
        ),
        databases=SimpleNamespace(retrieve=None),
    )
    return client, calls


def test_finds_page_by_title_and_remembers_it():
    children = {
        "home": [{"id": "pref", "type": "child_page", "child_page": {"title": TITLE}}],
        "pref": [_block("paragraph", "I write in English and Spanish.")],
    }
    client, calls = _client(children)
    state = FakeState()
    prefs = Preferences(client, "ds", state)
    assert prefs.text() == "I write in English and Spanish."
    assert state.meta[META_KEY] == "pref"
    assert not any(c[0] == "create" for c in calls)


def test_creates_page_when_missing_and_caches():
    clock = [0.0]
    client, calls = _client({"home": []}, created="new")
    prefs = Preferences(client, "ds", FakeState(), refresh=600, clock=lambda: clock[0])
    assert prefs.text() == ""
    created = [c[1] for c in calls if c[0] == "create"]
    assert created[0]["parent"] == {"type": "page_id", "page_id": "home"}
    n = len(calls)
    clock[0] = 100
    prefs.text()
    assert len(calls) == n  # cached
    clock[0] = 700
    prefs.text()
    assert len(calls) > n


def test_uses_remembered_page():
    children = {"kept": [_block("paragraph", "Name: Sam")]}
    client, calls = _client(children, retrieve={"id": "kept", "in_trash": False})
    prefs = Preferences(client, "ds", FakeState({META_KEY: "kept"}))
    assert prefs.text() == "Name: Sam"
    assert ("list", "home") not in calls


def test_keeps_last_text_when_notion_fails():
    clock = [0.0]
    children = {"kept": [_block("paragraph", "Name: Sam")]}
    client, _ = _client(children, retrieve={"id": "kept"})
    prefs = Preferences(client, "ds", FakeState({META_KEY: "kept"}), clock=lambda: clock[0])
    assert prefs.text() == "Name: Sam"

    def boom(**_):
        raise RuntimeError("down")

    client.blocks.children.list = boom
    clock[0] = 10_000
    assert prefs.text() == "Name: Sam"


def test_annotation_prompt_includes_preferences():
    reader = ClaudeAnnotationReader(client=object(), preferences=lambda: "Initials: S.")
    assert "<writer_preferences>\nInitials: S.\n</writer_preferences>" in reader.prompt("B1")
    assert "writer_preferences" not in ClaudeAnnotationReader(client=object()).prompt("B1")
