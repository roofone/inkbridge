import itertools

import pytest

from inkbridge.adapters.notion.reader import Candidate, PageDoc
from inkbridge.storage.state import StateStore
from inkbridge.sync.outbox import Outbox, file_stem, has_annotations, unique_name


def rt(text):
    return [{"type": "text", "plain_text": text, "annotations": {}, "href": None}]


class FakeReader:
    def __init__(self):
        self.pages = {}  # id -> {"title", "edited", "text"}
        self.ticked_ids = []
        self.schema_calls = 0
        self.fetches = 0
        self.marked = []
        self._clock = itertools.count(10)

    def add(self, pid, title, text):
        self.pages[pid] = {"title": title, "edited": self.tick(), "text": text}
        self.ticked_ids.append(pid)

    def tick(self):
        return f"2026-11-28T10:{next(self._clock):02d}:00.000Z"

    def edit(self, pid, text=None):
        p = self.pages[pid]
        p["edited"] = self.tick()
        if text is not None:
            p["text"] = text

    def ensure_send_schema(self, ref):
        self.schema_calls += 1
        return []

    def ticked(self, ref):
        return [
            Candidate(pid, self.pages[pid]["title"], self.pages[pid]["edited"], "checkbox", True)
            for pid in self.ticked_ids
        ]

    def inbox(self, ref, errors=None):
        return []

    def fetch(self, pid):
        self.fetches += 1
        p = self.pages[pid]
        block = {"id": f"{pid}-b1", "type": "paragraph", "paragraph": {"rich_text": rt(p["text"])}}
        return PageDoc(pid, p["title"], "", p["edited"], [], [block])

    def mark_sent(self, pid, when):
        self.marked.append(pid)
        self.edit(pid)  # writing the date is itself an edit in Notion
        return self.pages[pid]["edited"]


class FakeWriter:
    def __init__(self):
        self.files = {}  # id -> {"name", "parent", "data", "props"}
        self.folders = {}
        self._ids = itertools.count(1)
        self.calls = []
        self.shared = []

    def get(self, fid):
        if fid in self.folders:
            return {"id": fid}
        f = self.files.get(fid)
        return None if f is None or f.get("trashed") else {"id": fid, "name": f["name"]}

    def create_folder(self, name):
        fid = f"folder-{next(self._ids)}"
        self.folders[fid] = name
        return {"id": fid, "webViewLink": f"https://drive/{fid}"}

    def share_read(self, fid, email):
        self.shared.append((fid, email))

    def names_in(self, folder):
        return {f["name"] for f in self.files.values() if f["parent"] == folder}

    def upload(self, folder, name, data, props):
        self.calls.append("upload")
        fid = f"file-{next(self._ids)}"
        self.files[fid] = {"name": name, "parent": folder, "data": data, "props": props}
        return {"id": fid}

    def replace(self, fid, data, props):
        self.calls.append("replace")
        self.files[fid].update(data=data, props=props)
        return {"id": fid}


def fake_render(doc, notes_page=True):
    from inkbridge.rendering.pdf import RenderedPdf, content_hash, page_html

    markup, snap = page_html(doc, notes_page)
    return RenderedPdf(b"%PDF " + doc.title.encode(), 2, content_hash(markup), {1: []}, snap)


@pytest.fixture
def env(tmp_path):
    reader, writer = FakeReader(), FakeWriter()
    state = StateStore(tmp_path / "s.db")
    marks: set[str] = set()

    def sa_names(folder):
        return {f["name"] for f in writer.files.values()} | marks

    ob = Outbox(reader, writer, state, ["db"], sa_names=sa_names, sa_email="sa@x",
                render=fake_render)
    return reader, writer, state, ob, marks


def test_first_send_creates_folder_and_pdf(env):
    reader, writer, state, ob, _ = env
    reader.add("p1", "Trip plan", "Pack bags")
    s = ob.run()
    assert (s.sent, s.errors) == (1, 0)
    (f,) = writer.files.values()
    assert f["name"] == "Trip plan.pdf"
    assert f["props"]["inkbridge_page"] == "p1"
    assert writer.shared == [(f["parent"], "sa@x")]
    assert state.get_meta()["send_folder_url"].startswith("https://drive/")
    assert reader.marked == ["p1"]
    row = state.get_sent("p1")
    assert row.status == "active" and row.version == 1
    assert state.sent_file(row.drive_file_id)["pdf_pages"] == 2


