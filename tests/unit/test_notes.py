import json
from datetime import date, timedelta
from types import SimpleNamespace as NS

import pytest

from inkbridge.adapters.notion.notes import NotesBoard, is_notes, notes_block
from inkbridge.adapters.notion.reader import NotionReader
from inkbridge.ai.notes import ClaudeNoteReader, Note, Page
from inkbridge.storage.state import StateStore
from inkbridge.sync.notes import NotesPass

TODAY = date(2026, 12, 24)
PAGES = [
    Page("Kick-off", date(2026, 12, 1), "Launch is March 3", "https://www.notion.so/a"),
    Page("Review", date(2026, 12, 20), "- When is the launch?", "https://www.notion.so/b"),
]


# --- what Claude is asked, and what is kept of its answer ---------------------------------
class FakeClaude:
    """Answers each request in turn; keeps what it was asked."""

    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []
        self.beta = NS(messages=self)

    def create(self, **kw):
        self.calls.append(kw)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def found(*notes):
    base = {"line": "", "kind": "related", "text": "", "pages": [], "question": None}
    text = json.dumps({"notes": [{**base, **n} for n in notes]})
    return NS(stop_reason="end_turn", content=[NS(type="text", text=text)], usage=None)


def answer(text, *urls, stop="end_turn"):
    cited = [NS(url=u, title="Source") for u in urls]
    return NS(stop_reason=stop, usage=None, content=[
        NS(type="text", text="Let me look."),
        NS(type="web_search_tool_result"),
        NS(type="text", text=text, citations=cited),
    ])


def read(client, text="- When is the **launch**?", own=1):
    return ClaudeNoteReader(client=client, retry_delay=0).read(text, own, PAGES, TODAY)


def test_a_note_links_the_page_it_rests_on():
    client = FakeClaude(found(
        {"line": "When is the launch?", "text": "March 3, per the kick-off page.", "pages": [1]}))
    assert read(client) == [Note("When is the launch?", "March 3, per the kick-off page.",
                                 "related", (("Kick-off", "https://www.notion.so/a"),))]
    context, prompt = client.calls[0]["messages"][0]["content"]
    assert 'number="1" title="Kick-off" written="2026-12-01"' in context["text"]
    assert "number 2 above" in prompt["text"]


@pytest.mark.parametrize("note", [
    {"line": "Not on the page", "text": "x", "pages": [1]},
    {"line": "When is the launch?", "text": "x", "pages": [2]},  # the page itself
    {"line": "When is the launch?", "text": "x", "pages": [9]},
    {"line": "When is the launch?", "text": "x", "pages": []},
    {"line": "When is the launch?", "text": "x" * 400, "pages": [1]},
    {"line": "", "text": "x", "pages": [1]},
    {"line": "When is the launch?", "kind": "lookup", "question": None},
])
def test_notes_that_do_not_check_out_are_dropped(note):
    assert read(FakeClaude(found(note))) == []


LOOK = {"line": "When is the launch?", "kind": "lookup", "question": "When is peak season?"}


def test_a_lookup_sends_only_the_question_and_needs_a_source():
    client = FakeClaude(found(LOOK), answer("In spring.", "https://example.com/r"))
    (note,) = read(client)
    assert (note.text, note.links) == ("In spring.", (("Source", "https://example.com/r"),))
    sent = json.dumps(client.calls[1]["messages"])
    assert "When is peak season?" in sent and "launch" not in sent
    for reply in (answer("In spring."), answer("NO ANSWER", "https://example.com/r"),
                  answer("Cut off", "https://example.com/r", stop="max_tokens")):
        assert read(FakeClaude(found(LOOK), reply)) == []


def test_a_paused_search_is_resumed_and_a_failed_one_costs_only_its_note():
    paused = answer("", stop="pause_turn")
    client = FakeClaude(found(LOOK), paused, answer("In spring.", "https://example.com/r"))
    assert len(read(client)) == 1
    assert client.calls[2]["messages"][1] == {"role": "assistant", "content": paused.content}
    other = {"line": "When is the launch?", "text": "March 3.", "pages": [1]}
    reader = ClaudeNoteReader(client=FakeClaude(found(LOOK, other), RuntimeError("off")),
                              retry_delay=0)
    assert [n.text for n in reader.read("When is the launch?", 1, PAGES, TODAY)] == ["March 3."]
    assert reader.problems == ["web search: off"]


