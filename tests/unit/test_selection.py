import pytest

from inkbridge.storage.state import StateStore
from inkbridge.sync.engine import SyncEngine
from inkbridge.sync.selection import Selection, parse_patterns


@pytest.mark.parametrize(
    "include,exclude,path,expected",
    [
        ("", "", "Work/Meetings.note", True),
        ("Work", "", "Work/Meetings.note", True),
        ("Work/", "", "Work/Sub/Deep.note", True),
        ("Work", "", "Personal/Diary.note", False),
        ("work", "", "Work/Meetings.note", True),  # case-insensitive
        ("Meetings", "", "Work/Meetings.note", True),  # bare notebook name, any depth
        ("Work/Meetings.note", "", "Work/Meetings.note", True),
        ("Work/Meet*", "", "Work/Meetings.note", True),
        ("Work/Meetings", "", "Work/Meetings Old.note", False),
        ("Work, Journal", "", "Journal.note", True),
        ("Work", "Work/Archive", "Work/Archive/2024.note", False),  # exclude wins
        ("", "Scratch*", "Scratch pad.note", False),
        ("Workout", "", "Work/Meetings.note", False),  # no partial-name prefix
    ],
)
def test_wants(include, exclude, path, expected):
    assert Selection.from_strings(include, exclude).wants(path) is expected


def test_parse_patterns_accepts_lists_and_newlines():
    assert parse_patterns(["Work/", " Journal "]) == ("work", "journal")
    assert parse_patterns("Work\nJournal,  ,") == ("work", "journal")


def test_engine_skips_unselected_notebooks(source_dir, publisher, transcriber, notebook_v1):
    notebook_v1.write_to(source_dir / "Personal" / "Diary.note")
    from inkbridge.adapters.supernote.source import LocalFolderSource

    state = StateStore(":memory:")
    engine = SyncEngine(
        LocalFolderSource(source_dir), publisher, transcriber, state,
        selection=Selection.from_strings("Work"),
    )
    summary = engine.run()
    assert summary.created == 2
    assert state.get_file("Work/Meetings.note") is not None
    assert state.get_file("Personal/Diary.note") is None  # never read


def test_list_command(source_dir, monkeypatch, capsys):
    from inkbridge.cli import main

    monkeypatch.setenv("INKBRIDGE_SOURCE", "local")
    monkeypatch.setenv("INKBRIDGE_INCLUDE", "Nothing")
    monkeypatch.setenv("INKBRIDGE_OPTIONS_FILE", "/nonexistent")
    assert main(["list", "--source", str(source_dir)]) == 0
    out = capsys.readouterr().out
    assert "skip" in out and "Work/Meetings.note" in out
    assert "0 of 1 notebooks selected" in out


def test_key_from_env_json_or_base64():
    import base64

    from inkbridge.adapters.gdrive.source import parse_key

    raw = '{"type": "service_account", "client_email": "x@y"}'
    assert parse_key(raw)["client_email"] == "x@y"
    assert parse_key(base64.b64encode(raw.encode()).decode())["client_email"] == "x@y"


def test_keyword_selects_tagged_pages_only(source_dir, publisher, transcriber):
    from inkbridge.adapters.supernote.source import LocalFolderSource

    # conftest page 1 has keyword "inkbridge", page 2 has "ideas".
    sel = Selection.from_strings(keyword="#InkBridge")
    engine = SyncEngine(
        LocalFolderSource(source_dir), publisher, transcriber, StateStore(":memory:"),
        selection=sel,
    )
    summary = engine.run()
    assert summary.created == 1
    assert transcriber.calls == 1
    assert "keyword 'inkbridge'" in sel.describe()


def test_no_keyword_means_all_pages():
    assert Selection().wants_page(())
    assert not Selection.from_strings(keyword="notion").wants_page(("ideas",))


def test_list_pages_counts_backlog(source_dir, monkeypatch, capsys, tmp_path):
    from inkbridge.cli import main

    monkeypatch.setenv("INKBRIDGE_SOURCE", "local")
    monkeypatch.delenv("INKBRIDGE_INCLUDE", raising=False)
    monkeypatch.delenv("INKBRIDGE_KEYWORD", raising=False)
    monkeypatch.setenv("INKBRIDGE_DB_PATH", str(tmp_path / "s.db"))
    monkeypatch.setenv("INKBRIDGE_OPTIONS_FILE", "/nonexistent")
    assert main(["list", "--pages", "--source", str(source_dir)]) == 0
    out = capsys.readouterr().out
    assert "2/2 pages to transcribe" in out
    assert "2 of 2 selected pages are new or changed" in out
