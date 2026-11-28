"""Minimal HTTP surface: health, status, trigger a sync, run history.

`inkbridge watch` serves this on INKBRIDGE_HTTP_PORT. There is no auth: keep the port on
your LAN (the Home Assistant app and docker-compose bind it that way).
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from inkbridge.config import Settings
from inkbridge.storage.state import StateStore

app = FastAPI(title="InkBridge", version="0.1.0")


def _state() -> StateStore:
    return StateStore(Settings.from_env().db_path)


def _age(ts: str | None) -> float | None:
    if not ts:
        return None
    return (datetime.now(UTC) - datetime.fromisoformat(ts)).total_seconds()


@app.get("/health")
def health():
    """503 when the watcher hasn't completed a poll in 3 intervals (or 10 minutes)."""
    meta = _state().get_meta()
    if "last_poll_at" not in meta:
        return {"ok": True}  # not running as a watcher
    limit = max(600, 3 * int(meta.get("poll_seconds") or 1800))
    age = _age(meta.get("last_ok_at"))
    if age is None or age > limit:
        return JSONResponse(
            {"ok": False, "last_ok_at": meta.get("last_ok_at"), "error": meta.get("last_poll_error")},
            status_code=503,
        )
    return {"ok": True, "last_ok_at": meta.get("last_ok_at")}


@app.get("/status")
def status() -> dict:
    st = _state()
    meta = st.get_meta()
    return {
        "last_poll_at": meta.get("last_poll_at"),
        "last_ok_at": meta.get("last_ok_at"),
        "last_poll_error": meta.get("last_poll_error"),
        "pages_synced": st.count_pages(),
        "failing_files": st.failing_files(),
        "recent_errors": st.recent_errors(10),
        "recent_runs": [
            r for r in st.recent_runs(50) if r["created"] or r["updated"] or r["errors"]
        ][:10],
        "send_to_supernote": _send_status(st, meta),
        "annotations": _marks_status(st, meta),
    }


def _marks_status(st: StateStore, meta: dict) -> dict:
    s = Settings.from_env()
    if not s.annotations_enabled:
        return {"enabled": False}
    ds = meta.get("review_data_source_id")
    return {
        "enabled": True,
        "claude": "ok" if s.anthropic_api_key else "missing anthropic_api_key",
        "review_database": f"https://www.notion.so/{ds.replace('-', '')}" if ds else None,
        "last_run_at": meta.get("marks_last_at"),
        "last_errors": (meta.get("marks_last_errors") or "").splitlines(),
        "proposals": st.proposal_counts(),
    }


def _send_status(st: StateStore, meta: dict) -> dict:
    s = Settings.from_env()
    if not s.send_enabled:
        return {"enabled": False}
    pages = st.sent_pages()
    return {
        "enabled": True,
        "drive": "connected" if s.oauth_token_path.is_file() else "not connected: open /drive",
        "drive_problem": meta.get("send_auth"),
        "folder_url": meta.get("send_folder_url"),
        "last_run_at": meta.get("send_last_at"),
        "last_errors": (meta.get("send_last_errors") or "").splitlines(),
        "on_tablet": [
            {"title": p.title, "file": p.file_name, "version": p.version, "sent_at": p.sent_at}
            for p in pages if p.status == "active"
        ],
        "deleted_on_tablet": [p.title for p in pages if p.status == "removed"],
    }


@app.post("/send")
def send() -> dict:
    """Run one Notion → Supernote pass now instead of waiting for the next poll."""
    from inkbridge.runtime import build_outbox

    s = Settings.from_env()
    if not s.send_enabled:
        raise HTTPException(400, "set send_databases or send_inbox_page first")
    return asdict(build_outbox(s, _state()).run())


@app.post("/annotations")
def annotations() -> dict:
    """Read new pen marks and apply approved edits now instead of waiting for the next poll."""
    from inkbridge.runtime import build_annotations

    s = Settings.from_env()
    if not s.annotations_enabled:
        raise HTTPException(400, "annotations need sending set up and the service account key")
    return asdict(build_annotations(s, _state()).run())


