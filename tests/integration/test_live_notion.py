"""Live end-to-end check against a real test database. Run: pytest -m live

Needs NOTION_TOKEN and NOTION_DATA_SOURCE_ID (a throwaway test database).
"""

import os

import pytest

from inkbridge.adapters.notion.publisher import NotionPublisher
from inkbridge.adapters.supernote.source import LocalFolderSource
from inkbridge.ai.transcriber import NullTranscriber
from inkbridge.storage.state import StateStore
from inkbridge.sync.engine import SyncEngine

pytestmark = pytest.mark.live


@pytest.mark.skipif(
    not (os.getenv("NOTION_TOKEN") and os.getenv("NOTION_DATA_SOURCE_ID")),
    reason="needs NOTION_TOKEN and NOTION_DATA_SOURCE_ID",
)
def test_publish_twice_no_duplicates(source_dir, tmp_path):
    pub = NotionPublisher.from_token(
        os.environ["NOTION_TOKEN"], os.environ["NOTION_DATA_SOURCE_ID"]
    )
    pub.ensure_schema()
    state = StateStore(tmp_path / "s.db")
    engine = SyncEngine(LocalFolderSource(source_dir), pub, NullTranscriber(), state, page_limit=1)
    first = engine.run()
    second = engine.run()
    assert first.errors == 0 and second.errors == 0
    assert second.created == 0 and second.skipped == 1
