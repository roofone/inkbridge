"""Settings from environment (and .env). Secrets are read here and nowhere else."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    source_dir: Path
    db_path: Path
    page_limit: int
    notion_token: str | None
    notion_data_source_id: str | None
    transcriber: str
    anthropic_api_key: str | None
    claude_model: str

    @classmethod
    def from_env(cls) -> Settings:
        load_dotenv()
        return cls(
            source_dir=Path(os.getenv("INKBRIDGE_SOURCE_DIR", "./samples")),
            db_path=Path(os.getenv("INKBRIDGE_DB_PATH", "./data/inkbridge.db")),
            page_limit=int(os.getenv("INKBRIDGE_PAGE_LIMIT", "1")),
            notion_token=os.getenv("NOTION_TOKEN") or None,
            notion_data_source_id=os.getenv("NOTION_DATA_SOURCE_ID") or None,
            transcriber=os.getenv("INKBRIDGE_TRANSCRIBER", "auto"),
            anthropic_api_key=os.getenv("ANTHROPIC_API_KEY") or None,
            claude_model=os.getenv("INKBRIDGE_CLAUDE_MODEL", "claude-opus-5-5"),
        )
