"""Write PDFs to Google Drive for the tablet to pick up (Phase 3). See ADR 0007.

Why not the service account? Since 2025 service accounts have no Drive storage of their own,
so they can't create files in a personal (gmail.com) My Drive, even in a folder shared with
them as Editor ("Service Accounts do not have storage quota"). Files must be created as the
user, so writing uses OAuth with the narrowest Drive scope, `drive.file`: InkBridge sees and
changes only the files and folder it created, nothing else in the Drive.

`drive.file` can't create files inside a folder it didn't make (like Supernote/Document), so
InkBridge creates its own "InkBridge" folder once and the user drags it into
Supernote/Document. InkBridge keeps access to it after the move.

The refresh token is stored next to the state DB (never in source or options). With the
OAuth app "In production" and only the non-sensitive drive.file scope, the token doesn't
expire after 7 days the way it does for apps left in "Testing".

Clean-up (ADR 0013) rewrites pages inside the owner's own notebooks, which drive.file can't
touch. With the `clean_up` option on, the /drive sign-in asks for the full `drive` scope
instead; `has_full_access` tells the clean-up pass whether the saved token has it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

log = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/drive.file"
FULL_SCOPE = "https://www.googleapis.com/auth/drive"
API = "https://www.googleapis.com/drive/v3"
UPLOAD = "https://www.googleapis.com/upload/drive/v3"
AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
FOLDER = "application/vnd.google-apps.folder"
# Desktop-app OAuth clients accept any loopback redirect. Nothing listens there: the browser
# shows "can't connect" and the user pastes that address back into InkBridge.
REDIRECT_URI = "http://127.0.0.1:8765/inkbridge"


class DriveAuthError(RuntimeError):
    """Drive writing isn't connected, or Google revoked the token. Reconnect fixes it."""


class DriveWriteError(RuntimeError):
    pass


def load_client(path: str | None, raw: str | None = None) -> dict | None:
    """OAuth client ID JSON as downloaded from Google Cloud ({"installed": {...}}), or None."""
    text = None
    if raw:
        text = raw.strip()
        if not text.startswith("{"):
            text = base64.b64decode(text).decode()
    elif path and Path(path).is_file():
        text = Path(path).read_text()
    if not text:
        return None
    data = json.loads(text)
    client = data.get("installed") or data.get("web") or data
    if not client.get("client_id") or not client.get("client_secret"):
        raise ValueError("OAuth client JSON has no client_id/client_secret")
    return client


class TokenStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> dict | None:
        if not self.path.is_file():
            return None
        return json.loads(self.path.read_text())

    def save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        tmp.replace(self.path)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


