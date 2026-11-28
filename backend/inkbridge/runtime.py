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


def build_engine(s: Settings, *, source_dir=None, page_limit: int | None = None, state=None):
    from inkbridge.adapters.notion.publisher import NotionPublisher
    from inkbridge.ai.transcriber import build_transcriber
    from inkbridge.storage.state import StateStore
    from inkbridge.sync.engine import SyncEngine

    publisher = NotionPublisher.from_token(s.notion_token, s.notion_data_source_id)
    publisher.ensure_schema()
    return SyncEngine(
        source=build_source(s, source_dir),
        publisher=publisher,
        transcriber=build_transcriber(s.transcriber, s.anthropic_api_key, s.claude_model),
        state=state or StateStore(s.db_path),
        page_limit=s.page_limit if page_limit is None else page_limit,
        selection=build_selection(s),
        split=Selection.from_strings(s.split) if s.split else None,
    )
