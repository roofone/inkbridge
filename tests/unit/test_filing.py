"""Filing sent Notion pages into a matching notebook (ADR 0014)."""

from __future__ import annotations

import hashlib
from datetime import datetime

import numpy as np
import pytest
from PIL import Image, ImageDraw
from supernote.notebook.author import NotebookAuthor

from inkbridge.adapters.notion.reader import KEEP_PDF, NOTEBOOK_PROP, Candidate, NotionReader
from inkbridge.adapters.supernote.append import append_pages, page_background
from inkbridge.adapters.supernote.loading import load_notebook
from inkbridge.adapters.supernote.mark import read_filed
from inkbridge.adapters.supernote.rewrite import RewriteError
from inkbridge.ai.annotations import Proposal
from inkbridge.ai.matcher import pick
from inkbridge.storage.state import StateStore
from inkbridge.sync.annotations import Annotations, DriveFolder
from inkbridge.sync.filing import FilingError, NotebookFiler, Wait
from inkbridge.sync.outbox import Outbox

from .test_annotations import FakeBoard
from .test_outbox import FakeReader, FakeWriter, fake_render


def _page(text="Printed page") -> Image.Image:
    img = Image.new("RGB", (1920, 2560), "white")
    ImageDraw.Draw(img).rectangle((200, 300, 1500, 340), fill="black")
    ImageDraw.Draw(img).text((200, 400), text, fill="black")
    return img


def _notebook(equipment="N5", pages=2) -> bytes:
    a = NotebookAuthor(equipment=equipment, seed=5)
    for _ in range(pages):
        a.add_page(background="ruled")
    a.add_title(0, rect=(100, 100, 300, 60), level=1)
    a.add_keyword(1, "Plan", rect=(100, 200, 200, 48))
    return a.to_bytes()


# --- the notebook file -----------------------------------------------------------------
def test_append_adds_pages_at_the_end_and_leaves_the_rest_alone():
    data = _notebook()
    out, ids = append_pages(data, [_page("one"), _page("two")])
    before, after = load_notebook(data), load_notebook(out)
    assert [p.page_id for p in after.pages] == [p.page_id for p in before.pages] + ids
    assert after.metadata.header.file_id == before.metadata.header.file_id
    assert all(p.style.startswith("user_inkbridge_") for p in after.pages[2:])
    assert after.pages[2].style != after.pages[3].style  # each picture its own template
    bg = page_background(after.pages[2])
    assert bg.size == (1920, 2560) and bg.getpixel((800, 320)) == (0, 0, 0)
    assert [t.page_number for t in after.titles] == [0]
    assert [k.page_number for k in after.keywords] == [1]


def test_append_refuses_other_tablets_and_wrong_sizes():
    with pytest.raises(RewriteError, match="Manta"):
        append_pages(_notebook("N6"), [_page()])
    with pytest.raises(RewriteError, match="size"):
        append_pages(_notebook(), [Image.new("RGB", (100, 100))])


def test_read_filed_returns_ink_and_background():
    out, ids = append_pages(_notebook(), [_page()])
    found = read_filed(out, set(ids))
    ink, bg = found[ids[0]]
    assert not ink.any()  # nothing written yet; the background isn't ink
    assert bg.getpixel((800, 320)) == (0, 0, 0)


# --- choosing the notebook ---------------------------------------------------------------
def test_pick_takes_only_listed_names():
    names = ["Work", "Journal"]
    assert pick('{"notebook": "work"}', names) == "Work"
    assert pick('Sure: {"notebook": null}', names) is None
    assert pick('{"notebook": "Other"}', names) is None
    assert pick("no idea", names) is None


class Matcher:
    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def match(self, title, text, names):
        self.calls += 1
        assert "Work" in names
        return self.answer


def _state(tmp_path):
    state = StateStore(tmp_path / "s.db")

    class Nb:
        def __init__(self, key, rel_path):
            self.key, self.rel_path, self.fingerprint = key, rel_path, "x"

    state.file_done(Nb("drive-work", "Note/Work.note"))
    state.file_done(Nb("drive-journal", "Note/Journal.note"))
    return state


class Doc:
    title = "Q3 plan"
    blocks = ()


