"""Things going wrong around a sync: failures midway, a ticked box, conflict copies, requests
that can't be done. Everything here is synthetic."""

from __future__ import annotations

import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from supernote.notebook import load

from inkbridge.adapters.notion.publisher import NotionPublisher
from inkbridge.adapters.supernote import strokes as S
from inkbridge.adapters.supernote.rewrite import PageMarks, replace_ink, restore_page
from inkbridge.ai.layout import ClaudeLayout
from inkbridge.ai.transcriber import ClaudeTranscriber
from inkbridge.api import app as api
from inkbridge.models import NotebookFile, PageRecord, Transcript
from inkbridge.storage.state import StateStore
from inkbridge.sync.engine import _same_but_remark, _same_task, conflict_copies
from inkbridge.sync.lock import PASS
from inkbridge.sync.retry import Backoff

from . import test_page_moves as moves
from .test_annotations import _auto_setup
from .test_cleanup import DriveNotebooks, _line, _notebook, _pass, _setup
from .test_page_moves import _by_key, _engine, _start


@pytest.fixture
def tablet(monkeypatch):
    """Notebooks as plain lists of (page, ink), as in test_page_moves."""
    monkeypatch.setattr(moves.engine_mod, "parse_notebook", moves._parse)
    monkeypatch.setattr(moves.engine_mod, "render_page_png", lambda nb, i: b"png")


class ApiError(RuntimeError):
    def __init__(self, text, status_code):
        super().__init__(text)
        self.status_code = status_code
        self.status = status_code


# --- records in Notion -------------------------------------------------------------------
def test_an_update_that_fails_midway_is_finished_next_time(tablet, publisher, transcriber):
    src, eng = _start(publisher, transcriber)
    eng.retry_delay = 0
    src.notebooks["Other.note"] = ("FO", [("P9", "new ink")])
    whole = publisher.update

    def half(pid, *a, **k):
        publisher.pages[pid].update(text="", last_edited=publisher._tick())  # blocks deleted
        raise ApiError("bad request", 400)

    publisher.update = half
    assert eng.run().errors == 1
    publisher.update = whole
    eng.state.db.execute("UPDATE files SET retry_at = NULL, fingerprint = ''")
    again = eng.run()
    assert (again.updated, again.conflicts) == (1, 0)
    assert publisher.pages[_by_key(publisher)["FO:P9"]]["text"] == "# Page 1"


def test_a_ticked_box_is_not_an_edit(tablet, publisher, transcriber):
    src, eng = _start(publisher, transcriber)
    pid = _by_key(publisher)["FO:P9"]
    publisher.unedited = lambda nid, page, text: publisher.pages[nid]["text"] == text
    src.notebooks["Other.note"] = ("FO", [("P9", "v2")])
    publisher.user_edits(pid)  # only the edit time moves, as when a box is ticked
    assert (s := eng.run()).updated == 1 and s.conflicts == 0
    publisher.user_edits(pid)
    publisher.pages[pid]["text"] = "the owner's words"
    src.notebooks["Other.note"] = ("FO", [("P9", "v3")])
    assert (s := eng.run()).updated == 0 and s.conflicts == 1
    assert publisher.pages[pid]["text"] == "the owner's words"


MD = ("# Plan\n\nSome **bold** words\n- ? Who pays\n- [x] Call Sam\n- ~~gone~~ kept\n"
      "1. first\n\n*Star* line")
PAGE = PageRecord("F1", "My Notebook", "My Notebook.note", "P1", 0, (), ("plan",), None, "h")


