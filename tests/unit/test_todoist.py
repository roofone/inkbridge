import json

import httpx
import pytest

from inkbridge.adapters.todoist import TodoistClient, TodoistError
from inkbridge.storage.state import StateStore
from inkbridge.sync.todoist import TodoistSync
from inkbridge.sync.watcher import Notifier, Watcher


class FakeTodoist:
    def __init__(self):
        self.tasks: dict[str, dict] = {}  # id -> {content, description, checked, deleted}
        self.n = 0
        self.calls: list[str] = []
        self.sections: dict[tuple[str, str], str] = {}

    def project_id(self, name):
        return "inbox" if name.lower() == "inbox" else f"p-{name}"

    def section_id(self, project_id, name):
        self.calls.append(f"section {name}")
        return self.sections.setdefault((project_id, name.lower()), f"s-{name}")

    def open_tasks(self):
        return {
            i: {"id": i, **t} for i, t in self.tasks.items()
            if not t["checked"] and not t["deleted"]
        }

    def get(self, tid):
        self.calls.append(f"get {tid}")
        t = self.tasks.get(tid)
        return None if not t or t["deleted"] else {"id": tid, **t}

    def create(self, content, description, project_id, section_id=None):
        self.n += 1
        tid = f"td{self.n}"
        self.tasks[tid] = {
            "content": content, "description": description, "project_id": project_id,
            "section_id": section_id, "checked": False, "deleted": False,
        }
        self.calls.append(f"create {content}")
        return {"id": tid}

    def set_done(self, tid, done):
        t = self.tasks.get(tid)
        if not t or t["deleted"]:
            return False
        t["checked"] = done
        self.calls.append(f"{'close' if done else 'reopen'} {tid}")
        return True


class FakeNotion:
    tasks_data_source_id = "tasks-ds"

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.links: dict[str, str] = {}

    def add(self, row_id, title, done=False, notebook="My Notebook"):
        self.rows[row_id] = {
            "title": title, "done": done, "source": "page-1", "notebook": notebook,
            "url": f"https://www.notion.so/{row_id}",
        }

    def list_tasks(self):
        return {k: dict(v) for k, v in self.rows.items()}

    def set_task_done(self, row_id, done):
        self.rows[row_id]["done"] = done

    def set_task_link(self, row_id, url):
        self.links[row_id] = url


@pytest.fixture
def env(tmp_path):
    state = StateStore(tmp_path / "s.db")
    state.set_meta(todoist_since="2000-01-01T00:00:00+00:00")  # every row counts as new
    notion, todoist = FakeNotion(), FakeTodoist()
    return state, notion, todoist, TodoistSync(todoist, notion, state, project="Supernote")


def _row(state, notion, row_id, title, done=False, notebook="My Notebook"):
    notion.add(row_id, title, done, notebook)
    state.save_task(f"key#{row_id}", "key", row_id, done)


def test_new_tasks_are_added_once_with_links(env):
    state, notion, todoist, sync = env
    _row(state, notion, "row-a", "Email Dana")
    _row(state, notion, "row-b", "Buy milk", done=True)  # already done: not added
    s = sync.run()
    assert s.pushed == 1
    (task,) = todoist.tasks.values()
    assert task["content"] == "Email Dana" and task["project_id"] == "p-Supernote"
    assert "notion.so/rowa" in task["description"] and "My Notebook" in task["description"]
    assert notion.links["row-a"].endswith("/td1")
    assert sync.run().pushed == 0  # re-sync: no duplicate
    assert len(todoist.tasks) == 1


def test_crash_after_create_reuses_existing_task(env):
    state, notion, todoist, sync = env
    _row(state, notion, "row-a", "Email Dana")
    todoist.create("Email Dana", "[Notion task](https://www.notion.so/rowa)", "p-Supernote")
    sync.run()
    assert len(todoist.tasks) == 1
    assert state.todoist_tasks()[0]["todoist_id"] == "td1"


