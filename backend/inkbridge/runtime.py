"""Build a SyncEngine from Settings. Shared by the CLI, the API and the watcher."""

from __future__ import annotations

import logging
from pathlib import Path

from inkbridge.config import Settings
from inkbridge.sync.selection import Selection

log = logging.getLogger(__name__)


def build_selection(s: Settings) -> Selection:
    return Selection.from_strings(s.include, s.exclude, s.keyword)


def build_source(s: Settings, source_dir: str | Path | None = None):
    if s.source == "gdrive":
        from inkbridge.adapters.gdrive import DriveSource

        return DriveSource.from_service_account(
            s.google_credentials, s.drive_folder_id, s.modified_after, s.google_credentials_json
        )
    from inkbridge.adapters.supernote.source import LocalFolderSource

    return LocalFolderSource(Path(source_dir or s.source_dir))


def build_preferences(s: Settings, state):
    """Reads the Writing preferences page in Notion (None when preferences are off)."""
    if not s.preferences or not (s.notion_token and s.notion_data_source_id):
        return None
    from inkbridge.adapters.notion.preferences import Preferences

    return Preferences.from_token(s.notion_token, s.notion_data_source_id, state).text


def build_engine(s: Settings, *, source_dir=None, page_limit: int | None = None, state=None):
    from inkbridge.adapters.notion.publisher import NotionPublisher
    from inkbridge.ai.transcriber import build_transcriber
    from inkbridge.storage.state import StateStore
    from inkbridge.sync.engine import SyncEngine

    publisher = NotionPublisher.from_token(s.notion_token, s.notion_data_source_id)
    publisher.ensure_schema()
    state = state or StateStore(s.db_path)
    transcriber = build_transcriber(
        s.transcriber, s.anthropic_api_key, s.claude_model, build_preferences(s, state)
    )
    return SyncEngine(
        source=build_source(s, source_dir),
        publisher=publisher,
        transcriber=transcriber,
        state=state,
        page_limit=s.page_limit if page_limit is None else page_limit,
        selection=build_selection(s),
        split=Selection.from_strings(s.split) if s.split else None,
    )


def service_account_email(s: Settings) -> str | None:
    """The service account's address, to share InkBridge's Drive folder with it."""
    import json

    try:
        if s.google_credentials_json:
            from inkbridge.adapters.gdrive.source import parse_key

            return parse_key(s.google_credentials_json).get("client_email")
        if s.google_credentials and Path(s.google_credentials).is_file():
            return json.loads(Path(s.google_credentials).read_text()).get("client_email")
    except Exception:  # noqa: BLE001 - only costs in-place updates
        return None
    return None


def build_drive_writer(s: Settings):
    """DriveWriter acting as the user (OAuth, drive.file). Raises DriveAuthError with the fix."""
    from inkbridge.adapters.gdrive.writer import (
        DriveAuthError,
        DriveWriter,
        TokenStore,
        load_client,
        user_session,
    )

    client = load_client(s.google_oauth_client, s.google_oauth_client_json)
    if not client:
        raise DriveAuthError(
            "no Google OAuth client: put google-oauth-client.json in the app's config folder"
        )
    token = TokenStore(s.oauth_token_path).load()
    if not token:
        raise DriveAuthError("Google Drive isn't connected yet: open the status page's /drive")
    return DriveWriter(user_session(client, token))


def _sa_session(s: Settings):
    from inkbridge.adapters.gdrive.source import DriveSource

    return DriveSource.from_service_account(
        s.google_credentials, s.drive_folder_id or "", None, s.google_credentials_json
    ).session