class NotionPage:
    """One record as Notion gives it back, made from what the publisher writes."""

    def __init__(self, keywords=("plan",)):
        self.pub = NotionPublisher(self, "ds")
        self.pub._title_prop = "Name"
        t = Transcript(MD, "claude")
        self.props = self._read(self.pub._properties(PAGE, t))
        self.props["Keywords"] = {"multi_select": [{"name": k} for k in keywords]}
        self.body = [self._block(b) for b in self.pub._children(PAGE, t, "up1")]
        self.pages = SimpleNamespace(retrieve=lambda page_id: {"properties": self.props})
        self.blocks = SimpleNamespace(children=SimpleNamespace(
            list=lambda **k: {"results": self.body, "has_more": False}))

    def _runs(self, runs):
        plain = {"bold": False, "italic": False, "strikethrough": False, "underline": False,
                 "code": False, "color": "default"}
        return [{"type": "text", "plain_text": r["text"]["content"], "href": None,
                 "text": {**r["text"], "link": None},
                 "annotations": {**plain, **r.get("annotations", {})}} for r in runs]

    def _read(self, props):
        out = {}
        for name, p in props.items():
            kind = next(iter(p))
            out[name] = {kind: self._runs(p[kind])} if kind in ("title", "rich_text") else dict(p)
        return out

    def _block(self, b):
        kind = b["type"]
        body = dict(b[kind])
        if "rich_text" in body:
            body = {**body, "rich_text": self._runs(body["rich_text"]), "color": "default"}
        return {"id": "b", "type": kind, "has_children": False, kind: body}


def test_unedited_tells_a_tick_from_an_edit():
    page = NotionPage()
    assert page.pub.unedited("n1", PAGE, MD)

    def edited(change, **kw):
        p = NotionPage(**kw)
        change(p)
        return not p.pub.unedited("n1", PAGE, MD)

    first = next(i for i, b in enumerate(page.body) if b["type"] == "paragraph")
    assert edited(lambda p: p.body[first]["paragraph"]["rich_text"][0].update(plain_text="Other "))
    assert edited(lambda p: p.body[first]["paragraph"]["rich_text"][0]["annotations"].update(bold=True))
    assert edited(lambda p: p.body.insert(0, dict(p.body[first])))
    assert edited(lambda p: p.body.pop())
    assert edited(lambda p: p.props["Name"]["title"][0].update(plain_text="Renamed"))
    assert edited(lambda p: next(b for b in p.body if b["type"] == "to_do")["to_do"].update(
        checked=False))
    assert edited(lambda p: p.props["Open questions"]["rich_text"][0].update(plain_text="x"))
    page.props["Open questions"]["rich_text"][0].update(plain_text="✓ Who pays")
    assert page.pub.unedited("n1", PAGE, MD, closed={"who pays"})  # ticked on a weekly review
    assert not page.pub.unedited("n1", PAGE, MD)  # the owner's own ✓
    assert edited(lambda p: p.props.update(Starred={"checkbox": True}))
    assert edited(lambda p: None, keywords=("plan", "added in Notion"))


def test_check_words_fit_in_notion():
    words = " ".join(f"word{i} [?]" for i in range(600))
    props = NotionPage().pub._properties(PAGE, Transcript(words, "claude"))
    assert len(props["Check words"]["rich_text"][0]["text"]["content"]) == 2000


def test_a_deleted_tasks_row_stops_nothing():
    def gone(**kw):
        raise ApiError("Can't edit block that is archived.", 400)

    pub = NotionPublisher(SimpleNamespace(pages=SimpleNamespace(update=gone, retrieve=gone)), "ds")
    pub._tasks_title = "Task"
    pub.set_task_done("t1", True)
    assert pub.task_state("t1") is None

    def refused(**kw):
        raise ApiError("bad value", 400)

    pub.client.pages.update = refused
    with pytest.raises(ApiError):
        pub.set_task_done("t1", True)


# --- conflict copies and files that are gone ----------------------------------------------
def test_conflict_copies_are_only_those_beside_their_notebook():
    paths = ["Work/Plan.note", "Work/Plan_CONFLICT_20261224_032610.note",
             "Plan_CONFLICT_20261224_032610.note", "Work/Conflict.note"]
    assert conflict_copies(paths) == {"Work/Plan_CONFLICT_20261224_032610.note"}