def start_auth(client: dict, full: bool = False) -> tuple[str, dict]:
    """Consent URL plus the PKCE values to keep until the user pastes the result back.
    `full` asks for the whole Drive (needed to clean up pages in the owner's notebooks)."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    pending = {"verifier": verifier, "state": secrets.token_urlsafe(16), "at": time.time()}
    url = AUTH_URI + "?" + urlencode(
        {
            "client_id": client["client_id"],
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": FULL_SCOPE if full else SCOPE,
            "access_type": "offline",
            "prompt": "consent",  # always return a refresh token
            "code_challenge": challenge.decode().rstrip("="),
            "code_challenge_method": "S256",
            "state": pending["state"],
        }
    )
    return url, pending


def parse_pasted(pasted: str, expected_state: str | None) -> str:
    """The code from the pasted address. The address must carry this attempt's `state`, so a
    code from someone else's sign-in can't be slipped in (PKCE also stops that)."""
    text = pasted.strip()
    if "code=" not in text and "error=" not in text:
        raise ValueError("That isn't the address Google sent you to. It should contain code=")
    q = parse_qs(urlparse(text).query if "?" in text else text)
    if q.get("error"):
        raise ValueError(f"Google said: {q['error'][0]}")
    if not expected_state or q.get("state", [None])[0] != expected_state:
        raise ValueError("That address is from an older attempt. Start again.")
    if not q.get("code", [""])[0]:
        raise ValueError("That address has no code. Start again.")
    return q["code"][0]


def finish_auth(client: dict, code: str, verifier: str, post=None) -> dict:
    """Exchange the code for a refresh token. Returns what TokenStore saves."""
    import requests

    resp = (post or requests.post)(
        client.get("token_uri", TOKEN_URI),
        data={
            "code": code,
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "redirect_uri": REDIRECT_URI,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise DriveAuthError(f"Google refused the code ({resp.status_code}): {resp.text[:200]}")
    data = resp.json()
    if not data.get("refresh_token"):
        raise DriveAuthError("Google returned no refresh token. Remove InkBridge's access at "
                             "myaccount.google.com/permissions and connect again.")
    return {"refresh_token": data["refresh_token"], "scope": data.get("scope", SCOPE),
            "connected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def account_email(client: dict, token: dict, session=None) -> str | None:
    """The Google account a token belongs to (shown on /drive and in the connect alert)."""
    try:
        sess = session or user_session(client, token)
        resp = sess.get(f"{API}/about", params={"fields": "user(emailAddress)"}, timeout=30)
        if resp.status_code == 200:
            return (resp.json().get("user") or {}).get("emailAddress")
    except Exception as exc:  # noqa: BLE001 - only used for display and alerts
        log.warning("couldn't read the Drive account: %s", exc)
    return None


def has_full_access(token: dict | None) -> bool:
    return bool(token) and FULL_SCOPE in (token.get("scope") or "").split()


def user_session(client: dict, token: dict):
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.credentials import Credentials

    creds = Credentials(
        token=None,
        refresh_token=token["refresh_token"],
        token_uri=client.get("token_uri", TOKEN_URI),
        client_id=client["client_id"],
        client_secret=client["client_secret"],
        scopes=(token.get("scope") or SCOPE).split(),
    )
    return AuthorizedSession(creds)


class DriveWriter:
    """Creates and updates InkBridge's own files. `session` is an authorized requests session."""

    def __init__(self, session) -> None:
        self.session = session

    def _call(self, method: str, url: str, **kw):
        try:
            resp = self.session.request(method, url, timeout=120, **kw)
        except Exception as exc:  # google.auth RefreshError on a revoked token
            if "invalid_grant" in str(exc) or "RefreshError" in type(exc).__name__:
                raise DriveAuthError(f"Google Drive access was revoked or expired: {exc}") from exc
            raise
        if resp.status_code in (401,):
            raise DriveAuthError(f"Drive {resp.status_code}: {resp.text[:200]}")
        return resp

    def _ok(self, resp):
        if resp.status_code >= 400:
            err = DriveWriteError(f"Drive {resp.status_code}: {resp.text[:300]}")
            err.status = resp.status_code
            raise err
        return resp.json() if resp.content else {}

    def get(self, file_id: str) -> dict | None:
        """Metadata, or None when the file is gone (deleted, trashed, or not ours)."""
        resp = self._call(
            "GET", f"{API}/files/{file_id}",
            params={"fields": "id,name,trashed,parents,md5Checksum,webViewLink"},
        )
        if resp.status_code == 404:
            return None
        meta = self._ok(resp)
        return None if meta.get("trashed") else meta

    def file_state(self, file_id: str) -> dict:
        """md5 and modified time of any file the token can see (clean-up's freshness check)."""
        return self._ok(
            self._call(
                "GET", f"{API}/files/{file_id}",
                params={"fields": "id,name,md5Checksum,modifiedTime,trashed",
                        "supportsAllDrives": "true"},
            )
        )

    def download(self, file_id: str) -> bytes:
        resp = self._call(
            "GET", f"{API}/files/{file_id}", params={"alt": "media", "supportsAllDrives": "true"}
        )
        self._ok_status(resp)
        return resp.content

    def _ok_status(self, resp) -> None:
        if resp.status_code >= 400:
            err = DriveWriteError(f"Drive {resp.status_code}: {resp.text[:300]}")
            err.status = resp.status_code
            raise err

    def overwrite(self, file_id: str, data: bytes) -> dict:
        """New contents for an existing file, name and folder unchanged. Needs FULL_SCOPE for a
        file InkBridge didn't create."""
        return self._ok(
            self._call(
                "PATCH", f"{UPLOAD}/files/{file_id}",
                params={"uploadType": "media", "fields": "id,md5Checksum,modifiedTime",
                        "supportsAllDrives": "true"},
                data=data,
                headers={"Content-Type": "application/octet-stream"},
            )
        )

    def keep_revision(self, file_id: str, md5: str) -> str:
        """Pin the file's current revision (Drive then never deletes it) and return its ID.
        Refuses unless that revision has `md5`: it must be the copy InkBridge is about to
        replace. Filing (ADR 0014) keeps each notebook this way before changing it."""
        data = self._ok(
            self._call(
                "GET", f"{API}/files/{file_id}/revisions",
                params={"fields": "revisions(id,md5Checksum,keepForever)", "pageSize": 1000},
            )
        )
        revisions = data.get("revisions") or []
        if not revisions or revisions[-1].get("md5Checksum") != md5:
            raise DriveWriteError("the notebook's latest Drive revision isn't the one read")
        rev = revisions[-1]
        if not rev.get("keepForever"):
            self._ok(
                self._call(
                    "PATCH", f"{API}/files/{file_id}/revisions/{rev['id']}",
                    params={"fields": "id,keepForever"}, json={"keepForever": True},
                )
            )
        return rev["id"]

    def trash(self, file_id: str) -> None:
        """Move one of InkBridge's own files to the Drive trash (recoverable for 30 days)."""
        self._ok(self._call("PATCH", f"{API}/files/{file_id}", params={"fields": "id"},
                            json={"trashed": True}))

    def create_folder(self, name: str) -> dict:
        return self._ok(
            self._call(
                "POST", f"{API}/files",
                params={"fields": "id,name,webViewLink"},
                json={"name": name, "mimeType": FOLDER},
            )
        )

    def share_read(self, file_id: str, email: str) -> None:
        """Let the service account see the folder, so it can spot annotation files there."""
        self._ok(
            self._call(
                "POST", f"{API}/files/{file_id}/permissions",
                params={"sendNotificationEmail": "false"},
                json={"role": "reader", "type": "user", "emailAddress": email},
            )
        )

    def names_in(self, folder_id: str) -> set[str]:
        """Names of InkBridge's own files in the folder (drive.file sees no others)."""
        names, token = set(), None
        while True:
            params = {
                "q": f"'{folder_id}' in parents and trashed = false",
                "fields": "nextPageToken, files(name)",
                "pageSize": 1000,
            }
            if token:
                params["pageToken"] = token
            data = self._ok(self._call("GET", f"{API}/files", params=params))
            names.update(f["name"] for f in data.get("files", []))
            token = data.get("nextPageToken")
            if not token:
                return names

    def upload(self, folder_id: str, name: str, data: bytes, props: dict[str, str],
               mime: str = "application/pdf") -> dict:
        meta = {"name": name, "parents": [folder_id], "mimeType": mime, "appProperties": props}
        return self._multipart("POST", f"{UPLOAD}/files", meta, data, mime)

    def replace(self, file_id: str, pdf: bytes, props: dict[str, str]) -> dict:
        """New contents, same file (same name and ID, so the tablet sees an update)."""
        return self._multipart("PATCH", f"{UPLOAD}/files/{file_id}", {"appProperties": props}, pdf)

    def _multipart(self, method: str, url: str, meta: dict, data: bytes,
                   mime: str = "application/pdf") -> dict:
        boundary = "inkbridge" + secrets.token_hex(8)
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(meta)}\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n"
        ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
        return self._ok(
            self._call(
                method, url,
                params={"uploadType": "multipart", "fields": "id,name,md5Checksum"},
                data=body,
                headers={"Content-Type": f"multipart/related; boundary={boundary}"},
            )
        )


def annotation_names(sa_session, folder_id: str) -> set[str] | None:
    """Every file name in the folder as the service account sees it (the tablet's .mark
    annotation files included), or None when it can't look (folder not shared with it)."""
    # Listing an unshared folder returns nothing rather than an error, so ask about it first.
    probe = sa_session.get(
        f"{API}/files/{folder_id}", params={"fields": "id", "supportsAllDrives": "true"},
        timeout=60,
    )
    if probe.status_code in (403, 404):
        return None
    names, token = set(), None
    while True:
        params = {
            "q": f"'{folder_id}' in parents and trashed = false",
            "fields": "nextPageToken, files(name)",
            "pageSize": 1000,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if token:
            params["pageToken"] = token
        resp = sa_session.get(f"{API}/files", params=params, timeout=60)
        if resp.status_code >= 400:
            raise DriveWriteError(f"Drive {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        names.update(f["name"] for f in data.get("files", []))
        token = data.get("nextPageToken")
        if not token:
            return names
