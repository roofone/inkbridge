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

    def create(self, page, transcript, png, notebook=None):
        if self.fail_times:
            self.fail_times -= 1
            if self.land:  # the write reached Notion but the response was lost
                self.inner.create(page, transcript, png, notebook)
            err = RuntimeError("service unavailable")
            err.status = self.status
            raise err
        return self.inner.create(page, transcript, png, notebook)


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


# --- tags: keywords, folder, star -------------------------------------------------------


def test_moving_a_notebook_retags_without_retranscribing(source_dir, publisher, transcriber):
    engine = _engine(source_dir, publisher, transcriber)
    engine.run()
    (source_dir / "Projects").mkdir()
    (source_dir / "Work" / "Meetings.note").rename(source_dir / "Projects" / "Meetings.note")

    summary = engine.run()
    assert (summary.created, summary.updated, summary.retagged) == (0, 0, 2)
    assert transcriber.calls == 2  # only the first run transcribed
    assert {p["folder"] for p in publisher.pages.values()} == {"Projects"}
    assert len(publisher.pages) == 2

    # Nothing changed since: the next run leaves Notion alone.
    again = engine.run()
    assert (again.retagged, again.files_skipped) == (0, 1)


def test_pages_synced_before_tags_are_backfilled_once(source_dir, publisher, transcriber):
    engine = _engine(source_dir, publisher, transcriber)
    engine.run()
    # Simulate a state DB from the previous release: no tag hash, file at meta_version 0.
    engine.state.db.execute("UPDATE pages SET meta_hash = NULL")
    engine.state.db.execute("UPDATE files SET meta_version = 0")

    summary = engine.run()
    assert (summary.retagged, summary.updated, summary.created) == (2, 0, 0)
    assert transcriber.calls == 2
    assert publisher.calls.count("update") == 0
    assert engine.run().files_skipped == 1


def test_retag_respects_notion_edits(source_dir, publisher, transcriber):
    engine = _engine(source_dir, publisher, transcriber)
    engine.run()
    for pid in publisher.pages:
        publisher.user_edits(pid)
    engine.state.db.execute("UPDATE pages SET meta_hash = NULL")
    engine.state.db.execute("UPDATE files SET meta_version = 0")

    summary = engine.run()
    assert (summary.retagged, summary.conflicts) == (0, 2)
    assert "update_tags" not in publisher.calls


