"""Minimal HTTP surface: health, status, trigger a sync, run history, Drive sign-in.

`inkbridge watch` serves this on INKBRIDGE_HTTP_PORT. The app has no login of its own. On
Home Assistant it is opened through ingress (the sidebar), so HA's login guards it, and
requests from anywhere else are refused unless `lan_access` is on. See `gate` below.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from inkbridge.config import Settings, advanced_options
from inkbridge.storage.state import StateStore
from inkbridge.sync.lock import PASS

log = logging.getLogger(__name__)

app = FastAPI(title="InkBridge", version="0.1.0", docs_url=None, redoc_url=None, openapi_url=None)

# Home Assistant's Supervisor proxies ingress (sidebar) requests from this address, after
# checking the user's HA login.
INGRESS_PROXY = "172.30.32.2"
LOOPBACK = {"127.0.0.1", "::1"}


def _host_ok(host: str, extra: tuple[str, ...]) -> bool:
    """Hosts a DNS-rebinding page can't pose as: IP literals, single-label names
    (homeassistant, localhost), mDNS/home names, and any the user allows."""
    import ipaddress

    name = host.strip().lower()
    if name.startswith("["):  # [::1]:8080
        name = name[1 : name.find("]")]
    elif name.count(":") == 1:
        name = name.rsplit(":", 1)[0]
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    name = name.rstrip(".")
    return (
        bool(name)
        and ("." not in name or name.endswith((".local", ".home.arpa")) or name in extra)
    )


def check_request(
    client: str | None, host: str, origin: str | None, method: str, s: Settings
) -> str | None:
    """Why a request is refused, or None to let it through."""
    from urllib.parse import urlparse

    if client == INGRESS_PROXY:
        return None  # HA checked the login
    if client not in LOOPBACK and not s.lan_access:
        return ("Open InkBridge from the Home Assistant sidebar. Direct access is off "
                "(app option lan_access).")
    if not _host_ok(host, s.allowed_hosts):
        return f"Unknown host {host!r}. Add it to the app option allowed_hosts if it's yours."
    if method not in ("GET", "HEAD") and origin and urlparse(origin).netloc.lower() != host.lower():
        return "Cross-site request refused."
    return None


@app.middleware("http")
async def gate(request: Request, call_next):
    s = Settings.from_env()
    why = check_request(
        request.client.host if request.client else None,
        request.headers.get("host", ""),
        request.headers.get("origin"),
        request.method,
        s,
    )
    if why:
        return PlainTextResponse(why, status_code=403)
    return await call_next(request)


def _base(request: Request) -> str:
    """Path prefix for links: HA ingress serves the app under /api/hassio_ingress/<token>."""
    if request.client and request.client.host == INGRESS_PROXY:
        import html

        return html.escape(request.headers.get("x-ingress-path", "").rstrip("/"), quote=True)
    return ""


@contextmanager
def _alone():
    """Wait for a check that is under way, so two passes never write the same thing."""
    if not PASS.acquire(timeout=40):
        raise HTTPException(409, "InkBridge is in the middle of a check: try again in a minute")
    try:
        yield
    finally:
        PASS.release()


def _state() -> StateStore:
    return StateStore(Settings.from_env().db_path)


def _age(ts: str | None) -> float | None:
    if not ts:
        return None
    return (datetime.now(UTC) - datetime.fromisoformat(ts)).total_seconds()


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    b = _base(request)
    return _html(
        f'<p><a href="{b}/status">Status</a> (JSON): last check, errors, what\'s on the '
        f'tablet.</p><p><a href="{b}/drive">Google Drive for sending</a></p>',
        title="InkBridge",
    )


@app.get("/health")
def health():
    """503 when the watcher has done nothing for 3 intervals (or half an hour): no poll
    finished and no page read, written or cleaned. Home Assistant restarts the app then, so a
    long first sync must not look like a hang."""
    st = _state()
    meta = st.get_meta()
    if "last_poll_at" not in meta:
        return {"ok": True}  # not running as a watcher
    limit = max(1800, 3 * int(meta.get("poll_seconds") or 1800))
    age = _age(meta.get("last_ok_at"))
    busy = _age(st.last_progress())
    if (age is None or age > limit) and (busy is None or busy > limit):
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
        "conflict_copies": json.loads(meta.get("conflict_copies") or "[]"),
        "recent_errors": st.recent_errors(10),
        "recent_runs": [
            r for r in st.recent_runs(1500) if r["created"] or r["updated"] or r["errors"]
        ][:10],
        "send_to_supernote": _send_status(st, meta),
        "annotations": _marks_status(st, meta),
        "todoist": _todoist_status(meta),
        "calendar": _calendar_status(st, meta),
        "weekly_review": _weekly_status(st, meta),
        "claude_notes": _notes_status(st, meta),
        "clean_up": _clean_status(st, meta),
        "advanced_options": advanced_options(),
    }


def _clean_status(st: StateStore, meta: dict) -> dict:
    s = Settings.from_env()
    if not s.clean_up:
        return {"enabled": False}
    from inkbridge.adapters.gdrive.writer import TokenStore, has_full_access

    full = has_full_access(TokenStore(s.oauth_token_path).load())
    return {
        "enabled": True,
        "font": "set" if s.handwriting_font else "missing handwriting_font",
        "drive": "full access" if full else "connect again with full access: open /drive",
        "last_run_at": meta.get("clean_last_at"),
        "last_errors": (meta.get("clean_last_errors") or "").splitlines(),
        "pages": st.cleanup_counts(),
        "undos": st.undo_counts(),
    }


def _calendar_status(st: StateStore, meta: dict) -> dict:
    s = Settings.from_env()
    if not s.calendar_id:
        return {"enabled": False}
    return {
        "enabled": True,
        "appointments": "on" if s.appointments_enabled else (
            "off" if s.anthropic_api_key else "missing anthropic_api_key"),
        "last_run_at": meta.get("calendar_last_at"),
        "last_errors": (meta.get("calendar_last_errors") or "").splitlines(),
        "events": st.calendar_counts(),
    }


def _notes_status(st: StateStore, meta: dict) -> dict:
    if not Settings.from_env().notes_enabled:
        return {"enabled": False}
    return {
        "enabled": True,
        "notebooks_ticked": len(json.loads(meta.get("notes_notebooks") or "[]")),
        "last_run_at": meta.get("notes_last_at"),
        "last_errors": (meta.get("notes_last_errors") or "").splitlines(),
        **st.note_counts(),
    }


def _weekly_status(st: StateStore, meta: dict) -> dict:
    s = Settings.from_env()
    if not s.weekly_enabled:
        return {"enabled": False}
    pages = st.weekly_pages(1)
    sent = st.get_sent(pages[0]["page_id"]) if pages else None
    return {
        "enabled": True,
        "every": f"{s.weekly_day} {s.weekly_hour:02d}:00",
        "last_made_at": meta.get("weekly_made_at"),
        "latest": pages[0]["title"] if pages else None,
        "on_tablet": bool(sent and sent.drive_file_id),
        "last_errors": [e for k in ("create", "collect")
                        for e in (meta.get(f"weekly_{k}_errors") or "").splitlines()],
    }


def _todoist_status(meta: dict) -> dict:
    if not Settings.from_env().todoist_enabled:
        return {"enabled": False}
    return {
        "enabled": True,
        "since": meta.get("todoist_since"),
        "last_run_at": meta.get("todoist_last_at"),
        "last_errors": (meta.get("todoist_last_errors") or "").splitlines(),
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
        "into_notebooks": s.send_to_notebooks,
        "last_run_at": meta.get("send_last_at"),
        "last_errors": (meta.get("send_last_errors") or "").splitlines(),
        "on_tablet": [
            {"title": p.title, "file": p.file_name, "version": p.version, "sent_at": p.sent_at,
             **({"notebook": p.target} if p.target else {})}
            for p in pages if p.status == "active"
        ],
        "waiting": [{"title": p.title, "notebook": p.target, "why": p.last_error}
                    for p in pages if p.target and p.last_error],
        "deleted_on_tablet": [p.title for p in pages if p.status == "removed"],
    }


@app.post("/send")
def send() -> dict:
    """Run one Notion → Supernote pass now instead of waiting for the next poll."""
    from inkbridge.runtime import build_outbox

    s = Settings.from_env()
    if not s.send_enabled:
        raise HTTPException(400, "set send_databases or send_inbox_page first")
    with _alone():
        return asdict(build_outbox(s, _state()).run())


@app.post("/annotations")
def annotations() -> dict:
    """Read new pen marks and apply approved edits now instead of waiting for the next poll."""
    from inkbridge.runtime import build_annotations

    s = Settings.from_env()
    if not s.annotations_enabled:
        raise HTTPException(400, "annotations need sending set up and the service account key")
    with _alone():
        return asdict(build_annotations(s, _state()).run())


async def _replay_appointments(s: Settings, record: str, text: str | None, known) -> dict:
    import asyncio

    from inkbridge.runtime import build_appointments

    if not s.anthropic_api_key:
        raise HTTPException(400, "set anthropic_api_key first")
    st = _state()
    key = st.sync_key_for(record)
    text = text or (st.last_page_text(key) if key else None)
    if not key or not text:
        raise HTTPException(400, "no saved transcript for that record")
    found = await asyncio.to_thread(build_appointments(s, st).preview, key, str(text), known)
    return {"record": record, "appointments": found}


async def _replay_transcript(s: Settings, record: str) -> dict:
    import asyncio

    from inkbridge.runtime import run_transcript_replay
    from inkbridge.sync.replay import ReplayError

    try:
        return await asyncio.to_thread(run_transcript_replay, s, _state(), record)
    except ReplayError as exc:
        raise HTTPException(400, str(exc)) from exc


async def _replay_notes(s: Settings, record: str, notebooks, post_to: str | None,
                        prompt: str | None) -> dict:
    import asyncio

    from inkbridge.runtime import run_notes_replay

    if not s.notes_enabled:
        raise HTTPException(400, "set anthropic_api_key first")
    if notebooks is not None and not (
        isinstance(notebooks, list) and all(isinstance(n, str) for n in notebooks)
    ):
        raise HTTPException(400, "notebooks is a list of names")
    try:
        return await asyncio.to_thread(run_notes_replay, s, _state(), record, notebooks, post_to,
                                       prompt)
    except (ValueError, KeyError, IndexError) as exc:  # the last two: a prompt that is off
        raise HTTPException(400, str(exc)) from exc


@app.post("/replay")
async def replay(request: Request) -> dict:
    """Development only (option dev_replay): run a record's clean-up again on its archived
    original, in memory, and return the result. Writes nothing. Body: {"record": "<Notion
    page id>", "style": "restructure" | "layout" (optional; the page's own mark otherwise),
    "post_to": "<scratch Notion page id>" (optional: the result goes there, not in the reply),
    "archive": "p14 " (optional: the archived page whose name holds this; else the first)}.
    Style "appointments" instead reads the record's saved transcript and returns what it would
    put on the calendar; "text" (optional) replaces the transcript, "known" (optional) lists events already added.
    Style "transcript" reads the record's scan again with the current prompt.
    Style "notes" returns the notes Claude would add to the record; "notebooks" (optional) names
    others to show Claude, as if ticked, and "post_to" also gets the notes as a block and
    "prompt" is tried in place of the one in ai/notes.py."""
    from inkbridge.runtime import run_replay
    from inkbridge.sync.replay import ReplayError

    s = Settings.from_env()
    if not s.dev_replay:
        raise HTTPException(404, "replay is off (app option dev_replay)")
    body = await request.json()
    record = str(body.get("record") or "").strip()
    style = body.get("style")
    post_to = str(body.get("post_to") or "").strip() or None
    archive = str(body.get("archive") or "") or None
    if record and style == "appointments":
        return await _replay_appointments(s, record, body.get("text"), body.get("known"))
    if record and style == "transcript":
        return await _replay_transcript(s, record)
    if record and style == "notes":
        return await _replay_notes(s, record, body.get("notebooks"), post_to,
                                   str(body.get("prompt") or "") or None)
    if not record or style not in (None, "restructure", "layout"):
        raise HTTPException(400, 'give {"record": "<Notion page id>"} and optionally a style')
    import asyncio

    try:
        return await asyncio.to_thread(run_replay, s, _state(), record, style, post_to, archive)
    except ReplayError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/redo")
async def redo(request: Request) -> dict:
    """Clean a page again with the current version: its archived original is put back on the
    next pass, and the pass after that cleans it again from its own mark. For a page that was
    cleaned badly, without a new mark from the tablet. Body: {"record": "<Notion page id>",
    "page": <page number in the notebook>}. A page whose clean-up failed is tried again, read
    afresh."""
    s = Settings.from_env()
    if not s.clean_up:
        raise HTTPException(404, "clean-up is off (app option clean_up)")
    body = await request.json()
    record = str(body.get("record") or "").strip()
    try:
        number = int(body.get("page") or 0)
    except (TypeError, ValueError):
        number = 0
    if not record or number < 1:
        raise HTTPException(400, 'give {"record": "<Notion page id>", "page": <number>}')
    state = _state()
    key = state.page_on_record(record, number)
    if key is None:
        raise HTTPException(404, "no such page on that record")
    if state.cleaned_for(key) is None:
        # a clean-up that failed (say, a word read as [illegible]) is tried again, read afresh
        if state.retry_cleanup(key):
            state.event(key, "clean-requested", "retry asked for (POST /redo)")
            return {"page": key, "queued": True, "retry": True}
        raise HTTPException(400, "that page has no clean-up to redo")
    queued = state.request_undo(key, "redo")
    if queued:
        state.event(key, "undo-requested", "redo asked for (POST /redo)")
    return {"page": key, "queued": queued}


@app.post("/appointments")
def appointments() -> dict:
    """Put new appointments from the notebooks on the calendar now."""
    from inkbridge.runtime import build_appointments

    s = Settings.from_env()
    if not s.appointments_enabled:
        raise HTTPException(400, "set calendar_id and anthropic_api_key first")
    with _alone():
        return asdict(build_appointments(s, _state()).run())


@app.post("/notes")
def notes() -> dict:
    """Write Claude's notes on new and changed pages now."""
    from inkbridge.runtime import build_notes

    s = Settings.from_env()
    if not s.notes_enabled:
        raise HTTPException(400, "set anthropic_api_key first")
    with _alone():
        return asdict(build_notes(s, _state()).run())


