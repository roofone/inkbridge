"""Build a SyncEngine from Settings. Shared by the CLI, the API and the watcher."""

from __future__ import annotations

from pathlib import Path

from inkbridge.config import Settings
from inkbridge.sync.selection import Selection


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
    )


def build_todoist(s: Settings, state):
    """Checkbox tasks <-> Todoist. Uses its own Notion client to find the Tasks database."""
    from inkbridge.adapters.notion.publisher import NotionPublisher
    from inkbridge.adapters.todoist import TodoistClient
    from inkbridge.sync.todoist import TodoistSync

    publisher = NotionPublisher.from_token(s.notion_token, s.notion_data_source_id)
    publisher.ensure_schema()
    return TodoistSync(TodoistClient(s.todoist_token), publisher, state, s.todoist_project)
