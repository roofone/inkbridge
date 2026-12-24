import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from inkbridge.adapters.notion.weekly import WeeklyBoard
from inkbridge.adapters.supernote.loading import load_notebook
from inkbridge.adapters.supernote.mark import read_filed
from inkbridge.storage.state import StateStore
from inkbridge.sync.filing import NotebookFiler
from inkbridge.sync.outbox import Outbox
from inkbridge.sync.watcher import Notifier, Watcher
from inkbridge.sync.weekly import NEW_ACTIONS, Weekly, event_line, last_due, same

MONDAY = datetime(2027, 1, 4, 9, 0, tzinfo=UTC)


class FakePublisher:
    def __init__(self):
        self.created = {}

    def create_task(self, task_id, text, done, source, notebook):
        self.created[task_id] = (text, done, source, notebook)
        return f"row-{task_id}"


class FakeBoard:
    def __init__(self):
        self.publisher = FakePublisher()
        self.actions = {}  # id -> {text, notebook, done}
        self.records = {}  # id -> record
        self.skip = (set(), set())
        self.pages = {}  # id -> blocks, None when trashed
        self.edited = {}

    def left_out(self):
        return self.skip

    def open_actions(self):
        return [{"id": k, **v} for k, v in self.actions.items() if not v["done"]]

    def margin_records(self):
        return [{"id": k, **v} for k, v in self.records.items()]

    def parent(self, known):
        return known or "parent"

    def create_page(self, parent, title, blocks):
        pid = f"week{len(self.pages) + 1}"
        self.pages[pid] = [
            {"id": f"{pid}-{n}", "type": b["type"],
             "text": "".join(r["text"]["content"] for r in b[b["type"]]["rich_text"]),
             "checked": False}
            for n, b in enumerate(blocks)
        ]
        return pid, [b["id"] for b in self.pages[pid]]

    def read_page(self, pid):
        return self.pages[pid]

    def set_action(self, task_id, *, done=None, text=None):
        if done is not None:
            self.actions[task_id]["done"] = done
        if text is not None:
            self.actions[task_id]["text"] = text

    def set_margin_line(self, rid, kind, old, new):
        lines = self.records[rid][kind]
        if old not in lines:
            return None
        lines[lines.index(old)] = new
        before = self.edited.get(rid, "t0")
        self.edited[rid] = "t1"
        return before, "t1"

    # test helpers
    def line(self, text, pid=None):
        return next(b for b in self.pages[pid or max(self.pages)] if b["text"] == text)

    def texts(self, pid=None):
        return [b["text"] for b in self.pages[pid or max(self.pages)]]


def record(notebook="Work", synced=MONDAY, **kinds):
    return {"notebook": notebook, "notebook_id": f"nb-{notebook}", "synced_at": synced.isoformat(),
            "decisions": [], "questions": [], "follow_ups": [], **kinds}


@pytest.fixture
def env(tmp_path):
    state, board = StateStore(tmp_path / "s.db"), FakeBoard()
    clock = SimpleNamespace(now=MONDAY)
    board.actions = {
        "a1": {"text": "Send the deck", "notebook": "Work", "done": False},
        "a2": {"text": "Book a table", "notebook": "Home", "done": False},
        "a3": {"text": "Old thing", "notebook": "Work", "done": True},
    }
    board.records = {
        "r1": record(questions=["Who signs off?"], follow_ups=["Ask Sam"], decisions=["Go in May"]),
        "r2": record(decisions=["Long ago"], synced=MONDAY - timedelta(days=30)),
    }
    return state, board, clock, Weekly(board, state, "monday", 5, now=lambda: clock.now)


def test_last_due():
    assert last_due(MONDAY, "monday", 5) == MONDAY.replace(hour=5)
    assert last_due(MONDAY, "monday", 10) == MONDAY.replace(hour=10) - timedelta(days=7)
    assert last_due(MONDAY, "friday", 5) == datetime(2027, 1, 1, 5, tzinfo=UTC)


