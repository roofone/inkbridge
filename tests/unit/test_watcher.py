import json

from fastapi.testclient import TestClient

from inkbridge.adapters.supernote.source import LocalFolderSource
from inkbridge.storage.state import StateStore
from inkbridge.sync.engine import SyncEngine
from inkbridge.sync.watcher import Notifier, Watcher


class Sink:
    def __init__(self):
        self.sent = []

    def __call__(self, url, json, timeout):
        self.sent.append(json)


def test_notifier_dedupes_and_reports_recovery():
    sink = Sink()
    n = Notifier("http://hook", post=sink)
    n.report(["a: boom"], now=0)
    n.report(["a: boom"], now=60)  # same problem, soon after: quiet
    assert len(sink.sent) == 1
    n.report(["a: boom"], now=7 * 3600)  # still broken hours later: remind
    n.report(["b: new"], now=7 * 3600 + 1)  # different problem: tell right away
    n.report([], now=7 * 3600 + 2)
    assert [s["title"] for s in sink.sent] == [
        "InkBridge sync error", "InkBridge sync error", "InkBridge sync error",
        "InkBridge recovered",
    ]
    n.report([], now=7 * 3600 + 3)
    assert len(sink.sent) == 4


def test_notifier_without_url_is_silent():
    Notifier(None).report(["x"])


class BrokenSource:
    def list_notebooks(self):
        raise PermissionError("Drive 403: folder not shared")


def test_watcher_records_source_failure(publisher, transcriber, tmp_path):
    state = StateStore(tmp_path / "s.db")
    sink = Sink()
    engine = SyncEngine(BrokenSource(), publisher, transcriber, state)
    Watcher(engine, state, 120, Notifier("http://hook", post=sink)).poll_once()
    meta = state.get_meta()
    assert "folder not shared" in meta["last_poll_error"]
    assert "last_ok_at" not in meta
    assert "folder not shared" in sink.sent[0]["message"]


def test_health_and_status(source_dir, publisher, transcriber, tmp_path, monkeypatch):
    db = tmp_path / "s.db"
    monkeypatch.setenv("INKBRIDGE_DB_PATH", str(db))
    monkeypatch.setenv("INKBRIDGE_OPTIONS_FILE", str(tmp_path / "none.json"))
    from inkbridge.api.app import app

    client = TestClient(app)
    state = StateStore(db)
    state.set_meta(last_poll_at="2026-11-28T00:00:00+00:00", poll_seconds="120")
    assert client.get("/health").status_code == 503  # never succeeded

    engine = SyncEngine(LocalFolderSource(source_dir), publisher, transcriber, state)
    Watcher(engine, state, 120, Notifier(None)).poll_once()
    assert client.get("/health").status_code == 200
    body = client.get("/status").json()
    assert body["pages_synced"] == 2
    assert body["failing_files"] == []
    assert body["recent_runs"][0]["created"] == 2


def test_home_assistant_options_become_env(tmp_path, monkeypatch):
    from inkbridge.config import Settings

    opts = tmp_path / "options.json"
    opts.write_text(json.dumps({
        "notion_token": "secret_x", "notion_data_source_id": "ds",
        "source": "gdrive", "drive_folder_id": "fold", "poll_seconds": 90, "notify_url": "",
    }))
    for k in ("NOTION_TOKEN", "NOTION_DATA_SOURCE_ID", "INKBRIDGE_SOURCE",
              "INKBRIDGE_DRIVE_FOLDER_ID", "INKBRIDGE_POLL_SECONDS", "INKBRIDGE_NOTIFY_URL",
              "INKBRIDGE_GOOGLE_CREDENTIALS", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("INKBRIDGE_OPTIONS_FILE", str(opts))
    s = Settings.from_env()
    assert (s.notion_token, s.source, s.drive_folder_id, s.poll_seconds) == (
        "secret_x", "gdrive", "fold", 90)
    assert s.notify_url is None
    # Options override image ENV defaults; an empty list clears them.
    monkeypatch.setenv("INKBRIDGE_INCLUDE", "Notion")
    monkeypatch.setenv("INKBRIDGE_POLL_SECONDS", "1800")
    opts.write_text(json.dumps({"include": [], "poll_seconds": 300}))
    s = Settings.from_env()
    assert (s.include, s.poll_seconds) == (None, 300)
    assert any("GOOGLE_CREDENTIALS" in p for p in s.problems())


def test_watcher_runs_send_pass_and_recovers_after_drive_connect(
    source_dir, publisher, transcriber, tmp_path
):
    from inkbridge.adapters.gdrive.writer import DriveAuthError
    from inkbridge.sync.outbox import SendSummary

    state = StateStore(tmp_path / "s.db")
    sink = Sink()
    engine = SyncEngine(LocalFolderSource(source_dir), publisher, transcriber, state)
    connected = {"ok": False}

    class FakeOutbox:
        def run(self):
            return SendSummary(sent=1)

    def factory():
        if not connected["ok"]:
            raise DriveAuthError("Google Drive isn't connected yet")
        return FakeOutbox()

    w = Watcher(engine, state, 120, Notifier("http://hook", post=sink), factory)
    w.poll_once()
    assert "isn't connected" in sink.sent[-1]["message"]
    assert "isn't connected" in state.get_meta()["send_auth"]
    assert "last_ok_at" in state.get_meta()  # notebook sync still ran
    connected["ok"] = True
    w.poll_once()
    assert sink.sent[-1]["title"] == "InkBridge recovered"
    assert state.get_meta()["send_auth"] is None