# --- the block on the page ----------------------------------------------------------------
class FakeNotion:
    """Pages as lists of blocks; every change moves the page's last-edited time."""

    def __init__(self, **pages):
        self.pages_ = {pid: [self._block(i, b) for i, b in enumerate(bs)]
                       for pid, bs in pages.items()}
        self.edits = dict.fromkeys(pages, 0)
        self.blocks = NS(children=self, delete=self.delete)
        self.pages = NS(retrieve=lambda page_id: {
            "id": page_id, "last_edited_time": self.last_edited(page_id), "properties": {}})
        self.client = self
        self.ticked = set()

    @staticmethod
    def _block(i, b):
        kind, text = b if isinstance(b, tuple) else (b, "")
        return {"id": f"b{i}", "type": kind, kind: {"rich_text": [{"plain_text": text}]}}

    def notes_notebooks(self):
        return set(self.ticked)

    def last_edited(self, pid):
        return f"t{self.edits[pid]}"

    def list(self, block_id, page_size=100, start_cursor=None):
        return {"results": list(self.pages_[block_id]), "has_more": False}

    def append(self, block_id, children, after=None):
        have = self.pages_[block_id]
        at = next(i + 1 for i, b in enumerate(have) if b["id"] == after) if after else len(have)
        self.edits[block_id] += 1
        have[at:at] = [{**c, "id": f"n{self.edits[block_id]}"} for c in children]

    def delete(self, block_id):
        for pid, have in self.pages_.items():
            if any(b["id"] == block_id for b in have):
                self.edits[pid] += 1
                have[:] = [b for b in have if b["id"] != block_id]

    def kinds(self, pid):
        return ["notes" if is_notes(b) else b["type"] for b in self.pages_[pid]]


NOTE = Note("- [ ] When is the **launch**?", "March 3.", "related", (("Kick-off", "https://x.test/a"),))


def test_notes_go_above_the_scan_and_replace_earlier_ones():
    notion = FakeNotion(p=[("heading_3", "Open questions"), "divider", ("paragraph", "Text"),
                           "divider", ("to_do", "Milk"), "divider", "image", "image"])
    board = NotesBoard(notion)
    assert board.read("p").text == "Text\n- [ ] Milk"
    board.write("p", [NOTE])
    board.write("p", [NOTE])
    assert notion.kinds("p") == ["heading_3", "divider", "paragraph", "divider", "to_do",
                                 "notes", "divider", "image", "image"]
    assert board.read("p").text == "Text\n- [ ] Milk"
    board.write("p", [])
    assert "notes" not in notion.kinds("p")


def test_block_quotes_the_line_and_links_the_source():
    item = notes_block([NOTE])["callout"]["children"][0]["bulleted_list_item"]["rich_text"]
    assert "".join(r["text"]["content"] for r in item) == (
        "“When is the launch?” March 3. · Kick-off")
    assert item[-1]["text"]["link"] == {"url": "https://x.test/a"}


def test_pages_sent_to_the_tablet_leave_the_notes_out():
    notion = FakeNotion(p=[("paragraph", "Text"), "divider", "image"])
    NotesBoard(notion).write("p", [NOTE])
    assert [b["type"] for b in NotionReader(notion).fetch("p").blocks] == [
        "paragraph", "divider", "image"]


# --- the pass -----------------------------------------------------------------------------
class FakeReader:
    def __init__(self, *notes):
        self.notes, self.calls, self.problems, self.usage = list(notes), [], [], {}

    def read(self, text, own, pages, today, cache=False):
        self.calls.append((text, own, [p.title for p in pages]))
        if self.notes and isinstance(self.notes[0], Exception):
            raise self.notes[0]
        return self.notes