# --- connecting Google Drive for writing (one time) ---------------------------------
_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>InkBridge: Google Drive</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:40em;margin:2em auto;padding:0 1em}}
input[type=text]{{width:100%;padding:.5em;font-size:1em}}button{{padding:.5em 1.2em;font-size:1em}}
code{{background:#eee;padding:0 .2em}}</style></head><body><h1>Google Drive for sending</h1>
{body}</body></html>"""


def _html(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(body=body), status_code=status)


@app.get("/drive", response_class=HTMLResponse)
def drive(reconnect: bool = False):
    import html
    import json

    from inkbridge.adapters.gdrive.writer import TokenStore, load_client, start_auth

    s = Settings.from_env()
    try:
        client = load_client(s.google_oauth_client, s.google_oauth_client_json)
    except ValueError as exc:
        return _html(f"<p>The OAuth client file is wrong: {html.escape(str(exc))}</p>", 400)
    if not client:
        return _html(
            "<p>First put the OAuth client file from Google Cloud in the app's config folder "
            "as <code>google-oauth-client.json</code> (next to the service account key), then "
            "reload this page. See docs/DEPLOYMENT.md, “Send Notion pages to the Supernote”.</p>"
        )
    st = _state()
    token = TokenStore(s.oauth_token_path).load()
    if token and not reconnect:
        folder = st.get_meta().get("send_folder_url")
        where = (
            f'<p>InkBridge folder: <a href="{html.escape(folder)}">open in Drive</a>. It must '
            "sit inside <b>Supernote/Document</b> for the tablet to get the PDFs.</p>"
            if folder else "<p>The InkBridge folder appears in My Drive after the next check.</p>"
        )
        return _html(
            f"<p>✅ Connected since {html.escape(token.get('connected_at', '?'))}.</p>{where}"
            '<p><a href="/drive?reconnect=1">Connect again</a> (only if Google revoked access)</p>'
        )
    url, pending = start_auth(client)
    st.set_meta(send_oauth_pending=json.dumps(pending))
    return _html(
        f'<ol><li><a href="{html.escape(url)}" target="_blank">Open Google</a>, pick your '
        "account and allow access. InkBridge asks only for files it creates itself.</li>"
        "<li>Google then sends the browser to a <code>127.0.0.1</code> page that doesn't "
        "load. That's expected.</li>"
        "<li>Copy that page's full address from the address bar and paste it here:</li></ol>"
        '<form action="/drive/finish" method="get"><input type="text" name="url" '
        'placeholder="http://127.0.0.1:8765/inkbridge?state=…&code=…" autofocus> '
        "<p><button>Connect</button></p></form>"
    )


@app.get("/drive/finish", response_class=HTMLResponse)
def drive_finish(url: str):
    import html
    import json

    from inkbridge.adapters.gdrive.writer import (
        TokenStore,
        finish_auth,
        load_client,
        parse_pasted,
    )

    s = Settings.from_env()
    st = _state()
    pending = json.loads(st.get_meta().get("send_oauth_pending") or "null")
    if not pending:
        return _html('<p>Start from <a href="/drive">/drive</a>.</p>', 400)
    try:
        client = load_client(s.google_oauth_client, s.google_oauth_client_json)
        code = parse_pasted(url, pending["state"])
        TokenStore(s.oauth_token_path).save(finish_auth(client, code, pending["verifier"]))
    except Exception as exc:  # noqa: BLE001 - show the reason, let them retry
        return _html(
            f'<p>❌ {html.escape(str(exc))}</p><p><a href="/drive">Try again</a></p>', 400
        )
    st.set_meta(send_oauth_pending=None, send_auth=None)
    folder = ""
    if s.send_enabled:
        try:
            from inkbridge.runtime import build_outbox

            build_outbox(s, st).folder()
            link = st.get_meta().get("send_folder_url")
            folder = (
                f'<p>Created the <a href="{html.escape(link)}">InkBridge folder</a> in My Drive. '
                "<b>Drag it into Supernote/Document</b> (in drive.google.com) so the tablet "
                "syncs it. InkBridge keeps access after the move.</p>"
            )
        except Exception as exc:  # noqa: BLE001
            folder = f"<p>Connected, but the folder couldn't be made yet: {html.escape(str(exc))}</p>"
    return _html(f"<p>✅ Google Drive connected.</p>{folder}")


@app.get("/runs")
def runs() -> list[dict]:
    return _state().recent_runs()


@app.post("/sync")
def sync() -> dict:
    from inkbridge.runtime import build_engine

    s = Settings.from_env()
    if problems := s.problems():
        raise HTTPException(400, "; ".join(problems))
    return asdict(build_engine(s).run())