def test_page_lists_open_items_by_notebook_once_a_week(env):
    _, board, clock, weekly = env
    assert weekly.create().created == 1
    texts = board.texts()
    actions = texts[texts.index("Open actions"):texts.index(NEW_ACTIONS)]
    assert actions == ["Open actions", "Home", "Book a table", "Work", "Send the deck"]
    assert "Who signs off?" in texts and "Ask Sam" in texts and "Go in May" in texts
    assert "Long ago" not in texts and "Old thing" not in texts
    clock.now += timedelta(days=6)
    assert weekly.create().created == 0
    clock.now += timedelta(days=1)
    assert weekly.create().created == 1
    assert "Go in May" not in board.texts()  # a decision is printed once
    assert "Ask Sam" in board.texts()  # still open


def test_left_out_notebooks(env):
    _, board, _, weekly = env
    board.skip = ({"nb-Work"}, {"Work"})
    weekly.create()
    assert "Book a table" in board.texts()
    assert not {"Send the deck", "Who signs off?", "Go in May"} & set(board.texts())


def test_tick_closes_the_original_and_untick_reopens(env):
    _, board, clock, weekly = env
    weekly.create()
    for t in ("Send the deck", "Ask Sam"):
        board.line(t)["checked"] = True
    assert weekly.collect().closed == 2
    assert board.actions["a1"]["done"] and not board.actions["a2"]["done"]
    assert board.records["r1"]["follow_ups"] == ["✓ Ask Sam"]
    assert weekly.collect().closed == 0
    # Read again from the tablet, the column loses its ✓; the item stays closed.
    board.records["r1"]["follow_ups"] = ["Ask Sam [?]"]
    clock.now += timedelta(days=7)
    weekly.create()
    assert "Ask Sam [?]" not in board.texts() and "Send the deck" not in board.texts()
    board.line("Send the deck", "week1")["checked"] = False
    assert weekly.collect().reopened == 1
    assert not board.actions["a1"]["done"]


def test_closed_elsewhere_is_not_reopened(env):
    _, board, _, weekly = env
    weekly.create()
    board.actions["a1"]["done"] = True
    assert weekly.collect().reopened == 0
    assert board.actions["a1"]["done"]


def test_our_edit_is_not_a_conflict_but_the_owners_is(env):
    state, board, _, weekly = env
    state.db.execute("INSERT INTO pages (sync_key, notebook_file_id, page_id, notebook_rel_path, "
                     "page_index, content_hash, notion_page_id, notion_last_edited, synced_at) "
                     "VALUES ('k1','f','p','n',0,'h','r1','t0','x')")
    weekly.create()
    board.line("Ask Sam")["checked"] = True
    weekly.collect()
    assert state.get("k1").notion_last_edited == "t1"
    state.set_last_edited("k1", "older than the owner's edit")
    board.line("Who signs off?")["checked"] = True
    weekly.collect()
    assert state.get("k1").notion_last_edited == "older than the owner's edit"


def test_corrected_wording_renames_and_a_flag_alone_does_not(env):
    _, board, _, weekly = env
    weekly.create()
    board.line("Send the deck")["text"] = "Send the draft"
    b = board.line("Book a table")
    b.update(text="Book a table [?]", checked=True)  # an unsure tick
    s = weekly.collect()
    assert (s.renamed, s.closed) == (1, 1)
    assert board.actions["a1"]["text"] == "Send the draft"
    assert board.actions["a2"] == {"text": "Book a table", "notebook": "Home", "done": True}


def test_pen_strike_closes_but_a_hand_deletion_does_not(env):
    state, board, _, weekly = env
    weekly.create()
    struck, removed = board.line("Send the deck"), board.line("Book a table")
    board.pages["week1"] = [b for b in board.pages["week1"] if b not in (struck, removed)]
    state.add_proposal("p1", "f", 1, "week1", struck["id"], "delete_block", "Send the deck")
    state.set_applied("p1", "Auto-applied", "", {}, "")
    weekly.collect()
    assert board.actions["a1"]["done"] and not board.actions["a2"]["done"]
    board.pages["week1"].append(struck)
    state.set_proposal("p1", "Undone")
    assert weekly.collect().reopened == 1


def test_deleted_page_closes_nothing(env):
    _, board, _, weekly = env
    weekly.create()
    board.pages["week1"] = None
    s = weekly.collect()
    assert (s.closed, s.errors) == (0, 0)


