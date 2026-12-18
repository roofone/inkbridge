"""Pages moved between notebooks, or deleted, on the tablet."""

import json

import pytest

from inkbridge.adapters.supernote.parser import ParsedNotebook
from inkbridge.models import NotebookFile, PageRecord
from inkbridge.storage.state import StateStore
from inkbridge.sync import engine as engine_mod
from inkbridge.sync.engine import SyncEngine


class TabletSource:
    """Notebooks as {path: (FILE_ID, [(PAGEID, ink), ...])}, listed in insertion order."""

    def __init__(self, notebooks):
        self.notebooks = notebooks

    def list_notebooks(self):
        for path, (file_id, pages) in self.notebooks.items():
            fp = json.dumps(pages)
            yield NotebookFile(None, path, len(fp), 0.0, f"drive-{file_id}", fp)

    def read_bytes(self, nb):
        file_id, pages = self.notebooks[nb.rel_path]
        return json.dumps([file_id, pages]).encode()


def _parse(data, rel_path):
    file_id, pages = json.loads(data)
    name = rel_path.rsplit("/", 1)[-1].removesuffix(".note")
    records = [
        PageRecord(file_id, name, rel_path, pid, i, (), (), None, ink)
        for i, (pid, ink) in enumerate(pages)
    ]
    return ParsedNotebook(None, file_id, name, rel_path, records)


@pytest.fixture(autouse=True)
def _fake_parser(monkeypatch):
    monkeypatch.setattr(engine_mod, "parse_notebook", _parse)
    monkeypatch.setattr(engine_mod, "render_page_png", lambda nb, i: b"png")


def _engine(src, publisher, transcriber, limit=0):
    return SyncEngine(src, publisher, transcriber, StateStore(":memory:"), limit)


def _by_key(publisher):
    return {p["sync_key"]: pid for pid, p in publisher.pages.items()}


def _start(publisher, transcriber, order=("Journal.note", "Other.note")):
    books = {
        "Journal.note": ("FJ", [("P1", "a"), ("P2", "b"), ("P3", "c")]),
        "Other.note": ("FO", [("P9", "z")]),
    }
    src = TabletSource({k: books[k] for k in order})
    eng = _engine(src, publisher, transcriber)
    eng.run()
    assert len(publisher.pages) == 4
    return src, eng


@pytest.mark.parametrize("new_first", [False, True])
def test_moved_page_follows_to_the_new_notebook(publisher, transcriber, new_first):
    src, eng = _start(publisher, transcriber)
    moved_id = _by_key(publisher)["FJ:P2"]
    books = {
        "Journal.note": ("FJ", [("P1", "a"), ("P3", "c")]),
        "Other Notebook.note": ("FR", [("P2", "b")]),
    }
    order = ["Other Notebook.note", "Journal.note"] if new_first else list(books)
    src.notebooks = {k: books[k] for k in order} | {"Other.note": ("FO", [("P9", "z")])}

    summary = eng.run()
    assert (summary.moved, summary.created, summary.removed) == (1, 0, 0)
    assert transcriber.calls == 4  # the moved page isn't transcribed again
    pages = _by_key(publisher)
    assert set(pages) == {"FJ:P1", "FJ:P3", "FR:P2", "FO:P9"}
    assert publisher.pages[moved_id]["sync_key"] == "FR:P2"  # same Notion record
    rel = next(k for k, v in publisher.notebooks.items() if v["name"] == "Other Notebook")
    assert publisher.pages[moved_id]["notebook"] == rel
    assert eng.run().files_skipped == 3


def test_copied_page_gets_its_own_record(publisher, transcriber):
    src, eng = _start(publisher, transcriber)
    src.notebooks["Copy.note"] = ("FC", [("P2", "b")])
    summary = eng.run()
    assert (summary.moved, summary.created, summary.removed) == (0, 1, 0)
    assert {"FJ:P2", "FC:P2"} <= set(_by_key(publisher))


def test_deleted_page_is_trashed(publisher, transcriber):
    src, eng = _start(publisher, transcriber)
    src.notebooks["Journal.note"] = ("FJ", [("P1", "a"), ("P3", "c")])
    summary = eng.run()
    assert summary.removed == 1
    assert "FJ:P2" not in _by_key(publisher)
    assert "FJ:P2" not in eng.state.keys_for_file("FJ")