@app.post("/todoist")
def todoist(backlog: bool = False) -> dict:
    """Run one Todoist pass now instead of waiting for the next poll. `?backlog=true` also
    adds open tasks from before the token was set."""
    from inkbridge.runtime import build_todoist

    s = Settings.from_env()
    if not s.todoist_enabled:
        raise HTTPException(400, "set todoist_token first")
    with _alone():
        return asdict(build_todoist(s, _state()).run(backlog=backlog))


@app.post("/weekly")
def weekly() -> dict:
    """Make a weekly review page now; the next poll sends it to the tablet."""
    from inkbridge.runtime import build_weekly

    s = Settings.from_env()
    if not s.weekly_enabled:
        raise HTTPException(400, "set weekly_day first")
    with _alone():
        return asdict(build_weekly(s, _state()).create(force=True))


# --- connecting Google Drive for writing (one time) ---------------------------------
_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>InkBridge</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{{font:16px/1.5 system-ui,sans-serif;max-width:40em;margin:2em auto;padding:0 1em}}
input[type=text]{{width:100%;padding:.5em;font-size:1em}}button{{padding:.5em 1.2em;font-size:1em}}
code{{background:#eee;padding:0 .2em}}</style></head><body><h1>{title}</h1>
{body}</body></html>"""


def _html(body: str, status: int = 200, title: str = "Google Drive for sending") -> HTMLResponse:
    return HTMLResponse(_PAGE.format(body=body, title=title), status_code=status)


@app.get("/drive", response_class=HTMLResponse)
def drive(request: Request, reconnect: bool = False):
    import html

    from inkbridge.adapters.gdrive.writer import (
        TokenStore,
        has_full_access,
        load_client,
        start_auth,
    )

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
    b = _base(request)
    st = _state()
    token = TokenStore(s.oauth_token_path).load()
    wants_full = s.clean_up or s.send_to_notebooks
    needs_full = wants_full and token and not has_full_access(token)
    if token and not reconnect and not needs_full:
        folder = st.get_meta().get("send_folder_url")
        where = (
            f'<p>InkBridge folder: <a href="{html.escape(folder)}">open in Drive</a>. It must '
            "sit inside <b>Supernote/Document</b> for the tablet to get the PDFs.</p>"
            if folder else "<p>The InkBridge folder appears in My Drive after the next check.</p>"
        )
        account = token.get("account")
        who = f" as <b>{html.escape(account)}</b>" if account else ""
        return _html(
            f"<p>✅ Connected{who} since {html.escape(token.get('connected_at', '?'))}.</p>"
            f'{where}<p><a href="{b}/drive?reconnect=1">Connect again</a> (only if Google '
            "revoked access)</p>"
        )
    url, pending = start_auth(client, full=wants_full)
    st.set_meta(send_oauth_pending=json.dumps(pending))
    scope = (
        "Clean-up or filing into notebooks is on, so InkBridge asks for your whole Drive: it "
        "changes pages inside your notebooks."
        if wants_full else "InkBridge asks only for files it creates itself."
    )
    intro = (
        "<p>Clean-up or filing into notebooks is on and needs access to your whole Drive. "
        "Connect again below.</p>"
        if needs_full else ""
    )
    return _html(
        f'{intro}<ol><li><a href="{html.escape(url)}" target="_blank">Open Google</a>, pick '
        f"your account and allow access. {scope}</li>"
        "<li>Google then sends the browser to a <code>127.0.0.1</code> page that doesn't "
        "load. That's expected.</li>"
        "<li>Copy that page's full address from the address bar and paste it here:</li></ol>"
        f'<form action="{b}/drive/finish" method="post"><input type="text" name="url" '
        'placeholder="http://127.0.0.1:8765/inkbridge?state=…&code=…" autofocus> '
        "<p><button>Connect</button></p></form>"
    )


@app.post("/drive/finish", response_class=HTMLResponse)
async def drive_finish(request: Request):
    """POST, so the pasted address (holding the one-time code) stays out of access logs."""
    from urllib.parse import parse_qs

    from starlette.concurrency import run_in_threadpool

    form = parse_qs((await request.body()).decode(errors="replace"))
    url = (form.get("url") or [""])[0]
    return await run_in_threadpool(_drive_finish, url, _base(request))


def _drive_finish(url: str, b: str) -> HTMLResponse:
    import html

    from inkbridge.adapters.gdrive.writer import (
        TokenStore,
        account_email,
        finish_auth,
        load_client,
        parse_pasted,
    )
    from inkbridge.sync.watcher import Notifier

    s = Settings.from_env()
    st = _state()
    pending = json.loads(st.get_meta().get("send_oauth_pending") or "null")
    if not pending:
        return _html(f'<p>Start from <a href="{b}/drive">the Drive page</a>.</p>', 400)
    try:
        client = load_client(s.google_oauth_client, s.google_oauth_client_json)
        code = parse_pasted(url, pending["state"])
        token = finish_auth(client, code, pending["verifier"])
    except Exception as exc:  # noqa: BLE001 - show the reason, let them retry
        return _html(
            f'<p>❌ {html.escape(str(exc))}</p><p><a href="{b}/drive">Try again</a></p>', 400
        )
    token["account"] = account_email(client, token)
    previous = (TokenStore(s.oauth_token_path).load() or {}).get("account")
    TokenStore(s.oauth_token_path).save(token)
    st.set_meta(send_oauth_pending=None, send_auth=None)
    who = token["account"] or "an unknown account"
    msg = f"Google Drive sending is now connected as {who}"
    if previous and previous != token["account"]:
        msg += f" (was {previous})"
    log.warning("%s", msg)
    Notifier(s.notify_url).send(
        "InkBridge: Google Drive connected", msg + ". If this wasn't you, reconnect now.", []
    )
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
    shown = f" as <b>{html.escape(token['account'])}</b>" if token["account"] else ""
    return _html(f"<p>✅ Google Drive connected{shown}.</p>{folder}")


@app.get("/runs")
def runs() -> list[dict]:
    return _state().recent_runs()


@app.post("/sync")
def sync() -> dict:
    from inkbridge.runtime import build_engine

    s = Settings.from_env()
    if problems := s.problems():
        raise HTTPException(400, "; ".join(problems))
    with _alone():
        return asdict(build_engine(s).run())