def test_choose_order(tmp_path):
    state = _state(tmp_path)
    m = Matcher("Journal")
    f = NotebookFiler(state, lambda: None, lambda: True, matcher=m)
    msgs: list[str] = []
    assert f.choose(Doc, "work", None)["rel_path"] == "Note/Work.note"
    assert f.choose(Doc, KEEP_PDF, None) is None
    assert f.choose(Doc, "Nope", None, msgs)["rel_path"] == "Note/Journal.note"  # Claude
    assert "Nope" in msgs[0]
    m.calls = 0
    assert f.choose(Doc, None, "Note/Work.note")["rel_path"] == "Note/Work.note"
    assert f.choose(Doc, None, "") is None  # "" = sent as a PDF before
    assert m.calls == 0
    assert f.choose(Doc, None, None)["rel_path"] == "Note/Journal.note"
    assert m.calls == 1


# --- writing safely ------------------------------------------------------------------------
class DriveNotebook:
    def __init__(self, data, modified="2026-12-01T10:00:00+00:00"):
        self.data, self.modified = data, modified
        self.order: list[str] = []
        self.change_after_pin = False

    @property
    def md5(self):
        return hashlib.md5(self.data).hexdigest()

    def file_state(self, fid):
        self.order.append("check")
        return {"md5Checksum": self.md5, "modifiedTime": self.modified}

    def download(self, fid):
        return self.data

    def keep_revision(self, fid, md5):
        assert md5 == self.md5
        self.order.append("pin")
        if self.change_after_pin:
            self.data = self.data + b"x"
        return "rev-1"

    def overwrite(self, fid, data):
        self.order.append("overwrite")
        self.data = data
        return {}


def _filer(state, drive, now="2026-12-01T10:30:00+00:00", full=True, matcher=None):
    return NotebookFiler(state, lambda: drive, lambda: full, matcher=matcher, quiet_seconds=600,
                         clock=lambda: datetime.fromisoformat(now).timestamp())


WORK = {"source_id": "drive-work", "rel_path": "Note/Work.note"}


def test_file_pins_the_old_copy_then_writes(tmp_path):
    drive = DriveNotebook(_notebook())
    original = drive.data
    filed = _filer(_state(tmp_path), drive).file(WORK, [_page()])
    assert drive.order == ["check", "pin", "check", "overwrite"]
    assert filed.revision == "rev-1" and filed.key == f"filed:drive-work:{filed.page_ids[0]}"
    assert filed.file_id == load_notebook(original).metadata.header.file_id
    assert len(load_notebook(drive.data).pages) == 3


def test_file_waits_for_quiet_access_and_a_stable_file(tmp_path):
    state = _state(tmp_path)
    drive = DriveNotebook(_notebook())
    with pytest.raises(Wait):
        _filer(state, drive, now="2026-12-01T10:05:00+00:00").file(WORK, [_page()])
    with pytest.raises(Wait, match="full access"):
        _filer(state, drive, full=False).file(WORK, [_page()])
    drive.change_after_pin = True
    with pytest.raises(Wait):
        _filer(state, drive).file(WORK, [_page()])
    assert "overwrite" not in drive.order


def test_file_refuses_a_notebook_that_cant_take_pages(tmp_path):
    drive = DriveNotebook(_notebook("N6"))
    with pytest.raises(FilingError):
        _filer(_state(tmp_path), drive).file(WORK, [_page()])
    assert "overwrite" not in drive.order


# --- the send pass ------------------------------------------------------------------------
class ChoosingReader(FakeReader):
    def __init__(self):
        super().__init__()
        self.choice = {}
        self.schema_names = None

    def ensure_send_schema(self, ref, notebooks=None):
        self.schema_names = notebooks
        return []

    def ticked(self, ref):
        return [Candidate(pid, self.pages[pid]["title"], self.pages[pid]["edited"], "checkbox",
                          True, self.choice.get(pid)) for pid in self.ticked_ids]


def fake_raster(pdf, n, size):
    return _page(f"page {n}")


def _outbox(tmp_path, drive, matcher=None, now="2026-12-01T10:30:00+00:00"):
    state = _state(tmp_path)
    reader, writer = ChoosingReader(), FakeWriter()
    ob = Outbox(reader, writer, state, ["db"], render=fake_render, render_page=fake_raster,
                filer=_filer(state, drive, now=now, matcher=matcher))
    return state, reader, writer, ob


