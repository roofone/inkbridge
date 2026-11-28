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
    # The file is unchanged, so it isn't even re-read.
    assert (second.created, second.updated, second.files_skipped) == (0, 0, 1)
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


def test_page_limit_counts_only_changed_pages(source_dir, publisher, transcriber):
    engine = _engine(source_dir, publisher, transcriber, limit=1)
    assert engine.run().created == 1
    # The unfinished file is not marked synced, so the next run picks up page 2.
    second = engine.run()
    assert (second.created, second.skipped) == (1, 1)
    third = engine.run()
    assert third.files_skipped == 1


class FlakyPublisher:
    """Wraps FakePublisher; the first `create` raises a transient error."""

    def __init__(self, inner, fail_times=1, status=503, land_anyway=False):
        self.inner, self.fail_times, self.status, self.land = inner, fail_times, status, land_anyway

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def create(self, page, transcript, png):
        if self.fail_times:
            self.fail_times -= 1
            if self.land:  # the write reached Notion but the response was lost
                self.inner.create(page, transcript, png)
            err = RuntimeError("service unavailable")
            err.status = self.status
            raise err
        return self.inner.create(page, transcript, png)


def _fast(source_dir, publisher, transcriber, db=":memory:"):
    return SyncEngine(
        LocalFolderSource(source_dir), publisher, transcriber, StateStore(db), 0, 3, 0.0
    )


def test_transient_error_is_retried(source_dir, publisher, transcriber):
    summary = _fast(source_dir, FlakyPublisher(publisher), transcriber).run()
    assert (summary.created, summary.errors) == (2, 0)


def test_retried_create_does_not_duplicate(source_dir, publisher, transcriber):
    summary = _fast(source_dir, FlakyPublisher(publisher, land_anyway=True), transcriber).run()
    assert summary.errors == 0
    assert len(publisher.pages) == 2


def test_permanent_error_backs_off_then_retries(source_dir, publisher, transcriber, tmp_path):
    from datetime import UTC, datetime, timedelta

    state = StateStore(tmp_path / "s.db")
    flaky = FlakyPublisher(publisher, fail_times=1, status=400)
    engine = SyncEngine(LocalFolderSource(source_dir), flaky, transcriber, state, 0, 3, 0.0)
    first = engine.run()
    assert first.errors == 1 and first.created == 1
    failing = state.failing_files()
    assert failing and failing[0]["attempts"] == 1

    # Not due yet: the file is left alone rather than hammered every poll.
    assert engine.run().files_skipped == 1

    past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    state.db.execute("UPDATE files SET retry_at = ?", (past,))
    third = engine.run()
    assert (third.created, third.skipped, third.errors) == (1, 1, 0)
    assert state.failing_files() == []