def test_new_actions_become_tasks_once(env):
    state, board, _, weekly = env
    weekly.create()
    page = board.pages["week1"]
    at = next(i for i, b in enumerate(page) if b["text"] == NEW_ACTIONS)
    page[at + 1]["text"] = "Call the bank"
    page.insert(at + 2, {"id": "added", "type": "paragraph", "text": "Renew passport",
                         "checked": False})
    page.append({"id": "note", "type": "paragraph", "text": "A stray note", "checked": False})
    assert weekly.collect().added == 2
    made = board.publisher.created
    assert [v[0] for v in made.values()] == ["Call the bank", "Renew passport"]
    assert all(v[2:] == (None, "Weekly review") for v in made.values())
    assert weekly.collect().added == 0
    assert len(state.todoist_tasks()) == 2  # so Todoist picks them up when it's on
    row = f"row-weekly:{page[at + 1]['id']}"
    board.actions[row] = {"text": "Call the bank", "notebook": "Weekly review", "done": False}
    page[at + 1]["checked"] = True
    weekly.collect()
    assert board.actions[row]["done"]


def test_copies_of_an_action_print_once_and_close_together(env):
    _, board, _, weekly = env
    board.actions["a4"] = {"text": "Send the deck [?]", "notebook": "Work", "done": False}
    weekly.create()
    assert "Send the deck [?]" not in board.texts()
    board.line("Send the deck")["checked"] = True
    weekly.collect()
    assert board.actions["a1"]["done"] and board.actions["a4"]["done"]


def _event(title, start, end, all_day=False, location=None):
    return SimpleNamespace(title=title, start=start, end=end, all_day=all_day, location=location)


def test_calendar_section_and_a_calendar_that_fails(env):
    _, board, _, weekly = env
    weekly.calendar = SimpleNamespace(events=lambda a, b: [
        _event("Standup", MONDAY, MONDAY + timedelta(minutes=30), location="Room 2")])
    weekly.create()
    assert "Mon Jan 4, 9 AM to 9:30 AM: Standup (Room 2)" in board.texts()

    def broken(a, b):
        raise RuntimeError("403")

    weekly.calendar = SimpleNamespace(events=broken)
    s = weekly.create(force=True)
    assert s.created == 1 and s.messages == ["calendar: 403"]


def test_event_line_all_day_hides_meeting_links():
    e = _event("Offsite", MONDAY.date(), MONDAY.date(), True, "https://meet.example.com/x")
    assert event_line(e) == "Mon Jan 4: Offsite"
    e = _event("Trip", MONDAY, MONDAY + timedelta(days=3), True)
    assert event_line(e) == "Mon Jan 4 to Wed Jan 6: Trip"


def test_same_ignores_marks_and_punctuation():
    assert same("Ask  Sam (?)") == same("ask Sam [?].") == "ask sam"


def _box(env, filing=True, full=True, marks=()):
    from tests.unit.test_filing import fake_raster
    from tests.unit.test_outbox import FakeReader, FakeWriter, fake_render

    state, _, _, weekly = env
    weekly.create()
    reader, writer = FakeReader(), FakeWriter()
    reader.pages["week1"] = {"title": "Weekly review 2026-01-05", "edited": "t", "text": "x"}

    def box(filing=filing, full=full):
        weekly.notebooks = filing
        filer = NotebookFiler(state, lambda: writer, lambda: full, notes_folder="note-folder")
        return Outbox(reader, writer, state, [], render=fake_render, render_page=fake_raster,
                      filer=filer if filing else None, extra=weekly.to_send,
                      sa_names=lambda _: writer.names_in("folder-1") | set(marks))

    return state, reader, writer, box


def test_sent_once_as_a_pdf_when_filing_is_off(env):
    _, reader, writer, box = _box(env, filing=False)
    assert box().run().sent == 1
    reader.edit("week1")  # ticks coming back edit the page
    s = box().run()
    assert (s.sent, s.updated, s.versioned) == (0, 0, 0) and len(writer.files) == 1


