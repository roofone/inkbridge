"""Google Drive source: lists and downloads .note files from the Supernote folder.

Auth is a Google Cloud service account with read-only Drive scope. The user shares their
Supernote folder with the service account's email as Viewer, so InkBridge can see that
folder and nothing else in their Drive. Service account keys don't expire, unlike OAuth
refresh tokens for unpublished apps (7 days). See docs/DEPLOYMENT.md.

Change detection costs one listing per poll: Drive returns each file's md5Checksum, and the
engine only downloads files whose checksum differs from the last fully synced one.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import datetime
from pathlib import PurePosixPath

from inkbridge.models import NotebookFile

log = logging.getLogger(__name__)

API = "https://www.googleapis.com/drive/v3"
SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
FOLDER = "application/vnd.google-apps.folder"
FIELDS = "nextPageToken, files(id, name, mimeType, md5Checksum, modifiedTime, size)"


class DriveError(RuntimeError):
    pass


def parse_key(value: str) -> dict:
    """Service account key as raw JSON or base64-encoded JSON."""
    import base64
    import json

    text = value.strip()
    if not text.startswith("{"):
        text = base64.b64decode(text).decode()
    return json.loads(text)


def _ts(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


class DriveSource:
    def __init__(self, session, folder_id: str, modified_after: float | None = None) -> None:
        """`session` is a requests-compatible session that adds auth (AuthorizedSession)."""
        self.session = session
        self.folder_id = folder_id
        self.modified_after = modified_after

    @classmethod
    def from_service_account(
        cls,
        credentials_file: str | None,
        folder_id: str,
        modified_after: float | None = None,
        credentials_json: str | None = None,
    ) -> DriveSource:
        """Key from a file, or from its contents (raw JSON or base64) when given."""
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        if credentials_json:
            creds = service_account.Credentials.from_service_account_info(
                parse_key(credentials_json), scopes=SCOPES
            )
        else:
            creds = service_account.Credentials.from_service_account_file(
                credentials_file, scopes=SCOPES
            )
        return cls(AuthorizedSession(creds), folder_id, modified_after)

    def _get(self, url: str, **params):
        resp = self.session.get(url, params=params, timeout=60)
        if resp.status_code >= 400:
            err = DriveError(f"Drive {resp.status_code}: {resp.text[:300]}")
            err.status = resp.status_code  # read by sync.retry
            raise err
        return resp

    def _children(self, folder_id: str) -> Iterator[dict]:
        token = None
        while True:
            params = {
                "q": f"'{folder_id}' in parents and trashed = false",
                "fields": FIELDS,
                "pageSize": 1000,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if token:
                params["pageToken"] = token
            data = self._get(f"{API}/files", **params).json()
            yield from data.get("files", [])
            token = data.get("nextPageToken")
            if not token:
                return

    def list_notebooks(self) -> Iterator[NotebookFile]:
        """Walk the folder tree. Listing is eager so a mid-walk failure fails the whole poll."""
        found: list[NotebookFile] = []
        stack = [(self.folder_id, PurePosixPath())]
        while stack:
            folder_id, prefix = stack.pop()
            for f in self._children(folder_id):
                if f["mimeType"] == FOLDER:
                    stack.append((f["id"], prefix / f["name"]))
                    continue
                if not f["name"].lower().endswith(".note"):
                    continue
                mtime = _ts(f["modifiedTime"])
                if self.modified_after and mtime < self.modified_after:
                    continue
                found.append(
                    NotebookFile(
                        path=None,
                        rel_path=(prefix / f["name"]).as_posix(),
                        size=int(f.get("size", 0)),
                        mtime=mtime,
                        source_id=f["id"],
                        fingerprint=f.get("md5Checksum") or f["modifiedTime"],
                    )
                )
        found.sort(key=lambda n: n.rel_path)
        return iter(found)

    def read_bytes(self, nb: NotebookFile) -> bytes:
        """Download only. The Drive scope is read-only, so writes are impossible."""
        return self._get(f"{API}/files/{nb.source_id}", alt="media", supportsAllDrives="true").content
