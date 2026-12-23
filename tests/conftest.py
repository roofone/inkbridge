from __future__ import annotations

import itertools
from pathlib import Path

import pytest
from supernote.testing.notebook_fixtures import build_synthetic_notebook

PAGES_V1 = [
    "# Weekly sync\n\nShip the parser by Friday.\n\n- [ ] Email Dana\n\n#inkbridge",
    "# Ideas\n\nWatch the Drive folder.\n\n#ideas",
]
PAGES_V2 = [
    "# Weekly sync\n\nShip the parser by Monday instead.\n\n- [x] Email Dana\n\n#inkbridge",
    PAGES_V1[1],
]


@pytest.fixture
def notebook_v1():
    return build_synthetic_notebook(PAGES_V1)


@pytest.fixture
def notebook_v2():
    return build_synthetic_notebook(PAGES_V2)


@pytest.fixture
def source_dir(tmp_path: Path, notebook_v1) -> Path:
    d = tmp_path / "supernote"
    notebook_v1.write_to(d / "Work" / "Meetings.note")
    return d


class FakePublisher:
    """In-memory stand-in for Notion with the same contract as NotionPublisher."""

    def __init__(self) -> None:
        self.pages: dict[str, dict] = {}
        self._ids = itertools.count(1)
        self._clock = itertools.count(1)
        self.calls: list[str] = []
        self.notebooks: dict[str, dict] = {}
        self.tasks: dict[str, dict] = {}

    def _tick(self) -> str:
        return f"2026-11-28T00:{next(self._clock):02d}:00.000Z"

    def find(self, sync_key):
        self.calls.append("find")
        for pid, p in self.pages.items():
            if p["sync_key"] == sync_key:
                return pid
        return None

    def last_edited(self, pid):
        return self.pages[pid]["last_edited"]

    def upsert_notebook(self, file_id, name, folder, rel_path, known_id=None):
        self.calls.append("upsert_notebook")
        nid = known_id or next(
            (k for k, v in self.notebooks.items() if v["file_id"] == file_id), None
        )
        nid = nid or f"nb-{next(self._ids)}"
        split = self.notebooks.get(nid, {}).get("split", False)
        self.notebooks[nid] = {"file_id": file_id, "name": name, "folder": folder, "split": split}
        return nid

    def split_notebooks(self):
        return {v["file_id"] for v in self.notebooks.values() if v.get("split")}

    def tick_split(self, nid):
        self.calls.append("tick_split")
        self.notebooks[nid]["split"] = True

    def create(self, page, transcript, png, notebook=None):
        self.calls.append("create")
        pid = f"notion-{next(self._ids)}"
        self.pages[pid] = {
            "notebook": notebook,
            "sync_key": page.sync_key,
            "hash": page.content_hash,
            "text": transcript.markdown,
            "png": len(png),
            "last_edited": self._tick(),
        }
        return pid, self.pages[pid]["last_edited"]

    def update(self, pid, page, transcript, png, notebook=None):
        self.calls.append("update")
        self.pages[pid].update(
            hash=page.content_hash, text=transcript.markdown, notebook=notebook,
            last_edited=self._tick(),
        )
        return self.pages[pid]["last_edited"]

    def update_tags(self, pid, page, notebook=None):
        self.calls.append("update_tags")
        self.pages[pid].update(
            notebook=notebook, sync_key=page.sync_key, page=page.page_index + 1,
            keywords=page.keywords, folder=page.folder, starred=page.starred,
            last_edited=self._tick(),
        )
        return self.pages[pid]["last_edited"]

    def create_task(self, task_id, text, done, source_page, notebook_name):
        self.calls.append("create_task")
        tid = f"task-{next(self._ids)}"
        self.tasks[tid] = {"id": task_id, "text": text, "done": done, "source": source_page}
        return tid

    def set_task_done(self, tid, done):
        self.calls.append("set_task_done")
        self.tasks[tid]["done"] = done

    def reformat_blocks(self, pid):
        self.calls.append("reformat")
        self.pages[pid]["last_edited"] = self._tick()
        return True

    def name_untitled(self, pid):
        self.calls.append("name")
        self.pages[pid]["last_edited"] = self._tick()
        return True

    def trash(self, pid):
        self.calls.append("trash")
        self.pages.pop(pid)

    def user_edits(self, pid):
        self.pages[pid]["last_edited"] = self._tick()


@pytest.fixture
def publisher():
    return FakePublisher()


class EchoTranscriber:
    def __init__(self):
        self.calls = 0

    def transcribe(self, page, png):
        from inkbridge.models import Transcript

        self.calls += 1
        return Transcript(markdown=f"# Page {page.page_index + 1}", source="test")


@pytest.fixture
def transcriber():
    return EchoTranscriber()