def test_completion_flows_both_ways(env):
    state, notion, todoist, sync = env
    _row(state, notion, "row-a", "Email Dana")
    _row(state, notion, "row-b", "Call Sam")
    sync.run()
    # Ticked in Notion (or on the tablet) -> closed in Todoist.
    notion.rows["row-a"]["done"] = True
    # Completed in Todoist -> Done in Notion.
    todoist.tasks["td2"]["checked"] = True
    s = sync.run()
    assert (s.closed, s.ticked) == (1, 1)
    assert todoist.tasks["td1"]["checked"] and notion.rows["row-b"]["done"]
    # Nothing changed: nothing happens, and no lookups for tasks known to be done.
    todoist.calls.clear()
    s = sync.run()
    assert (s.closed, s.reopened, s.ticked, s.unticked) == (0, 0, 0, 0)
    assert todoist.calls == []
    # Reopened in Todoist -> unticked in Notion; unticked in Notion -> reopened in Todoist.
    todoist.tasks["td2"]["checked"] = False
    notion.rows["row-a"]["done"] = False
    s = sync.run()
    assert (s.reopened, s.unticked) == (1, 1)
    assert not todoist.tasks["td1"]["checked"] and not notion.rows["row-b"]["done"]


def test_both_sides_changed_notion_wins(env):
    state, notion, todoist, sync = env
    _row(state, notion, "row-a", "Email Dana")
    sync.run()
    notion.rows["row-a"]["done"] = True
    todoist.tasks["td1"]["checked"] = True
    s = sync.run()
    assert (s.closed, s.ticked) == (0, 0)
    assert state.todoist_tasks()[0]["todoist_status"] == "done"


def test_deleted_in_todoist_stops_syncing(env):
    state, notion, todoist, sync = env
    _row(state, notion, "row-a", "Email Dana")
    sync.run()
    todoist.tasks["td1"]["deleted"] = True
    assert sync.run().gone == 1
    notion.rows["row-a"]["done"] = True
    sync.run()
    assert len(todoist.tasks) == 1 and state.todoist_tasks()[0]["todoist_status"] == "gone"


def test_deleted_notion_row_leaves_todoist_alone(env):
    state, notion, todoist, sync = env
    _row(state, notion, "row-a", "Email Dana")
    sync.run()
    del notion.rows["row-a"]
    sync.run()
    assert not todoist.tasks["td1"]["checked"] and not todoist.tasks["td1"]["deleted"]


def test_backlog_is_skipped_unless_asked(tmp_path):
    state = StateStore(tmp_path / "s.db")
    notion, todoist = FakeNotion(), FakeTodoist()
    _row(state, notion, "old", "Old task")
    state.db.execute("UPDATE tasks SET created_at = NULL")  # saved before this feature
    sync = TodoistSync(todoist, notion, state, project="Inbox", sections=False)
    s = sync.run()
    assert (s.pushed, s.skipped) == (0, 1)
    assert state.get_meta()["todoist_since"]
    _row(state, notion, "new", "New task")
    assert sync.run().pushed == 1
    dry = sync.run(backlog=True, dry_run=True)
    assert dry.pushed == 1 and "Old task" in dry.messages[0] and len(todoist.tasks) == 1
    assert sync.run(backlog=True).pushed == 1
    assert sorted(t["content"] for t in todoist.tasks.values()) == ["New task", "Old task"]
    assert all(t["project_id"] == "inbox" for t in todoist.tasks.values())
    assert all(t["section_id"] is None for t in todoist.tasks.values())


def test_tasks_sorted_into_a_section_per_notebook(tmp_path):
    state = StateStore(tmp_path / "s.db")
    state.set_meta(todoist_since="2000-01-01T00:00:00+00:00")
    notion, todoist = FakeNotion(), FakeTodoist()
    _row(state, notion, "a", "Email Dana", notebook="Work")
    _row(state, notion, "b", "Book flights", notebook="Travel")
    _row(state, notion, "c", "Send minutes", notebook="work")
    _row(state, notion, "d", "No notebook", notebook="")
    TodoistSync(todoist, notion, state).run()  # default project
    by = {t["content"]: t for t in todoist.tasks.values()}
    assert {t["project_id"] for t in by.values()} == {"p-InkBridge"}
    assert by["Email Dana"]["section_id"] == by["Send minutes"]["section_id"] == "s-Work"
    assert by["Book flights"]["section_id"] == "s-Travel"
    assert by["No notebook"]["section_id"] is None
    assert todoist.calls.count("section Work") == 1  # looked up once per pass