def test_a_conflict_copy_is_not_synced(tablet, publisher, transcriber):
    src, eng = _start(publisher, transcriber)
    copy = "Journal_CONFLICT_20261224_032610.note"
    src.notebooks[copy] = ("FJ", [("P1", "other ink"), ("P7", "x")])
    s = eng.run()
    assert (s.created, s.updated, s.removed) == (0, 0, 0)
    assert json.loads(eng.state.get_meta()["conflict_copies"]) == [copy]
    assert set(_by_key(publisher)) == {"FJ:P1", "FJ:P2", "FJ:P3", "FO:P9"}
    del src.notebooks[copy]
    eng.run()
    assert not eng.state.get_meta()["conflict_copies"]


def test_a_notebook_replaced_on_drive_is_cleaned_in_its_new_file(publisher):
    drive = DriveNotebooks(_notebook(1))
    state, _ = _setup(publisher, drive)
    old = NotebookFile(None, "My Notebook.note", 1, 0, "drive-0", "old")
    state.file_done(old)
    state.db.execute("UPDATE files SET updated_at = '2026-01-01' WHERE source_id = 'drive-0'")
    assert [r["source_id"] for r in state.pending_cleanups()] == ["drive-1"]


def test_a_deleted_notebook_stops_being_reported_as_failing(tablet, publisher, transcriber):
    _, eng = _start(publisher, transcriber)
    eng.state.file_failed(NotebookFile(None, "Gone.note", 1, 0, "drive-gone", "x"), "boom")
    assert eng.state.failing_files()
    eng.run()
    assert not eng.state.failing_files()


# --- clean-up ------------------------------------------------------------------------------
def _tick(publisher, state, page_no=2):
    """The record of an unmarked page, its Clean up box ticked in Notion."""
    nid = next(pid for pid, p in publisher.pages.items()
               if p["text"].startswith(f"# Page {page_no}"))
    boxes = {nid}
    publisher.clean_requests = lambda: list(boxes)

    def untick(n):
        boxes.discard(n)
        publisher.pages[n]["last_edited"] = publisher._tick()
        return publisher.pages[n]["last_edited"]

    publisher.untick_clean = untick
    return nid, boxes


def test_a_box_that_cannot_be_done_is_unticked_not_retried_forever(publisher):
    drive = DriveNotebooks(_notebook(2))
    state, _ = _setup(publisher, drive)
    nid, boxes = _tick(publisher, state)
    key = state.sync_key_for(nid)
    state.save_page_text(key, state.get(key).content_hash, "half [illegible] page")
    p = _pass(state, publisher, drive)
    assert p.run().failed == 1 and not boxes
    assert p.run().failed == 0
    assert state.get(key).notion_last_edited == publisher.last_edited(nid)


def test_an_undo_box_that_cannot_be_done_is_unticked(publisher):
    drive = DriveNotebooks(_notebook(2))
    state, _ = _setup(publisher, drive)
    boxes = {next(pid for pid, p in publisher.pages.items() if p["text"].startswith("# Page 2"))}
    publisher.undo_requests = lambda: list(boxes)

    def untick(nid):
        boxes.discard(nid)
        return publisher.last_edited(nid)

    publisher.untick_undo = untick
    p = _pass(state, publisher, drive)
    p.run()
    assert not boxes and state.undo_counts() == {"failed": 1}