def build_annotations(s: Settings, state):
    """Pen marks on sent PDFs -> the Proposed edits database. Needs the service account
    (to see the tablet's .mark files) and a Claude key (to read the handwriting)."""
    from inkbridge.adapters.notion.review import ReviewBoard
    from inkbridge.ai.annotations import ClaudeAnnotationReader
    from inkbridge.sync.annotations import Annotations, DriveFolder

    if not s.anthropic_api_key:
        raise RuntimeError("reading annotations needs anthropic_api_key")
    return Annotations(
        folder=DriveFolder(_sa_session(s)),
        board=ReviewBoard.from_token(s.notion_token),
        reader=ClaudeAnnotationReader(
            api_key=s.anthropic_api_key,
            model=s.claude_model,
            preferences=build_preferences(s, state),
        ),
        state=state,
        pages_data_source_id=s.notion_data_source_id,
        auto_apply=s.auto_apply,
    )


def handwriting_font_loader(s: Settings, needed: bool = False):
    """A function returning the handwriting font's bytes (None when off or unreadable),
    re-read at most every 10 minutes so a new font is picked up without a restart.

    `handwriting_font` is a Google Drive link or file ID the service account can read (for
    example a font file in the Supernote folder on Drive), or a local file path."""
    import re
    import time

    if not ((s.handwriting or needed) and s.handwriting_font):
        return lambda: None
    ref = s.handwriting_font.strip()
    cache: dict = {"at": 0.0, "font": None}

    def fetch() -> bytes:
        if ref.startswith("/"):
            return Path(ref).read_bytes()
        from inkbridge.adapters.gdrive.source import API

        m = re.search(r"/d/([\w-]{10,})|[?&]id=([\w-]{10,})", ref)
        file_id = (m.group(1) or m.group(2)) if m else ref
        resp = _sa_session(s).get(
            f"{API}/files/{file_id}", params={"alt": "media", "supportsAllDrives": "true"},
            timeout=60,
        )
        resp.raise_for_status()
        return resp.content

    def load() -> bytes | None:
        if time.monotonic() - cache["at"] < 600 and cache["at"]:
            return cache["font"]
        try:
            data = fetch()
            if data[:4] not in (b"OTTO", b"\x00\x01\x00\x00", b"true"):
                raise ValueError("not an OpenType or TrueType font")
            cache["font"] = data
        except Exception as e:  # noqa: BLE001 - any failure means typed text, not no PDF
            log.warning("handwriting font not loaded (%s); sending typed text", e)
            cache["font"] = None
        cache["at"] = time.monotonic()
        return cache["font"]

    return load


def build_outbox(s: Settings, state):
    from inkbridge.adapters.notion.reader import NotionReader
    from inkbridge.sync.outbox import Outbox

    sa_names = None
    if s.google_credentials_json or (s.google_credentials and Path(s.google_credentials).is_file()):
        from inkbridge.adapters.gdrive.writer import annotation_names

        session = _sa_session(s)

        def sa_names(folder_id: str):
            return annotation_names(session, folder_id)

    return Outbox(
        reader=NotionReader.from_token(s.notion_token),
        writer=build_drive_writer(s),
        state=state,
        data_sources=list(s.send_databases),
        inbox_page=s.send_inbox_page,
        folder_name=s.send_folder_name,
        sa_names=sa_names,
        sa_email=service_account_email(s),
        limit=s.send_limit,
        notes_page=s.send_notes_page,
        render=_render_with(handwriting_font_loader(s)),
        filer=build_filer(s, state) if s.send_to_notebooks else None,
        clear_inbox=s.send_clear_inbox,
        extra=build_weekly(s, state).to_send if s.weekly_enabled else None,
    )


def build_filer(s: Settings, state):
    """Files sent pages into matching notebooks (ADR 0014)."""
    from inkbridge.adapters.gdrive.writer import TokenStore, has_full_access
    from inkbridge.sync.filing import NotebookFiler

    matcher = None
    if s.anthropic_api_key:
        from inkbridge.ai.matcher import ClaudeNotebookMatcher

        matcher = ClaudeNotebookMatcher(api_key=s.anthropic_api_key, model=s.claude_model)
    return NotebookFiler(
        state=state,
        writer_factory=lambda: build_drive_writer(s),
        has_full_access=lambda: has_full_access(TokenStore(s.oauth_token_path).load()),
        matcher=matcher,
        quiet_seconds=s.clean_quiet_minutes * 60,
        notes_folder=s.drive_folder_id if s.source == "gdrive" else None,
    )