def test_limit_spreads_pushes_over_polls(env):
    state, notion, todoist, sync = env
    sync.limit = 2
    for i in range(3):
        _row(state, notion, f"row-{i}", f"Task {i}")
    assert sync.run().pushed == 2
    assert sync.run().pushed == 1
    assert len(todoist.tasks) == 3


def test_watcher_runs_todoist_pass_and_reports_failure(tmp_path):
    state = StateStore(tmp_path / "s.db")

    class Engine:
        selection = None

        def run(self):
            from inkbridge.models import RunSummary

            return RunSummary()

    class Broken:
        def run(self):
            raise TodoistError("Todoist refused the token: check todoist_token")

    sent = []
    notifier = Notifier("http://hook", post=lambda url, json, timeout: sent.append(json))
    Watcher(Engine(), state, 60, notifier, todoist_factory=Broken).poll_once()
    assert "refused the token" in state.get_meta()["todoist_last_errors"]
    assert "Todoist" in sent[0]["message"]


# --- REST client ------------------------------------------------------------------------
def test_client_calls_todoist_v1():
    seen = []

    def handler(req: httpx.Request):
        seen.append((req.method, req.url.path, req.url.params.get("cursor")))
        assert req.headers["Authorization"] == "Bearer tok"
        path = req.url.path
        if path == "/api/v1/projects" and req.method == "GET":
            return httpx.Response(200, json={"results": [
                {"id": "in", "name": "Inbox", "inbox_project": True},
                {"id": "p1", "name": "Supernote"},
            ], "next_cursor": None})
        if path == "/api/v1/tasks" and req.method == "GET":
            if req.url.params.get("cursor") == "c2":
                return httpx.Response(200, json={"results": [{"id": "t2"}], "next_cursor": None})
            return httpx.Response(200, json={"results": [{"id": "t1"}], "next_cursor": "c2"})
        if path == "/api/v1/tasks" and req.method == "POST":
            body = json.loads(req.content)
            assert body == {
                "content": "Hi", "description": "d", "project_id": "p1", "section_id": "s1",
            }
            return httpx.Response(200, json={"id": "t3"})
        if path == "/api/v1/sections" and req.method == "GET":
            assert req.url.params["project_id"] == "p1"
            return httpx.Response(200, json={"results": [{"id": "s1", "name": "Work"}],
                                             "next_cursor": None})
        if path == "/api/v1/sections" and req.method == "POST":
            assert json.loads(req.content) == {"name": "Travel", "project_id": "p1"}
            return httpx.Response(200, json={"id": "s2"})
        if path == "/api/v1/projects" and req.method == "POST":
            return httpx.Response(200, json={"id": "p2"})
        if path == "/api/v1/tasks/t3/close":
            return httpx.Response(204)
        if path == "/api/v1/tasks/gone/reopen":
            return httpx.Response(404)
        if path == "/api/v1/tasks/t9":
            return httpx.Response(200, json={"id": "t9", "checked": True})
        return httpx.Response(404)

    c = TodoistClient("tok", transport=httpx.MockTransport(handler))
    assert c.project_id("Inbox") == "in"
    assert c.project_id("supernote") == "p1"
    assert c.project_id("InkBridge") == "p2"
    assert c.section_id("p1", "work") == "s1"
    assert c.section_id("p1", "Travel") == "s2"
    assert set(c.open_tasks()) == {"t1", "t2"}
    assert c.create("Hi", "d", "p1", "s1")["id"] == "t3"
    assert c.set_done("t3", True) is True
    assert c.set_done("gone", False) is False
    assert c.get("t9")["checked"] is True
    assert c.get("nope") is None


def test_client_bad_token_is_clear():
    c = TodoistClient("bad", transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    with pytest.raises(TodoistError, match="token"):
        c.open_tasks()