def test_newer_handwriting_is_not_replaced_by_the_older_text(publisher):
    """The record was edited in Notion, so the page's new ink was left out of state."""
    drive = DriveNotebooks(_notebook(1))
    state, _ = _setup(publisher, drive)
    nid = next(iter(publisher.pages))
    page_id = load(io.BytesIO(drive.data)).pages[0].page_id
    new = [_line(200, 300, 900, 1), _line(200, 500, 900, 2)]
    drive.data = replace_ink(drive.data, {page_id: (new, S.render(new))})
    publisher.user_edits(nid)
    from inkbridge.sync.engine import SyncEngine

    class Again:
        def transcribe(self, page, png):
            return Transcript("the newer words", "test")

    assert SyncEngine(drive, publisher, Again(), state).run().conflicts == 1
    before = drive.data
    p = _pass(state, publisher, drive)
    assert p.run().failed == 1 and drive.data == before  # nothing to read it with

    state.retry_cleanup(state.sync_key_for(nid))
    p.transcriber = Again()
    written = []
    write = p._write
    p._write = lambda nb, i, text, *a: written.append(text) or write(nb, i, text, *a)
    assert p.run().cleaned == 1 and written == ["the newer words"]


def test_a_busy_claude_does_not_fail_the_request_and_is_asked_less_often(publisher):
    drive = DriveNotebooks(_notebook(1))
    state, _ = _setup(publisher, drive)
    p = _pass(state, publisher, drive)
    calls = []

    def busy(*a):
        calls.append(1)
        raise ApiError("overloaded", 529)

    write, p._write = p._write, busy
    for _ in range(5):
        assert p.run().failed == 0
    assert len(calls) == 2  # once more at once, then after a wait
    p._write = write
    later = p.clock() + 301
    p.backoff.clock = lambda: later
    assert p.run().cleaned == 1


def test_backoff_doubles_and_resets():
    now = [0.0]
    b = Backoff(lambda: now[0])
    waits = []
    for _ in range(12):
        b.failed("k")
        waits.append(b._failed["k"][1] - now[0])
    assert waits[:4] == [0, 300, 600, 1200] and waits[-1] == 6 * 3600
    assert b.waiting("k")
    b.ok("k")
    assert not b.waiting("k")


def test_undo_puts_the_stars_back():
    data = _notebook(1)
    from supernote.notebook.author import NotebookAuthor

    author = NotebookAuthor.from_notebook(load(io.BytesIO(data)), upgrade_signature=False)
    star = "1000,1000,1200,1000,1200,1200,1000,1200,1100,900,1"
    author._notebook.pages[0].metadata.five_star = [star]
    data = author.to_bytes()
    page_id = load(io.BytesIO(data)).pages[0].page_id
    new = [_line(300, 700, 800, 1)]
    out = replace_ink(data, {page_id: (new, S.render(new))},
                      marks={page_id: PageMarks(stars=[(500, 500, 560, 560)])})
    assert list(load(io.BytesIO(out)).pages[0].metadata.five_star) != [star]
    back = restore_page(out, page_id, data)
    assert list(load(io.BytesIO(back)).pages[0].metadata.five_star) == [star]


def test_a_cleaned_page_can_be_undone_after_it_moves():
    state = StateStore(":memory:")
    old = PAGE
    state.upsert(old, "n1", "T", "test")
    state.record_cleaned(old.sync_key, old.sync_key, "replaced", "p1.zip")
    state.save_page_text(old.sync_key, "h", "text")
    new = replace(old, notebook_file_id="F2", notebook_rel_path="Other.note")
    state.save_page_text(new.sync_key, "h", "left over")
    state.rekey(old.sync_key, new)
    job = state.cleaned_for(new.sync_key)
    assert job["out_key"] == job["original_key"] == new.sync_key
    assert state.page_text(new.sync_key, "h") == "text"


def test_a_page_is_cleaned_again_once_its_notebook_is_no_longer_split():
    state = StateStore(":memory:")
    section = replace(PAGE, page_id="P1#0")
    state.upsert(section, "n-section", "T", "sections")
    state.save_split_page(PAGE, section.sync_key)
    state.delete_page(section.sync_key)
    state.upsert(PAGE, "n-page", "T", "test")
    state.request_cleanup(PAGE.sync_key, "h", "mark")
    assert [r["notion_page_id"] for r in state.pending_cleanups()] == ["n-page"]