def test_page_goes_into_the_chosen_notebook(tmp_path):
    drive = DriveNotebook(_notebook())
    state, reader, writer, ob = _outbox(tmp_path, drive)
    reader.add("p1", "Q3 plan", "Ship it")
    reader.choice["p1"] = "Work"
    s = ob.run()
    assert (s.filed, s.sent) == (1, 0)
    assert reader.schema_names == ["Journal", "Work"]
    assert not writer.files and not writer.folders  # no PDF, no folder
    row = state.get_sent("p1")
    assert row.target == "Note/Work.note" and row.file_name == "Work.note"
    nb = load_notebook(drive.data)
    file_id = nb.metadata.header.file_id
    assert state.filed_page_ids(file_id) == {p.page_id for p in nb.pages[2:]}
    assert state.sent_file(row.drive_file_id)["pdf_pages"] == 2

    # Unchanged: nothing written again.
    assert ob.run().unchanged == 1 and drive.order.count("overwrite") == 1
    # Edited: a new version goes after the old one, which stays.
    reader.edit("p1", "Ship it Monday")
    assert ob.run().filed == 1
    assert len(load_notebook(drive.data).pages) == 6
    assert state.get_sent("p1").version == 2


def test_claude_match_or_pdf(tmp_path):
    drive = DriveNotebook(_notebook())
    state, reader, writer, ob = _outbox(tmp_path, drive, matcher=Matcher(None))
    reader.add("p1", "Groceries", "Milk")
    s = ob.run()
    assert (s.filed, s.sent) == (0, 1) and len(writer.files) == 1
    assert state.get_sent("p1").target == ""


def test_busy_notebook_waits_and_remembers_the_choice(tmp_path):
    drive = DriveNotebook(_notebook(), modified="2026-12-01T10:25:00+00:00")
    m = Matcher("Work")
    state, reader, _, ob = _outbox(tmp_path, drive, matcher=m)
    reader.add("p1", "Q3 plan", "Ship it")
    s = ob.run()
    assert s.waiting == 1 and "overwrite" not in drive.order
    assert state.get_sent("p1").status == "waiting"
    drive.modified = "2026-12-01T10:00:00+00:00"
    assert ob.run().filed == 1 and m.calls == 1  # matched once


def test_notebook_that_cant_take_pages_gets_a_pdf(tmp_path):
    drive = DriveNotebook(_notebook("N6"))
    _, reader, _, ob = _outbox(tmp_path, drive)
    reader.add("p1", "Q3 plan", "Ship it")
    reader.choice["p1"] = "Work"
    s = ob.run()
    assert (s.filed, s.sent) == (0, 1) and "sent as a PDF" in s.messages[0]


def test_ensure_send_schema_adds_notebook_options():
    class DS:
        def __init__(self):
            self.props = {"Name": {"type": "title"},
                          NOTEBOOK_PROP: {"type": "select",
                                          "select": {"options": [{"name": "Work"}]}}}
            self.updates = []

        def retrieve(self, data_source_id):
            return {"properties": self.props}

        def update(self, data_source_id, properties):
            self.updates.append(properties)

    class Client:
        data_sources = DS()

    r = NotionReader(Client())
    r._resolved["0" * 32] = "ds"
    r.ensure_send_schema("0" * 32, notebooks=["Work", "Journal"])
    opts = Client.data_sources.updates[0][NOTEBOOK_PROP]["select"]["options"]
    assert [o["name"] for o in opts] == ["Work", KEEP_PDF, "Journal"]


# --- marks on filed pages ------------------------------------------------------------------
class MetaSession:
    def __init__(self, md5="n1"):
        self.md5, self.calls = md5, []

    def get(self, url, params=None, timeout=None):
        self.calls.append(("GET", url, (params or {}).get("alt")))

        class R:
            status_code = 200
            content = b"notebook"

        r = R()
        r.json = lambda: {"id": "drive-work", "md5Checksum": self.md5}
        return r


class Reader:
    def __init__(self):
        self.calls = 0

    def read(self, image, regs):
        self.calls += 1
        return [Proposal(regs[0].block_id, "replace_text", "hiking at the river",
                         "lake → river", "high", [100, 200, 300, 260])]


