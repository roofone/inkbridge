"""Minimal HTTP surface. Phase 0: health, trigger a sync, read run history.

Run: uvicorn inkbridge.api.app:app  (bind to localhost; there is no auth yet).
"""

from __future__ import annotations

from dataclasses import asdict

from fastapi import FastAPI, HTTPException

from inkbridge.config import Settings
from inkbridge.storage.state import StateStore

app = FastAPI(title="InkBridge", version="0.0.1")


@app.get("/health")
def health() -> dict:
    return {"ok": True}


@app.get("/runs")
def runs() -> list[dict]:
    return StateStore(Settings.from_env().db_path).recent_runs()


@app.post("/sync")
def sync() -> dict:
    from inkbridge.adapters.notion.publisher import NotionPublisher
    from inkbridge.adapters.supernote.source import LocalFolderSource
    from inkbridge.ai.transcriber import build_transcriber
    from inkbridge.sync.engine import SyncEngine

    s = Settings.from_env()
    if not (s.notion_token and s.notion_data_source_id):
        raise HTTPException(400, "NOTION_TOKEN and NOTION_DATA_SOURCE_ID are not set")
    publisher = NotionPublisher.from_token(s.notion_token, s.notion_data_source_id)
    publisher.ensure_schema()
    engine = SyncEngine(
        LocalFolderSource(s.source_dir),
        publisher,
        build_transcriber(s.transcriber, s.anthropic_api_key, s.claude_model),
        StateStore(s.db_path),
        page_limit=s.page_limit,
    )
    return asdict(engine.run())