# --- Claude's replies ------------------------------------------------------------------------
class Claude:
    def __init__(self, *replies, stop="end_turn"):
        self.replies, self.stop, self.asked = list(replies), stop, 0
        self.messages = self
        self.beta = SimpleNamespace(messages=self)

    def create(self, **kw):
        self.asked += 1
        text = self.replies.pop(0)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)],
                               stop_reason=self.stop, model="m")


ITEMS = [{"ids": [0, 1], "kind": "text", "text": "hello [?]"}, {"ids": [2], "kind": "drawing"}]


@pytest.mark.parametrize("reply", [
    json.dumps(ITEMS),
    f"Boxes [0] and [1] are words.\n{json.dumps(ITEMS)}\nBox [2] is an arrow.",
    f"{json.dumps(ITEMS[:1])}\nWait, box 2 is missing:\n{json.dumps(ITEMS)}",
])
def test_the_layout_is_read_whatever_is_written_around_it(reply):
    assert ClaudeLayout(client=Claude(reply)).label(b"", "") == ITEMS


def test_a_garbled_layout_is_asked_for_once_more():
    claude = Claude('[{"ids": [0, 1], "kind": "te', json.dumps(ITEMS))
    assert ClaudeLayout(client=claude).label(b"", "") == ITEMS
    with pytest.raises(ValueError):
        ClaudeLayout(client=Claude("sorry", "sorry")).label(b"", "")


def test_a_reply_cut_short_never_replaces_the_page():
    with pytest.raises(ValueError, match="cut short"):
        ClaudeLayout(client=Claude("# Half a pa", stop="max_tokens")).restructure("notes")
    t = ClaudeTranscriber(client=Claude("# Half a pa", stop="max_tokens")).transcribe(PAGE, b"")
    assert t.markdown == "# Half a pa\n\n[illegible]"  # clean-up refuses such a page


# --- tasks -------------------------------------------------------------------------------------
def test_same_task():
    assert _same_task("Email Dana the plan", "email Dana the plans")
    assert _same_task("Email Dana the plan", "Dana: email the plan")
    assert not _same_task("Call Sam", "Call Sara")
    assert not _same_task("Pay invoice 12", "Pay invoice 13")
    assert not _same_task("Email Dana", "Book the room")


def test_same_but_remark():
    assert _same_but_remark("Check results — should be on the list [?]", "Check results")
    assert _same_but_remark("Call Sam", "Call Sam (before lunch)")
    assert not _same_but_remark("Call Sam about lunch", "Call Sam")  # no break: other words
    assert not _same_but_remark("Email - Dana", "Email")  # one word says too little
    assert not _same_but_remark("Call Sam — then Dana", "Call Dana")


def test_a_line_split_by_a_restructure_keeps_one_task(publisher):
    state = StateStore(":memory:")
    eng = _engine(moves.TabletSource({}), publisher, None)
    eng.state = state
    publisher.task_state = lambda t: (publisher.tasks[t]["text"], publisher.tasks[t]["done"])
    publisher.reword_task = lambda tid, task_id, text: publisher.tasks[tid].update(
        id=task_id, text=text)

    def sync(md):
        eng._sync_tasks(PAGE, "n1", Transcript(md, "test"), SimpleNamespace(tasks=0))

    sync("- [ ] Check results — should be on the list\n- [ ] Check result")
    sync("- [ ] Check results\n  - Should be on the list\n- [ ] Check result")
    assert sorted(t["text"] for t in publisher.tasks.values()) == ["Check result", "Check results"]