def test_marks_on_filed_pages_become_proposed_edits(tmp_path):
    state = StateStore(tmp_path / "s.db")
    key = "filed:drive-work:P1"
    state.record_file(key, "page1", "Work.note", 1, "h", "t", 1,
                      {1: [["blk-1", 80.0]]}, [["blk-1", "paragraph", "hiking at the lake"]])
    state.record_filed(key, "drive-work", "F1", ["P1"])
    ink = np.zeros((2560, 1920), bool)
    ink[400:410, 100:500] = True
    seen = {}

    def read_filed(data, ids):
        seen["ids"] = ids
        return {"P1": (ink, _page())}

    session, board, reader = MetaSession(), FakeBoard(), Reader()
    ann = Annotations(DriveFolder(session), board, reader, state, "pages-ds",
                      read_filed=read_filed)
    s = ann.run()
    assert (s.files, s.proposed) == (1, 1) and seen["ids"] == {"P1"}
    assert board.rows[0]["source"] == "Work.note, page 1"
    # Same notebook checksum: not read again.
    assert ann.run().files == 0 and reader.calls == 1
    # Written elsewhere in the notebook, no new ink on the filed page: no model call.
    session.md5 = "n2"
    assert ann.run().proposed == 0 and reader.calls == 1
    assert {c[0] for c in session.calls} == {"GET"}


def test_sync_skips_filed_pages(tmp_path):
    from inkbridge.adapters.supernote.source import NotebookFile
    from inkbridge.ai.transcriber import Transcript
    from inkbridge.sync.engine import SyncEngine

    from ..conftest import FakePublisher

    data, ids = append_pages(_notebook(), [_page()])

    class Source:
        def list_notebooks(self):
            return iter([NotebookFile(None, "Work.note", len(data), 0, "drive-work",
                                      hashlib.md5(data).hexdigest())])

        def read_bytes(self, nb):
            return data

    class T:
        def transcribe(self, page, png):
            return Transcript("text", "test")

    state = StateStore(tmp_path / "s.db")
    state.record_filed("filed:drive-work:x", "drive-work",
                       load_notebook(data).metadata.header.file_id, ids)
    pub = FakePublisher()
    summary = SyncEngine(Source(), pub, T(), state).run()
    assert summary.created == 2  # the two notes pages, not the filed one


def test_filing_trashes_the_pages_old_pdfs_unless_annotated(tmp_path):
    drive = DriveNotebook(_notebook())
    state = _state(tmp_path)
    reader, writer = ChoosingReader(), FakeWriter()
    marks: set[str] = set()
    trashed = []

    def trash(fid):
        trashed.append(writer.files[fid]["name"])
        writer.files[fid]["trashed"] = True

    writer.trash = trash
    ob = Outbox(reader, writer, state, ["db"], render=fake_render, render_page=fake_raster,
                sa_names=lambda folder: {f["name"] for f in writer.files.values()} | marks,
                filer=_filer(state, drive))
    reader.add("p1", "Groceries", "Milk")
    reader.add("p2", "Plan", "Ship it")
    reader.choice.update(p1=KEEP_PDF, p2=KEEP_PDF)
    assert ob.run().sent == 2
    marks.add("Plan.pdf.mark")  # handwriting on the second one
    reader.choice.update(p1="Work", p2="Work")
    reader.edit("p1")
    reader.edit("p2")
    s = ob.run()
    assert s.filed == 2 and s.trashed == 1
    assert trashed == ["Groceries.pdf"]


def test_a_notebook_line_on_the_page_wins(tmp_path):
    from inkbridge.sync.filing import named_notebook

    def para(text):
        return {"type": "paragraph", "paragraph": {"rich_text": [{"plain_text": text}]}}

    assert named_notebook([para("Intro"), para("Notebook: Work")]) == "Work"
    assert named_notebook([para("supernote notebook:  **journal** ")]) == "journal"
    assert named_notebook([para("My notebook: is full")]) is None

    class Page:
        title = "Plan"
        blocks = (para("Notebook: work"),)

    m = Matcher("Journal")
    f = NotebookFiler(_state(tmp_path), lambda: None, lambda: True, matcher=m)
    assert f.choose(Page, None, None)["rel_path"] == "Note/Work.note" and m.calls == 0
    Page.blocks = (para("Notebook: PDF"),)
    assert f.choose(Page, None, None) is None and m.calls == 0