def save(state, notion, key, text, h="h1", run=1):
    """What a sync does when it writes the page."""
    file_id, _, page_id = key.partition(":")
    pid = key.replace(":", "")
    new = pid not in notion.pages_
    notion.pages_[pid] = [FakeNotion._block(0, ("paragraph", text)),
                          {"id": f"d{pid}", "type": "divider", "divider": {}},
                          {"id": f"i{pid}", "type": "image", "image": {}}]
    notion.edits[pid] = notion.edits.get(pid, 0) + 1
    state.upsert(NS(sync_key=key, notebook_file_id=file_id, page_id=page_id, page_index=0,
                    notebook_rel_path=f"{file_id}.note", content_hash=h, meta_hash="m"),
                 pid, notion.last_edited(pid), "claude")
    state.save_page_text(key, h, text)
    state.log(run, key, "created" if new else "updated")
    return pid


@pytest.fixture
def env(tmp_path):
    state = StateStore(tmp_path / "s.db")
    notion = FakeNotion()
    reader = FakeReader(NOTE)
    old = save(state, notion, "F1:P20261201a", "Launch is March 3")
    state.db.execute("UPDATE events SET at = '2026-12-01T00:00:00+00:00'")
    state.set_meta(last_poll_at="2026-12-24T00:00:00+00:00")
    notes = NotesPass(NotesBoard(notion), reader, state, retry_delay=0, quiet=timedelta(0))
    return NS(state=state, notion=notion, reader=reader, notes=notes, old=old)


def test_nothing_happens_until_a_box_is_ticked(env):
    save(env.state, env.notion, "F1:P20261224b", "When is the launch?")
    assert env.notes.run().read == 0
    assert env.reader.calls == []


def test_only_pages_new_since_the_tick_get_notes(env):
    new = save(env.state, env.notion, "F1:P20261224b", "When is the launch?")
    env.notion.ticked = {"F1"}
    s = env.notes.run()
    assert (s.read, s.pages, s.notes) == (1, 1, 1)
    assert env.notion.kinds(new) == ["paragraph", "notes", "divider", "image"]
    assert "notes" not in env.notion.kinds(env.old)
    # Claude saw the older page too, and which one this is
    assert env.reader.calls == [
        ("When is the launch?", 1, ["Launch is March 3", "When is the launch?"])]
    # InkBridge's own edit doesn't look like the owner's
    assert env.state.get("F1:P20261224b").notion_last_edited == env.notion.last_edited(new)
    # the saved transcript never holds a note
    assert env.state.last_page_text("F1:P20261224b") == "When is the launch?"
    env.notes.run()
    assert len(env.reader.calls) == 1
    # an old page counts once it is written on again
    save(env.state, env.notion, "F1:P20261201a", "Launch is March 3 or 4", "h2")
    assert env.notes.run().read == 1


def test_a_rewritten_page_with_the_same_words_keeps_its_notes_for_free(env):
    new = save(env.state, env.notion, "F1:P20261224b", "When is the launch?")
    env.notion.ticked = {"F1"}
    env.notes.run()
    save(env.state, env.notion, "F1:P20261224b", "When is the launch?", "h2")
    assert "notes" not in env.notion.kinds(new)
    env.notes.run()
    assert "notes" in env.notion.kinds(new)
    assert len(env.reader.calls) == 1


def test_a_page_still_being_written_on_waits_unless_it_asks(env):
    env.notes.quiet = timedelta(minutes=30)
    save(env.state, env.notion, "F1:P20261224b", "When is the launch?")
    env.notion.ticked = {"F1"}
    assert env.notes.run().read == 0
    env.state.ask_notes("F1:P20261224b", True)
    assert env.notes.run().read == 1


def test_a_page_edited_in_notion_is_left_alone(env):
    new = save(env.state, env.notion, "F1:P20261224b", "When is the launch?")
    env.notion.ticked = {"F1"}
    env.notion.edits[new] += 1
    assert env.notes.run().waiting == 1
    assert env.reader.calls == [] and "notes" not in env.notion.kinds(new)


def test_the_mark_asks_without_a_tick_and_shows_only_its_own_notebook(env):
    save(env.state, env.notion, "F2:P20261210z", "Private thoughts here")
    env.state.ask_notes("F1:P20261201a", True)
    assert env.notes.run().read == 1
    assert env.reader.calls[0][2] == ["Launch is March 3"]
    assert "notes" in env.notion.kinds(env.old)
    # and it survives a tick that would count the page as already looked at
    save(env.state, env.notion, "F1:P20261201a", "Launch is April 3", "h2")
    env.state.db.execute("UPDATE events SET at = '2026-12-01T00:00:00+00:00'")
    env.notion.ticked = {"F1"}
    assert env.notes.run().read == 1