def test_unchanged_page_is_not_fetched_again(env):
    reader, writer, _, ob, _ = env
    reader.add("p1", "Trip plan", "Pack bags")
    ob.run()
    fetches = reader.fetches
    s = ob.run()  # the "Sent to Supernote" date edit must not cause a resend
    assert s.unchanged == 1 and reader.fetches == fetches
    assert writer.calls == ["upload"]


def test_edit_without_visible_change_skips_upload(env):
    reader, writer, _, ob, _ = env
    reader.add("p1", "Trip plan", "Pack bags")
    ob.run()
    reader.edit("p1")  # e.g. a property InkBridge doesn't print
    s = ob.run()
    assert s.unchanged == 1 and writer.calls == ["upload"]


def test_edit_replaces_pdf_in_place_when_not_annotated(env):
    reader, writer, state, ob, _ = env
    reader.add("p1", "Trip plan", "Pack bags")
    ob.run()
    reader.edit("p1", "Pack bags and passport")
    s = ob.run()
    assert s.updated == 1 and writer.calls == ["upload", "replace"]
    assert len(writer.files) == 1
    assert state.get_sent("p1").version == 2


def test_edit_makes_new_version_when_annotated(env):
    reader, writer, _, ob, marks = env
    reader.add("p1", "Trip plan", "Pack bags")
    ob.run()
    marks.add("Trip plan.pdf.mark")
    reader.edit("p1", "Pack bags and passport")
    s = ob.run()
    assert s.versioned == 1
    names = sorted(f["name"] for f in writer.files.values())
    assert names == ["Trip plan (v2).pdf", "Trip plan.pdf"]
    reader.edit("p1", "Third")
    marks.add("Trip plan (v2).pdf.mark")
    ob.run()
    assert "Trip plan (v3).pdf" in {f["name"] for f in writer.files.values()}


def test_unknown_annotation_state_never_overwrites(env, tmp_path):
    reader, writer, state, _, _ = env
    ob = Outbox(reader, writer, state, ["db"], sa_names=lambda f: None, render=fake_render)
    reader.add("p1", "Trip plan", "Pack bags")
    ob.run()
    reader.edit("p1", "changed")
    assert ob.run().versioned == 1
    assert "replace" not in writer.calls


def test_deleted_on_tablet_is_not_resent_until_chosen_again(env):
    reader, writer, state, ob, _ = env
    reader.add("p1", "Trip plan", "Pack bags")
    ob.run()
    fid = state.get_sent("p1").drive_file_id
    writer.files[fid]["trashed"] = True
    assert ob.run().removed == 1
    reader.edit("p1", "changed")
    s = ob.run()
    assert s.sent == 0 and writer.calls == ["upload"]
    reader.ticked_ids.remove("p1")  # untick
    ob.run()
    assert state.get_sent("p1").status == "released"
    reader.ticked_ids.append("p1")  # tick again
    assert ob.run().sent == 1
    assert state.get_sent("p1").version == 2


def test_notion_failure_does_not_release_pages(env):
    reader, _, state, ob, _ = env
    reader.add("p1", "Trip plan", "Pack bags")
    ob.run()

    def boom(ref):
        raise RuntimeError("Notion 404: not shared with the integration")

    reader.ticked = boom
    s = ob.run()
    assert s.errors == 1 and "not shared" in s.messages[0]
    assert state.get_sent("p1").status == "active"


def test_unreadable_inbox_link_skips_only_that_page(env):
    reader, writer, state, ob, _ = env
    reader.add("p1", "Trip plan", "Pack bags")
    ob.run()
    reader.pages["p2"] = {"title": "Notes", "edited": reader.tick(), "text": "Hi"}
    ob.inbox_page = "inbox"

    def inbox(ref, errors=None):
        errors.append("Linked page p9 isn't shared with the Notion integration.")
        return [Candidate("p2", "Notes", reader.pages["p2"]["edited"], "inbox", False)]

    reader.inbox = inbox
    reader.ticked_ids = []  # p1 no longer ticked, but the pass is incomplete
    s = ob.run()
    assert (s.sent, s.errors) == (1, 1) and "p9" in s.messages[0]
    assert {f["name"] for f in writer.files.values()} == {"Trip plan.pdf", "Notes.pdf"}
    assert state.get_sent("p1").status == "active"