def test_page_edited_in_notion_is_kept_but_untracked(publisher, transcriber):
    src, eng = _start(publisher, transcriber)
    publisher.user_edits(next(k for k, p in publisher.pages.items() if p["sync_key"] == "FJ:P2"))
    src.notebooks["Journal.note"] = ("FJ", [("P1", "a"), ("P3", "c")])
    src.notebooks["Other Notebook.note"] = ("FR", [("P2", "b")])
    summary = eng.run()
    # Not handed over (it holds the user's edits), so the new notebook gets a fresh record and
    # the edited one stays in Notion, no longer synced.
    assert (summary.moved, summary.created, summary.removed) == (0, 1, 0)
    assert {"FJ:P2", "FR:P2"} <= set(_by_key(publisher))
    assert "FJ:P2" not in eng.state.keys_for_file("FJ")
    assert eng.run().removed == 0


def test_deleted_notebook_is_trashed(publisher, transcriber):
    src, eng = _start(publisher, transcriber)
    del src.notebooks["Other.note"]
    summary = eng.run()
    assert summary.removed == 1
    assert "FO:P9" not in _by_key(publisher)


def test_renamed_notebook_is_not_deleted(publisher, transcriber):
    src, eng = _start(publisher, transcriber)
    src.notebooks["Renamed.note"] = src.notebooks.pop("Other.note")
    summary = eng.run()
    assert (summary.removed, summary.retagged) == (0, 1)
    assert "FO:P9" in _by_key(publisher)


def test_nothing_removed_until_every_file_is_read(publisher, transcriber):
    src, eng = _start(publisher, transcriber)
    eng.page_limit = 1
    src.notebooks["Journal.note"] = ("FJ", [("P1", "a"), ("P3", "c2")])  # P2 gone, P3 edited
    src.notebooks["Other.note"] = ("FO", [("P9", "z2")])
    first = eng.run()
    assert (first.updated, first.removed) == (1, 0)  # stopped early: P2 may have moved
    assert "FJ:P2" in _by_key(publisher)
    second = eng.run()
    assert (second.updated, second.removed) == (1, 1)
    assert "FJ:P2" not in _by_key(publisher)


def test_empty_listing_removes_nothing(publisher, transcriber):
    src, eng = _start(publisher, transcriber)
    src.notebooks = {}
    assert eng.run().removed == 0
    assert len(publisher.pages) == 4


def test_page_numbers_follow_reordering(publisher, transcriber):
    src, eng = _start(publisher, transcriber)
    publisher.calls.clear()
    src.notebooks["Journal.note"] = ("FJ", [("P3", "c"), ("P1", "a"), ("P2", "b")])
    summary = eng.run()
    assert (summary.retagged, summary.updated) == (3, 0)


def test_rekey_carries_transcript_and_tasks():
    state = StateStore(":memory:")
    old = PageRecord("FJ", "Journal", "Journal.note", "P2", 1, (), (), None, "b")
    new = PageRecord("FR", "Other Notebook", "Other Notebook.note", "P2", 0, (), (), None, "b")
    state.upsert(old, "n1", "T1", "test")
    state.save_transcript(old.sync_key, "b", "# Hi", "test")
    state.save_task("FJ:P2#abc", old.sync_key, "task-1", False)

    assert state.moved_page(new)["sync_key"] == "FJ:P2"
    state.rekey("FJ:P2", new)
    assert state.get("FJ:P2") is None and state.get("FR:P2").notion_page_id == "n1"
    assert state.get_transcript("FR:P2", "b") == ("# Hi", "test")
    assert state.get_tasks("FR:P2") == {"FR:P2#abc": ("task-1", False)}
    assert state.moved_page(new) is None


def test_pages_without_pageid_are_never_matched():
    state = StateStore(":memory:")
    state.upsert(PageRecord("FJ", "J", "J.note", "index-0", 0, (), (), None, "b"), "n1", "T", "t")
    assert state.moved_page(PageRecord("FR", "R", "R.note", "index-0", 0, (), (), None, "b")) is None


def test_date_filtered_listing_removes_no_notebooks(publisher, transcriber):
    src, eng = _start(publisher, transcriber)
    src.modified_after = 1.0  # older notebooks drop out of the listing
    del src.notebooks["Other.note"]
    assert eng.run().removed == 0
    assert "FO:P9" in _by_key(publisher)
