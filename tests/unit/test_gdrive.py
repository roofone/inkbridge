from inkbridge.adapters.gdrive.source import FOLDER, DriveError, DriveSource
from inkbridge.storage.state import StateStore
from inkbridge.sync.engine import SyncEngine


class Resp:
    def __init__(self, status=200, json=None, content=b""):
        self.status_code, self._json, self.content, self.text = status, json, content, "err"

    def json(self):
        return self._json


class FakeDrive:
    """Answers files.list by folder and files.get?alt=media by id."""

    def __init__(self, tree, blobs):
        self.tree, self.blobs, self.downloads, self.fail_next = tree, blobs, [], 0

    def get(self, url, params=None, timeout=None):
        if self.fail_next:
            self.fail_next -= 1
            return Resp(503)
        if params.get("alt") == "media":
            fid = url.rsplit("/", 1)[1]
            self.downloads.append(fid)
            return Resp(content=self.blobs[fid])
        folder = params["q"].split("'")[1]
        return Resp(json={"files": self.tree.get(folder, [])})


def _file(fid, name, md5, when="2026-11-27T10:00:00.000Z"):
    return {"id": fid, "name": name, "mimeType": "application/octet-stream",
            "md5Checksum": md5, "modifiedTime": when, "size": "10"}


def _drive(notebook_v1):
    tree = {
        "root": [
            {"id": "f-note", "name": "Note", "mimeType": FOLDER},
            _file("x", "readme.pdf", "m0"),
        ],
        "f-note": [{"id": "f-work", "name": "Work", "mimeType": FOLDER}],
        "f-work": [_file("n1", "Meetings.note", "md5-a")],
    }
    return FakeDrive(tree, {"n1": notebook_v1.data})


def test_lists_note_files_recursively(notebook_v1):
    src = DriveSource(_drive(notebook_v1), "root")
    files = list(src.list_notebooks())
    assert [(f.rel_path, f.source_id, f.fingerprint) for f in files] == [
        ("Note/Work/Meetings.note", "n1", "md5-a")
    ]


def test_modified_after_filters_old_notebooks(notebook_v1):
    from inkbridge.config import _date

    src = DriveSource(_drive(notebook_v1), "root", modified_after=_date("2026-11-28"))
    assert list(src.list_notebooks()) == []


def test_unchanged_drive_file_is_not_downloaded(notebook_v1, publisher, transcriber):
    drive = _drive(notebook_v1)
    engine = SyncEngine(DriveSource(drive, "root"), publisher, transcriber, StateStore(":memory:"))
    assert engine.run().created == 2
    assert engine.run().files_skipped == 1
    assert drive.downloads == ["n1"]  # second poll: listing only

    drive.tree["f-work"][0]["md5Checksum"] = "md5-b"  # tablet re-uploaded (same pages)
    again = engine.run()
    assert drive.downloads == ["n1", "n1"]
    assert (again.created, again.updated, again.skipped) == (0, 0, 2)
    assert transcriber.calls == 2


def test_drive_5xx_is_retried(notebook_v1, publisher, transcriber):
    drive = _drive(notebook_v1)
    drive.fail_next = 1
    engine = SyncEngine(DriveSource(drive, "root"), publisher, transcriber,
                        StateStore(":memory:"), 0, 3, 0.0)
    assert engine.run().created == 2


def test_drive_403_is_not_retried(notebook_v1):
    import pytest

    drive = _drive(notebook_v1)
    drive.get = lambda *a, **k: Resp(403)
    with pytest.raises(DriveError) as e:
        list(DriveSource(drive, "root").list_notebooks())
    assert e.value.status == 403