def test_same_titles_get_distinct_files(env):
    reader, writer, _, ob, _ = env
    reader.add("p1", "Notes", "a")
    reader.add("p2", "Notes", "b")
    ob.run()
    assert sorted(f["name"] for f in writer.files.values()) == ["Notes (2).pdf", "Notes.pdf"]


def test_limit_caps_renders_per_pass(env):
    reader, writer, state, _, _ = env
    ob = Outbox(reader, writer, state, ["db"], limit=2, render=fake_render)
    for i in range(5):
        reader.add(f"p{i}", f"Page {i}", "x")
    assert ob.run().sent == 2
    assert ob.run().sent == 2


def test_names():
    assert file_stem('a/b: "c"?') == "a b c"
    assert file_stem("  ") == "Untitled"
    assert unique_name("x", {"x.pdf", "x (2).pdf"}) == "x (3).pdf"
    assert has_annotations("x.pdf", {"x.pdf.mark"})
    assert has_annotations("x.pdf", {"x.mark"})
    assert not has_annotations("x.pdf", {"x.pdf", "y.pdf.mark"})


def test_clear_inbox_unlinks_sent_inbox_pages(tmp_path):
    reader, writer = FakeReader(), FakeWriter()
    reader.pages["p1"] = {"title": "Note", "edited": reader.tick(), "text": "hi"}
    unlinked = []
    reader.inbox = lambda ref, errors=None: [
        Candidate("p1", "Note", reader.pages["p1"]["edited"], "inbox", False)]
    reader.unlink = lambda pid: unlinked.append(pid) or 1
    ob = Outbox(reader, writer, StateStore(tmp_path / "s.db"), [], inbox_page="inbox",
                render=fake_render, clear_inbox=True)
    assert ob.run().sent == 1 and unlinked == ["p1"]


def _inbox_page_sent_and_released(tmp_path, sa_names):
    reader, writer = FakeReader(), FakeWriter()
    reader.pages["p1"] = {"title": "Note", "edited": reader.tick(), "text": "at the lake"}
    inbox = ["p1"]
    reader.inbox = lambda ref, errors=None: [
        Candidate(p, "Note", reader.pages[p]["edited"], "inbox", False) for p in inbox]
    reader.unlink = lambda pid: inbox.remove(pid) or 1
    state = StateStore(tmp_path / "s.db")
    ob = Outbox(reader, writer, state, [], inbox_page="inbox", render=fake_render,
                clear_inbox=True, sa_names=sa_names)
    assert ob.run().sent == 1
    ob.run()
    assert state.get_sent("p1").status == "released"
    return reader, writer, state, ob


def test_an_unsure_mark_sends_a_released_page_once_more(tmp_path):
    reader, writer, state, ob = _inbox_page_sent_and_released(
        tmp_path, lambda folder: {"Note.pdf", "Note.pdf.mark"})
    reader.edit("p1", "at the river [?]")
    assert ob.run().versioned == 0  # an ordinary edit stays in Notion
    state.queue_resend("p1")
    assert ob.run().versioned == 1  # beside the annotated PDF, which stays
    assert {f["name"] for f in writer.files.values()} == {"Note.pdf", "Note (v2).pdf"}
    assert state.resends() == {} and state.get_sent("p1").via == "inbox"
    reader.edit("p1", "at the river")
    s = ob.run()
    assert (s.versioned, s.updated) == (0, 0)  # once only


def test_a_resend_is_dropped_when_the_tablet_copy_is_gone_or_keeps_failing(tmp_path):
    reader, writer, state, ob = _inbox_page_sent_and_released(tmp_path, lambda folder: set())
    fetch = reader.fetch

    def broken(pid):
        raise RuntimeError("Notion is down")

    reader.fetch = broken
    state.queue_resend("p1")
    for _ in range(4):
        assert ob.run().errors == 1
    assert state.resends() == {"p1": 4}
    ob.run()
    assert state.resends() == {}
    reader.fetch = fetch
    writer.files.clear()
    state.queue_resend("p1")
    assert ob.run().sent == 0 and state.resends() == {}
