import hashlib

from inkbridge.adapters.supernote.source import LocalFolderSource
from inkbridge.storage.state import StateStore
from inkbridge.sync.engine import SyncEngine


def _engine(source_dir, publisher, transcriber, db=":memory:", limit=0):
    return SyncEngine(LocalFolderSource(source_dir), publisher, transcriber, StateStore(db), limit)


def test_rerun_creates_no_duplicates(source_dir, publisher, transcriber):
    engine = _engine(source_dir, publisher, transcriber)
    first = engine.run()
    assert (first.created, first.updated, first.errors) == (2, 0, 0)

    second = engine.run()
    assert (second.created, second.updated, second.skipped) == (0, 0, 2)
    assert len(publisher.pages) == 2
    assert transcriber.calls == 2  # unchanged pages are not re-transcribed


def test_edited_page_updates_in_place(source_dir, publisher, transcriber, notebook_v2):
    engine = _engine(source_dir, publisher, transcriber)
    engine.run()
    notebook_v2.write_to(source_dir / "Work" / "Meetings.note")

    summary = engine.run()
    assert (summary.created, summary.updated, summary.skipped) == (0, 1, 1)
    assert len(publisher.pages) == 2


def test_lost_state_recovers_without_duplicates(source_dir, publisher, transcriber, tmp_path):
    _engine(source_dir, publisher, transcriber, db=tmp_path / "a.db").run()
    # Fresh state DB: engine must find existing Notion pages by sync key.
    summary = _engine(source_dir, publisher, transcriber, db=tmp_path / "b.db").run()
    assert summary.created == 0
    assert summary.updated == 2
    assert len(publisher.pages) == 2


def test_notion_edit_is_not_overwritten(source_dir, publisher, transcriber, notebook_v2):
    engine = _engine(source_dir, publisher, transcriber)
    engine.run()
    page_one = next(pid for pid, p in publisher.pages.items() if p["text"] == "# Page 1")
    publisher.user_edits(page_one)
    notebook_v2.write_to(source_dir / "Work" / "Meetings.note")

    summary = engine.run()
    assert summary.conflicts == 1
    assert summary.updated == 0
    assert "update" not in publisher.calls


def test_original_notebook_is_never_modified(source_dir, publisher, transcriber):
    path = source_dir / "Work" / "Meetings.note"
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    mtime = path.stat().st_mtime_ns
    _engine(source_dir, publisher, transcriber).run()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == before
    assert path.stat().st_mtime_ns == mtime


def test_page_limit(source_dir, publisher, transcriber):
    summary = _engine(source_dir, publisher, transcriber, limit=1).run()
    assert summary.created == 1


def test_bad_file_does_not_stop_run(source_dir, publisher, transcriber):
    (source_dir / "broken.note").write_bytes(b"not a notebook")
    summary = _engine(source_dir, publisher, transcriber).run()
    assert summary.errors == 1
    assert summary.created == 2