def _render_with(font):
    from inkbridge.rendering.pdf import render

    def go(doc, notes_page):
        return render(doc, notes_page, font=font())

    return go


def build_cleanup(s: Settings, state):
    """Rewrites pages marked for clean-up in the handwriting font (ADR 0013)."""
    from inkbridge.adapters.gdrive.writer import TokenStore, has_full_access
    from inkbridge.adapters.notion.publisher import NotionPublisher
    from inkbridge.sync.cleanup import CleanupPass

    publisher = NotionPublisher.from_token(s.notion_token, s.notion_data_source_id)
    publisher.ensure_schema()
    return CleanupPass(
        state=state,
        publisher=publisher,
        writer_factory=lambda: build_drive_writer(s),
        has_full_access=lambda: has_full_access(TokenStore(s.oauth_token_path).load()),
        font=handwriting_font_loader(s, needed=True),
        quiet_seconds=s.clean_quiet_minutes * 60,
        labeller=_layout_reader(s),
        tidy=s.clean_layout == "tidy",
        notebooks=s.clean_notebooks,
        keep_original=s.clean_keep_original,
        line_rules=s.clean_line_rules,
        transcriber=_cleanup_transcriber(s, state),
    )


def _cleanup_transcriber(s: Settings, state):
    """Reads a page again when its clean-up is redone; None without a Claude key."""
    if not s.anthropic_api_key:
        return None
    from inkbridge.ai.transcriber import build_transcriber

    return build_transcriber(
        s.transcriber, s.anthropic_api_key, s.claude_model, build_preferences(s, state)
    )


def run_replay(s: Settings, state, record_id: str, style: str | None = None,
               post_to: str | None = None, archive: str | None = None) -> dict:
    """Development replay of one record's clean-up, in memory (sync/replay.py)."""
    from inkbridge.adapters.notion.publisher import NotionPublisher
    from inkbridge.ai.transcriber import build_transcriber
    from inkbridge.sync.cleanup import CleanupPass
    from inkbridge.sync.replay import post_result, replay_record

    publisher = NotionPublisher.from_token(s.notion_token, s.notion_data_source_id)
    transcriber = build_transcriber(
        s.transcriber, s.anthropic_api_key, s.claude_model, build_preferences(s, state)
    )
    cleanup = CleanupPass(
        state=None, publisher=None, writer_factory=lambda: None,
        has_full_access=lambda: False, font=handwriting_font_loader(s, needed=True),
        labeller=_layout_reader(s), tidy=s.clean_layout == "tidy", line_rules=s.clean_line_rules,
    )
    out = replay_record(publisher, record_id, transcriber, cleanup, style, archive)
    return post_result(publisher, post_to, out) if post_to else out


def run_transcript_replay(s: Settings, state, record_id: str) -> dict:
    """Development: a record's scan read again with the current prompt. Writes nothing."""
    from inkbridge.adapters.notion.publisher import NotionPublisher
    from inkbridge.sync.replay import ReplayError, replay_transcript

    reader = _cleanup_transcriber(s, state)
    if reader is None:
        raise ReplayError("set anthropic_api_key first")
    publisher = NotionPublisher.from_token(s.notion_token, s.notion_data_source_id)
    return replay_transcript(publisher, record_id, reader)


def _layout_reader(s: Settings):
    """Claude reading a page's layout, when clean-up should keep it."""
    if s.clean_layout == "reflow" or not s.anthropic_api_key:
        return None
    from inkbridge.ai.layout import ClaudeLayout

    return ClaudeLayout(api_key=s.anthropic_api_key, model=s.claude_model)