def test_goes_into_the_note_folder_as_its_own_notebook_once(env):
    state, reader, writer, box = _box(env)
    writer.files["mine"] = {"name": "Weekly review 2026-01-05.note", "parent": "note-folder"}
    assert box().run().filed == 1
    f = writer.files["file-1"]
    assert (f["name"], f["parent"]) == ("Weekly review 2026-01-05 (2).note", "note-folder")
    assert not writer.folders  # no PDF folder needed
    nb = load_notebook(f["data"])
    assert nb.metadata.header.apply_equipment == "N5" and len(nb.pages) == 2
    ids = {p.page_id for p in nb.pages}
    assert state.filed_page_ids(nb.metadata.header.file_id) == ids  # never synced as notes
    assert set(read_filed(f["data"], ids)) == ids
    assert state.filed_notebooks() == {"file-1": [state.get_sent("week1").drive_file_id]}
    reader.edit("week1")
    s = box().run()
    assert (s.filed, s.sent, s.errors) == (0, 0, 0) and len(writer.files) == 2

    # The notebook isn't offered as a place to file other pages.
    state.file_done(SimpleNamespace(key="file-1", rel_path=f["name"], fingerprint="x"))
    state.file_done(SimpleNamespace(key="w", rel_path="Work.note", fingerprint="x"))
    assert NotebookFiler(state, None, None).names() == ["Work"]


@pytest.mark.parametrize("annotated", [False, True])
def test_a_pdf_already_sent_moves_over_once(env, annotated):
    name = "Weekly review 2026-01-05.pdf"
    _, _, writer, box = _box(env, marks=[f"{name}.mark"] if annotated else [])
    writer.trashed = []
    writer.trash = writer.trashed.append
    assert box(filing=False).run().sent == 1
    assert box().run().filed == 1
    assert len(writer.trashed) == (0 if annotated else 1)  # handwriting stays
    assert box().run().filed == 0


def test_without_full_access_it_is_a_pdf_and_stays_one(env):
    _, _, writer, box = _box(env, full=False)
    s = box().run()
    assert (s.sent, s.filed, s.errors) == (1, 0, 0) and "full access" in s.messages[0]
    assert box(full=True).run().filed == 0 and len(writer.files) == 1


def test_a_sent_pdf_that_cant_move_is_left_alone(env):
    _, _, writer, box = _box(env)
    box(filing=False).run()
    assert box(full=False).run().filed == 0
    s = box(full=False).run()
    assert not s.messages and len(writer.files) == 1


def test_watcher_makes_before_sending_and_collects_after_marks(tmp_path):
    order = []
    ok = SimpleNamespace(messages=[], created=0, closed=0, reopened=0, renamed=0, added=0, errors=0)
    weekly = SimpleNamespace(create=lambda: order.append("create") or ok,
                             collect=lambda: order.append("collect") or ok)
    state = StateStore(tmp_path / "s.db")
    w = Watcher(None, state, 60, Notifier(None), outbox_factory=1, annotations_factory=1,
                weekly_factory=lambda: weekly)
    w._poll_notebooks = list
    w._poll_send = lambda: order.append("send") or []
    w._poll_annotations = lambda: order.append("marks") or []
    w.poll_once()
    assert order == ["create", "send", "marks", "collect"]


class FakeClient:
    """Just enough of notion-client for WeeklyBoard."""

    def __init__(self, page):
        self.page, self.updates = page, []
        self.pages = SimpleNamespace(retrieve=lambda page_id: self.page, update=self._update)

    def _update(self, page_id, **kw):
        self.updates.append(kw)


def test_margin_line_is_swapped_in_its_column():
    page = {"last_edited_time": "t0", "properties": {
        "Follow-ups": {"rich_text": [{"plain_text": "Ask Sam\nCall Jo"}]}}}
    client = FakeClient(page)
    board = WeeklyBoard(SimpleNamespace(client=client, last_edited=lambda pid: "t1"))
    assert board.set_margin_line("r", "follow_ups", "Call Jo", "✓ Call Jo") == ("t0", "t1")
    assert "Ask Sam\\n\\u2713 Call Jo" in json.dumps(client.updates)
    assert board.set_margin_line("r", "follow_ups", "Gone", "x") is None