def test_a_page_waiting_for_its_clean_up_waits(env):
    env.state.ask_notes("F1:P20261201a", True)
    env.state.request_cleanup("F1:P20261201a", "h1", "mark")
    assert env.notes.run().read == 0
    env.state.finish_cleanup("F1:P20261201a", "done")
    assert env.notes.run().read == 0  # cleaned this poll: read again on the next
    env.state.set_meta(last_poll_at="2099-01-01T00:00:00+00:00")
    assert env.notes.run().read == 1


def test_errors_are_retried_but_a_nonsense_answer_is_not(env):
    env.state.ask_notes("F1:P20261201a", True)
    env.reader.notes = [RuntimeError("down")]
    assert env.notes.run().errors == 1
    env.reader.notes = [ValueError("not JSON")]
    assert env.notes.run().errors == 1
    env.notes.run()
    assert len(env.reader.calls) == 2


def test_a_failed_write_does_not_cost_a_second_reading(env, monkeypatch):
    env.state.ask_notes("F1:P20261201a", True)
    monkeypatch.setattr(env.notes.board, "append",
                        lambda *a: (_ for _ in ()).throw(RuntimeError("Notion down")))
    assert env.notes.run().errors == 1
    monkeypatch.undo()
    assert env.notes.run().pages == 1
    assert len(env.reader.calls) == 1


def test_sections_are_read_back_from_notion(env):
    key = "F1:P20261224s#0"
    save(env.state, env.notion, key, "Section text here")
    env.state.db.execute("DELETE FROM page_texts WHERE sync_key = ?", (key,))
    env.state.ask_notes(key, True)
    env.notes.run()
    assert env.reader.calls[0][0] == "Section text here"


def test_preview_writes_nothing(env):
    save(env.state, env.notion, "F2:P20261210z", "Budget is 40k")
    before = dict(env.notion.edits)
    out = env.notes.preview(env.old, notebooks=["f2"])
    assert out["notes"][0]["text"] == "March 3." and out["pages_shown"] == 2
    assert env.notion.edits == before
    assert env.state.note_counts()["notes"] == 0
    with pytest.raises(ValueError):
        env.notes.preview("nope")


def test_a_moved_page_keeps_its_request(env):
    env.state.ask_notes("F1:P20261201a", True)
    env.state.rekey("F1:P20261201a", NS(sync_key="F2:P20261201a", notebook_file_id="F2",
                                       notebook_rel_path="F2.note", page_index=0))
    assert env.state.ask_notes("F2:P20261201a", True) is False


def test_replay_endpoint_previews_notes(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import inkbridge.runtime
    from inkbridge.api.app import app

    monkeypatch.setenv("INKBRIDGE_DEV_REPLAY", "true")
    monkeypatch.setenv("INKBRIDGE_LAN_ACCESS", "true")
    monkeypatch.setenv("INKBRIDGE_ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("INKBRIDGE_DB_PATH", str(tmp_path / "s.db"))
    asked = []
    monkeypatch.setattr(inkbridge.runtime, "run_notes_replay",
                        lambda s, st, *a: asked.append(a) or {"notes": []})
    client = TestClient(app)
    body = {"record": "abc", "style": "notes", "notebooks": ["Other"]}
    assert client.post("/replay", json=body).json() == {"notes": []}
    assert asked == [("abc", ["Other"], None, None)]
    assert client.post("/replay", json={**body, "notebooks": "Other"}).status_code == 400
    assert client.get("/status").json()["claude_notes"]["notes"] == 0


def test_a_prompt_can_be_tried_without_a_release():
    client = FakeClaude(found())
    ClaudeNoteReader(client=client, prompt="Try {today} {most} {which}: {text}").read(
        "Some page", None, [], TODAY)
    asked = client.calls[0]["messages"][0]["content"][1]["text"]
    assert asked.startswith("Try Thursday 2026-12-24 3") and asked.endswith("Some page")