def build_weekly(s: Settings, state):
    """The weekly review page (ADR 0017)."""
    from inkbridge.adapters.notion.publisher import NotionPublisher
    from inkbridge.adapters.notion.weekly import WeeklyBoard
    from inkbridge.sync.weekly import Weekly

    publisher = NotionPublisher.from_token(s.notion_token, s.notion_data_source_id)
    publisher.ensure_schema()
    return Weekly(WeeklyBoard(publisher), state, s.weekly_day, s.weekly_hour, build_calendar(s),
                  notebooks=s.send_to_notebooks)


def build_todoist(s: Settings, state):
    """Checkbox tasks <-> Todoist. Uses its own Notion client to find the Tasks database."""
    from inkbridge.adapters.notion.publisher import NotionPublisher
    from inkbridge.adapters.todoist import TodoistClient
    from inkbridge.sync.todoist import TodoistSync

    publisher = NotionPublisher.from_token(s.notion_token, s.notion_data_source_id)
    publisher.ensure_schema()
    return TodoistSync(
        TodoistClient(s.todoist_token), publisher, state, s.todoist_project,
        sections=s.todoist_sections,
    )


def build_calendar(s: Settings):
    """The owner's Google calendar (CalendarClient), or None when calendar_id is empty."""
    if not s.calendar_id:
        return None
    from inkbridge.adapters.gcalendar import CalendarClient

    return CalendarClient.from_service_account(
        s.calendar_id, s.google_credentials, s.google_credentials_json
    )


def build_appointments(s: Settings, state):
    """Appointments written in the notebooks -> the calendar (ADR 0016)."""
    from inkbridge.ai.appointments import ClaudeAppointmentReader
    from inkbridge.sync.appointments import AppointmentSync

    reader = ClaudeAppointmentReader(
        api_key=s.anthropic_api_key, model=s.claude_model, preferences=build_preferences(s, state)
    )
    return AppointmentSync(build_calendar(s), reader, state)


def build_notes(s: Settings, state):
    """Claude's notes at the bottom of pages (ADR 0018)."""
    from inkbridge.adapters.notion.notes import NotesBoard
    from inkbridge.adapters.notion.publisher import NotionPublisher
    from inkbridge.ai.notes import ClaudeNoteReader
    from inkbridge.sync.notes import NotesPass

    publisher = NotionPublisher.from_token(s.notion_token, s.notion_data_source_id)
    publisher.ensure_schema()
    reader = ClaudeNoteReader(
        api_key=s.anthropic_api_key, model=s.claude_model, preferences=build_preferences(s, state)
    )
    return NotesPass(NotesBoard(publisher), reader, state, tablet=_tablet_notes(s, state))


def _tablet_notes(s: Settings, state):
    """Writes the notes a page asked for onto the page; None without clean-up, whose Drive
    access and font it uses."""
    if not s.clean_up:
        return None
    from inkbridge.adapters.gdrive.writer import TokenStore, has_full_access
    from inkbridge.sync.tablet_notes import TabletNotes

    return TabletNotes(
        state, lambda: build_drive_writer(s),
        lambda: has_full_access(TokenStore(s.oauth_token_path).load()),
        handwriting_font_loader(s, needed=True), s.clean_quiet_minutes * 60,
    )


def run_notes_replay(s: Settings, state, record_id: str, notebooks: list[str] | None = None,
                     post_to: str | None = None, prompt: str | None = None) -> dict:
    """Development: the notes a record would get. The record isn't touched; with `post_to`
    they are added to that scratch page, as they would look; `prompt` is tried in place of
    ai.notes.PROMPT."""
    from inkbridge.ai.notes import Note

    notes = build_notes(s, state)
    if prompt:
        notes.reader.prompt = prompt
    out = notes.preview(record_id, notebooks)
    if post_to and out["notes"]:
        notes.board.append(post_to, [Note.from_dict(n) for n in out["notes"]])
    return out