def test_a_checkbox_read_differently_keeps_its_task(publisher):
    state = StateStore(":memory:")
    eng = _engine(moves.TabletSource({}), publisher, None)
    eng.state = state
    publisher.task_state = lambda t: (publisher.tasks[t]["text"], publisher.tasks[t]["done"])

    def reword(tid, task_id, text):
        publisher.tasks[tid].update(id=task_id, **({"text": text} if text else {}))

    publisher.reword_task = reword
    summary = SimpleNamespace(tasks=0)

    def sync(md):
        eng._sync_tasks(PAGE, "n1", Transcript(md, "test"), summary)

    sync("- [ ] Emial Dana the plan\n- [ ] Book the room")
    first = next(t for t, v in publisher.tasks.items() if v["text"].startswith("Emial"))
    state.set_todoist(publisher.tasks[first]["id"], "td1", "open")
    sync("- [ ] Email Dana the plan\n- [ ] Book the room")
    assert len(publisher.tasks) == 2 and publisher.tasks[first]["text"] == "Email Dana the plan"
    assert [r["todoist_id"] for r in state.todoist_tasks() if r["notion_page_id"] == first] == ["td1"]

    publisher.tasks[first]["text"] = "Send Dana the plan"  # renamed in Notion: kept
    sync("- [x] Email Dana the plans\n- [ ] Book the room")
    assert publisher.tasks[first]["text"] == "Send Dana the plan" and publisher.tasks[first]["done"]

    sync("- [ ] Email Dana the plan\n- [ ] Book the room")  # done before: a new task
    assert len(publisher.tasks) == 3


# --- pen edits ------------------------------------------------------------------------------------
def test_pen_edits_are_not_made_twice_when_notion_fails_midway(tmp_path):
    _, board, reader, ann = _auto_setup(tmp_path)
    one = reader.read
    reader.read = lambda image, regs: one(image, regs) + [
        replace(one(image, regs)[0], text="a second edit")]
    add, fail = board.add, [True]

    def flaky(**kw):
        if kw["proposed"] == "a second edit" and fail.pop():
            fail.append(False)
            raise ApiError("bad gateway", 502)
        return add(**kw)

    board.add = flaky
    assert ann.run().errors == 1
    calls = reader.calls
    s = ann.run()
    assert (s.errors, s.auto_applied) == (0, 1) and reader.calls == calls
    assert [a[2] for a in board.applied] == ["hiking at the river", "a second edit"]


def test_an_applied_edit_is_not_applied_again_when_its_row_cannot_be_updated(tmp_path):
    state, board, _, ann = _auto_setup(tmp_path)

    def down(*a, **k):
        raise ApiError("bad gateway", 502)

    board.set_status = down
    ann.run()
    ann.run()
    assert len(board.applied) == 1
    assert state.get_proposal("row1")["status"] == "Auto-applied"


# --- the app itself --------------------------------------------------------------------------------
def test_a_long_first_sync_is_not_a_hang(monkeypatch, tmp_path):
    monkeypatch.setenv("INKBRIDGE_DB_PATH", str(tmp_path / "s.db"))
    state = StateStore(tmp_path / "s.db")
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    state.set_meta(last_poll_at=old, last_ok_at=old, poll_seconds="60")
    client = TestClient(api.app)
    state.event("source", "error", "still failing")
    assert client.get("/health").status_code == 503
    state.event("F1:P1", "created")
    assert client.get("/health").status_code == 200


def test_a_request_waits_for_the_check_under_way(monkeypatch):
    import threading

    monkeypatch.setattr(api, "PASS", SimpleNamespace(
        acquire=lambda timeout: PASS.acquire(timeout=0.05), release=PASS.release))
    held, done = threading.Event(), threading.Event()

    def check():
        with PASS:
            held.set()
            done.wait(5)

    t = threading.Thread(target=check)
    t.start()
    held.wait(5)
    try:
        with pytest.raises(HTTPException) as e, api._alone():
            pass
        assert e.value.status_code == 409
    finally:
        done.set()
        t.join()
    with api._alone():
        pass


def test_old_history_is_dropped():
    state = StateStore(":memory:")
    state.start_run()
    state.event("k", "created")
    state.prune(datetime.now(UTC) + timedelta(days=60))
    assert not state.recent_runs() and state.last_progress()
    state.prune(datetime.now(UTC) + timedelta(days=200))
    assert state.last_progress() is None