def test_old_state_db_is_migrated(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    old.executescript(
        "CREATE TABLE pages (sync_key TEXT PRIMARY KEY, notebook_file_id TEXT NOT NULL,"
        " page_id TEXT NOT NULL, notebook_rel_path TEXT NOT NULL, page_index INTEGER NOT NULL,"
        " content_hash TEXT NOT NULL, notion_page_id TEXT NOT NULL, notion_last_edited TEXT,"
        " transcript_source TEXT, synced_at TEXT NOT NULL);"
        "INSERT INTO pages VALUES ('F:P','F','P','a.note',0,'h','n1','T1','claude','now');"
        "CREATE TABLE files (source_id TEXT PRIMARY KEY, rel_path TEXT NOT NULL,"
        " fingerprint TEXT NOT NULL, complete INTEGER NOT NULL DEFAULT 0,"
        " attempts INTEGER NOT NULL DEFAULT 0, retry_at TEXT, last_error TEXT,"
        " updated_at TEXT NOT NULL);"
        "INSERT INTO files VALUES ('s','a.note','fp',1,0,NULL,NULL,'now');"
    )
    old.commit()
    old.close()

    state = StateStore(path)
    assert state.get("F:P").meta_hash is None
    assert state.get_file("s").meta_version == 0


# --- Notebooks database --------------------------------------------------------------


def test_pages_link_to_one_notebook_row(source_dir, publisher, transcriber):
    engine = _engine(source_dir, publisher, transcriber)
    engine.run()
    assert len(publisher.notebooks) == 1
    nb_id, nb = next(iter(publisher.notebooks.items()))
    assert (nb["name"], nb["folder"]) == ("Meetings", "Work")
    assert {p["notebook"] for p in publisher.pages.values()} == {nb_id}

    # Unchanged notebook: no further Notion calls for its row.
    publisher.calls.clear()
    engine.state.db.execute("UPDATE files SET fingerprint = 'changed'")
    engine.run()
    assert "upsert_notebook" not in publisher.calls


class DriveLikeSource:
    """Stable file ID and md5, like Drive: a move or rename changes only the path."""

    def __init__(self, data: bytes, rel_path: str):
        self.data, self.rel_path = data, rel_path

    def list_notebooks(self):
        from inkbridge.models import NotebookFile

        yield NotebookFile(None, self.rel_path, len(self.data), 0.0, "drive-1", "md5-same")

    def read_bytes(self, nb):
        return self.data


def test_drive_move_and_rename_update_notebook_and_pages(notebook_v1, publisher, transcriber):
    src = DriveLikeSource(notebook_v1.data, "Work/Meetings.note")
    engine = SyncEngine(src, publisher, transcriber, StateStore(":memory:"))
    engine.run()
    nb_id = next(iter(publisher.notebooks))

    src.rel_path = "Personal/Standups.note"
    summary = engine.run()
    assert summary.retagged == 2 and transcriber.calls == 2
    assert publisher.notebooks == {
        nb_id: {
            "file_id": notebook_v1.file_id, "name": "Standups", "folder": "Personal",
            "split": False,
        }
    }
    assert {p["folder"] for p in publisher.pages.values()} == {"Personal"}
    assert engine.run().files_skipped == 1


def test_pages_from_before_notebooks_get_linked(source_dir, publisher, transcriber):
    engine = _engine(source_dir, publisher, transcriber)
    engine.run()
    for p in publisher.pages.values():
        p["notebook"] = None
    # State as the previous release left it: tag hash without a notebook, meta_version 1.
    rows = engine.state.db.execute("SELECT sync_key FROM pages").fetchall()
    assert rows
    engine.state.db.execute("DELETE FROM notebooks")
    engine.state.db.execute("UPDATE pages SET meta_hash = 'old'")
    engine.state.db.execute("UPDATE files SET meta_version = 1")

    summary = engine.run()
    assert (summary.retagged, summary.updated) == (2, 0)
    assert transcriber.calls == 2
    nb_id = next(iter(publisher.notebooks))
    assert {p["notebook"] for p in publisher.pages.values()} == {nb_id}


# --- checkboxes -> Tasks database ---------------------------------------------------


class ScriptedTranscriber:
    def __init__(self, markdown):
        self.markdown = markdown

    def transcribe(self, page, png):
        from inkbridge.models import Transcript

        return Transcript(markdown=self.markdown if page.page_index == 0 else "", source="test")


def test_checkboxes_become_tasks_once(source_dir, publisher, notebook_v2):
    tr = ScriptedTranscriber("# Weekly\n\n- [ ] Email Dana\n- [ ] Ship parser\n- [x] Book room")
    engine = _engine(source_dir, publisher, tr)
    summary = engine.run()
    assert summary.tasks == 3
    page_one = next(pid for pid, p in publisher.pages.items() if p["text"].startswith("# Weekly"))
    assert sorted((t["text"], t["done"]) for t in publisher.tasks.values()) == [
        ("Book room", True), ("Email Dana", False), ("Ship parser", False)
    ]
    assert {t["source"] for t in publisher.tasks.values()} == {page_one}

    # Page edited on the tablet: Dana ticked, one new task. No duplicates.
    tr.markdown = "# Weekly\n\n- [x] Email Dana.\n- [ ] Ship parser\n- [x] Book room\n- [ ] Demo"
    notebook_v2.write_to(source_dir / "Work" / "Meetings.note")
    summary = engine.run()
    assert summary.tasks == 1 and len(publisher.tasks) == 4
    dana = next(t for t in publisher.tasks.values() if t["text"] == "Email Dana")
    assert dana["done"] is True
    assert publisher.calls.count("set_task_done") == 1


def test_no_tasks_database_keeps_syncing(source_dir, publisher):
    publisher.create_task = lambda *a: None
    tr = ScriptedTranscriber("- [ ] Something")
    summary = _engine(source_dir, publisher, tr).run()
    assert (summary.created, summary.tasks, summary.errors) == (2, 0, 0)


def test_existing_pages_are_reformatted_once(source_dir, publisher, transcriber):
    engine = _engine(source_dir, publisher, transcriber)
    engine.state.set_meta(format_version="1")  # first run: nothing published yet
    engine.run()
    engine.state.set_meta(format_version=None)
    pages = list(publisher.pages)
    publisher.user_edits(pages[0])  # edited in Notion: must be left alone

    engine.run()
    assert publisher.calls.count("reformat") == 1
    # Our own reformat isn't mistaken for a user edit later.
    engine.state.db.execute("UPDATE pages SET meta_hash = 'x'")
    engine.state.db.execute("UPDATE files SET meta_version = 0")
    summary = engine.run()
    assert summary.conflicts == 1 and summary.retagged == 1
    assert publisher.calls.count("reformat") == 1


def test_existing_untitled_pages_are_named_once(source_dir, publisher, transcriber):
    engine = _engine(source_dir, publisher, transcriber)
    engine.run()
    assert "name" not in publisher.calls
    engine.state.set_meta(title_version=None)
    publisher.user_edits(next(iter(publisher.pages)))  # edited in Notion: must be left alone

    engine.run()
    engine.run()
    assert publisher.calls.count("name") == 1


# --- notebooks split into one record per marked heading ----------------------------


SPLIT_V1 = ["# Meeting A\n\nAgenda", "Follow-ups for A", "# Meeting B\n\nB notes\n\n# Meeting C"]
SPLIT_V2 = [SPLIT_V1[0], "Follow-ups for A, revised", SPLIT_V1[2]]


class PageScriptTranscriber:
    """Returns a fixed transcript per page index, like Claude would for real handwriting."""

    def __init__(self, scripts, other="# Other\n\nx"):
        self.scripts, self.other, self.calls = list(scripts), other, 0

    def transcribe(self, page, png):
        from inkbridge.models import Transcript

        if page.notebook_name != "My Notebook":
            return Transcript(markdown=self.other, source="test")
        self.calls += 1
        return Transcript(markdown=self.scripts[page.page_index], source="test")


def _split_engine(source_dir, publisher, transcriber):
    from inkbridge.sync.selection import Selection

    return SyncEngine(
        LocalFolderSource(source_dir), publisher, transcriber, StateStore(":memory:"),
        split=Selection.from_strings("My Notebook"),
    )


def test_split_notebook_becomes_one_record_per_heading(tmp_path, publisher):
    from supernote.testing.notebook_fixtures import build_synthetic_notebook

    src = tmp_path / "supernote"
    build_synthetic_notebook(SPLIT_V1).write_to(src / "Work" / "My Notebook.note")
    build_synthetic_notebook(["# Other\n\nx"], seed=7).write_to(src / "Work" / "Other.note")
    tr = PageScriptTranscriber(SPLIT_V1)
    engine = _split_engine(src, publisher, tr)
    summary = engine.run()

    split = {p["text"].splitlines()[0]: p for p in publisher.pages.values() if "Meeting" in p["text"]}
    assert sorted(split) == ["# Meeting A", "# Meeting B", "# Meeting C"]
    assert split["# Meeting A"]["png"] == 2  # spans pages 1 and 2
    assert "Follow-ups for A" in split["# Meeting A"]["text"]
    assert split["# Meeting B"]["png"] == 1
    assert len(publisher.pages) == 4  # three sections + the unsplit notebook's page
    assert summary.created == 4 and tr.calls == 3

    # Page 2 changes: only Meeting A is republished, and only page 2 is transcribed again.
    tr.scripts = SPLIT_V2
    build_synthetic_notebook(SPLIT_V2).write_to(src / "Work" / "My Notebook.note")
    summary = engine.run()
    assert (summary.updated, summary.created, summary.skipped) == (1, 0, 2)
    assert tr.calls == 4
    assert "revised" in next(p for p in publisher.pages.values() if p["text"].startswith("# Meeting A"))["text"]


def test_split_prompt_reserves_level_one_headings():
    from inkbridge.ai.transcriber import build_prompt
    from inkbridge.models import Heading, PageRecord

    page = PageRecord("F", "n", "n.note", "P", 0, (Heading(2, (1, 2, 3, 4)),), (), None, "h", split=True)
    prompt = build_prompt(page)
    assert "of level 1 (#), whatever its level" in prompt
    assert "Use a level-1 heading (#) only for the marked areas" in prompt


def test_turning_split_on_and_off_replaces_records(tmp_path, publisher):
    from supernote.testing.notebook_fixtures import build_synthetic_notebook

    from inkbridge.sync.selection import Selection

    src = tmp_path / "supernote"
    build_synthetic_notebook(SPLIT_V1).write_to(src / "My Notebook.note")
    tr = PageScriptTranscriber(SPLIT_V1)
    state = StateStore(":memory:")
    plain = SyncEngine(LocalFolderSource(src), publisher, tr, state)
    plain.run()
    page_rows = set(publisher.pages)
    assert len(page_rows) == 3
    publisher.user_edits(next(iter(page_rows)))  # this one holds the user's own edits

    split = SyncEngine(
        LocalFolderSource(src), publisher, tr, state, split=Selection.from_strings("my notebook")
    )
    state.db.execute("UPDATE files SET fingerprint = 'x'")
    split.run()
    assert len(page_rows & set(publisher.pages)) == 1  # edited page kept, others trashed
    assert sum("#" in p["sync_key"] for p in publisher.pages.values()) == 3
    assert tr.calls == 6  # page transcripts weren't stored before, so once more; now they are

    state.db.execute("UPDATE files SET fingerprint = 'y'")
    split.run()
    assert tr.calls == 6  # stored transcripts reused

    # The option ticked the box in Notion, so splitting stops only when the box is unticked.
    assert all(v["split"] for v in publisher.notebooks.values())
    for v in publisher.notebooks.values():
        v["split"] = False
    plain.run()
    assert not [p for p in publisher.pages.values() if "#" in p["sync_key"]]
    assert len(publisher.pages) == 3  # back to one record per page (the edited one reused)


def _notebook_row(publisher, name):
    return next(k for k, v in publisher.notebooks.items() if v["name"] == name)


def test_split_by_heading_checkbox_in_notion(tmp_path, publisher):
    from supernote.testing.notebook_fixtures import build_synthetic_notebook

    src = tmp_path / "supernote"
    build_synthetic_notebook(SPLIT_V1).write_to(src / "My Notebook.note")
    tr = PageScriptTranscriber(SPLIT_V1)
    engine = SyncEngine(LocalFolderSource(src), publisher, tr, StateStore(":memory:"))
    engine.run()
    assert sum("#" in p["sync_key"] for p in publisher.pages.values()) == 0  # one per page

    # Ticking the box doesn't change the file; the next run still splits it.
    publisher.notebooks[_notebook_row(publisher, "My Notebook")]["split"] = True
    engine.run()
    assert sorted(p["sync_key"].count("#") for p in publisher.pages.values()) == [1, 1, 1]

    # Nothing changed: the file is skipped again.
    assert engine.run().files_skipped == 1

    # Unticking goes back to one record per page.
    publisher.notebooks[_notebook_row(publisher, "My Notebook")]["split"] = False
    engine.run()
    assert sum("#" in p["sync_key"] for p in publisher.pages.values()) == 0
    assert len(publisher.pages) == 3


def test_old_split_option_ticks_the_box_once(tmp_path, publisher):
    from supernote.testing.notebook_fixtures import build_synthetic_notebook

    src = tmp_path / "supernote"
    build_synthetic_notebook(SPLIT_V1).write_to(src / "My Notebook.note")
    build_synthetic_notebook(["# Other\n\nx"], seed=7).write_to(src / "Other.note")
    tr = PageScriptTranscriber(SPLIT_V1)
    state = StateStore(":memory:")
    SyncEngine(LocalFolderSource(src), publisher, tr, state).run()  # before the upgrade

    engine = _split_engine(src, publisher, tr)
    engine.state = state
    engine.run()  # option is new: every file is read again, the notebook's box gets ticked
    assert publisher.notebooks[_notebook_row(publisher, "My Notebook")]["split"] is True
    assert publisher.notebooks[_notebook_row(publisher, "Other")]["split"] is False
    assert sum("#" in p["sync_key"] for p in publisher.pages.values()) == 3
    assert publisher.calls.count("tick_split") == 1

    summary = engine.run()  # same choice as last run: nothing re-read, no second tick
    assert summary.files_skipped == 2 and publisher.calls.count("tick_split") == 1


def test_notion_unreachable_keeps_last_split_choice(tmp_path, publisher):
    from supernote.testing.notebook_fixtures import build_synthetic_notebook

    src = tmp_path / "supernote"
    build_synthetic_notebook(SPLIT_V1).write_to(src / "My Notebook.note")
    tr = PageScriptTranscriber(SPLIT_V1)
    engine = SyncEngine(LocalFolderSource(src), publisher, tr, StateStore(":memory:"),
                        retry_attempts=1, retry_delay=0)
    engine.run()
    publisher.notebooks[_notebook_row(publisher, "My Notebook")]["split"] = True
    engine.run()
    sections = {k for k, p in publisher.pages.items() if "#" in p["sync_key"]}
    assert len(sections) == 3

    def down():
        raise RuntimeError("Notion down")

    publisher.split_notebooks = down
    build_synthetic_notebook(SPLIT_V2).write_to(src / "My Notebook.note")
    tr.scripts = SPLIT_V2
    engine.run()
    assert {k for k, p in publisher.pages.items() if "#" in p["sync_key"]} == sections


class MarkingTranscriber(PageScriptTranscriber):
    """Page 2 carries a circled r, as the transcriber reports it."""

    def transcribe(self, page, png):
        from dataclasses import replace

        t = super().transcribe(page, png)
        return replace(t, restructure=True) if page.page_index == 1 and page.notebook_name == \
            "My Notebook" else t


def test_a_marked_page_of_a_split_notebook_is_queued_on_its_section(tmp_path, publisher):
    from supernote.testing.notebook_fixtures import build_synthetic_notebook

    src = tmp_path / "supernote"
    build_synthetic_notebook(SPLIT_V1).write_to(src / "Work" / "My Notebook.note")
    engine = _split_engine(src, publisher, MarkingTranscriber(SPLIT_V1))
    engine.run()

    [req] = engine.state.pending_cleanups()
    assert req["style"] == "restructure" and req["page_index"] == 1
    section = next(p for p, v in publisher.pages.items() if v["text"].startswith("# Meeting A"))
    assert req["notion_page_id"] == section  # the original is archived on Meeting A's record
    assert req["record_key"] != req["sync_key"]
    assert engine.state.page_text(req["sync_key"], req["content_hash"]) == SPLIT_V1[1]
    # the mark stays out of the records, and is remembered for the page
    assert all("[restructure]" not in v["text"] for v in publisher.pages.values())
    assert engine.state.get_transcript(req["sync_key"], req["content_hash"])[0].endswith(
        "[restructure]")


def test_a_recent_split_transcript_without_its_marks_is_read_again_once(tmp_path, publisher):
    from supernote.testing.notebook_fixtures import build_synthetic_notebook

    src = tmp_path / "supernote"
    build_synthetic_notebook(SPLIT_V1).write_to(src / "Work" / "My Notebook.note")
    engine = _split_engine(src, publisher, PageScriptTranscriber(SPLIT_V1))
    engine.run()
    # as saved before marks were kept: the circled r on page 2 was dropped
    engine.state.db.execute("UPDATE transcripts SET marks_kept = 0")
    engine.state.db.execute("UPDATE files SET meta_version = 0")
    engine.transcriber = MarkingTranscriber(SPLIT_V1)
    engine.run()
    assert engine.transcriber.calls == 3
    assert len(engine.state.pending_cleanups()) == 1
    engine.state.db.execute("UPDATE files SET meta_version = 0")
    engine.run()
    assert engine.transcriber.calls == 3  # read once only


def test_a_crossed_out_checkbox_closes_its_task_and_makes_no_new_one(
    source_dir, publisher, notebook_v2
):
    tr = ScriptedTranscriber("- [ ] Email Dana\n- [ ] Ship parser")
    engine = _engine(source_dir, publisher, tr)
    engine.run()
    tr.markdown = "- [ ] ~~Email Dana~~\n- [ ] Ship parser\n- [ ] ~~Never mind~~"
    notebook_v2.write_to(source_dir / "Work" / "Meetings.note")
    summary = engine.run()
    assert summary.tasks == 0
    assert {t["text"]: t["done"] for t in publisher.tasks.values()} == {
        "Email Dana": True, "Ship parser": False}


def _asks(engine):
    return {r["sync_key"] for r in engine.state.notes_pending([], "", "")}


def test_the_circled_question_mark_asks_for_notes_until_it_is_rubbed_out(
    source_dir, publisher, notebook_v2
):
    from dataclasses import replace

    class Asking(ScriptedTranscriber):
        on = True

        def transcribe(self, page, png):
            t = super().transcribe(page, png)
            return replace(t, ask_notes=self.on and page.page_index == 1)

    tr = Asking("Some text")
    engine = _engine(source_dir, publisher, tr)
    engine.run()
    assert len(_asks(engine)) == 1
    assert all("claude notes" not in p["text"] for p in publisher.pages.values())
    tr.on = False
    engine.state.db.execute("UPDATE pages SET content_hash = 'old'")
    engine.state.db.execute("UPDATE files SET meta_version = 0")
    engine.run()
    assert _asks(engine) == set()


def test_the_question_mark_in_a_split_notebook_asks_for_the_pages_sections(tmp_path, publisher):
    from dataclasses import replace

    from supernote.testing.notebook_fixtures import build_synthetic_notebook

    class Asking(PageScriptTranscriber):
        def transcribe(self, page, png):
            return replace(super().transcribe(page, png), ask_notes=page.page_index == 1)

    src = tmp_path / "supernote"
    build_synthetic_notebook(SPLIT_V1).write_to(src / "Work" / "My Notebook.note")
    engine = _split_engine(src, publisher, Asking(SPLIT_V1))
    engine.run()
    asked = _asks(engine)
    assert asked and all("#" in k for k in asked)
    assert len(asked) < len(publisher.pages)
    assert engine.state.pending_cleanups() == []  # it is no clean-up mark
    assert all("claude notes" not in p["text"] for p in publisher.pages.values())
