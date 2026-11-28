"""Publish pages to a Notion data source (API version 2025-09-03; see ADR 0003)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol

from inkbridge.models import PageRecord, Transcript

from .blocks import markdown_to_blocks

# Columns InkBridge owns in the destination database.
SCHEMA = {
    "Sync key": {"rich_text": {}},
    "Notebook": {"select": {}},
    "Page": {"number": {}},
    "Keywords": {"multi_select": {}},
    "Folder": {"select": {}},
    "Starred": {"checkbox": {}},
    "Content hash": {"rich_text": {}},
    "Transcription": {"select": {}},
    "Synced at": {"date": {}},
}


class Publisher(Protocol):
    def find(self, sync_key: str) -> str | None: ...
    def last_edited(self, notion_page_id: str) -> str: ...
    def create(self, page: PageRecord, transcript: Transcript, png: bytes) -> tuple[str, str]: ...
    def update(
        self, notion_page_id: str, page: PageRecord, transcript: Transcript, png: bytes
    ) -> str: ...
    def update_tags(self, notion_page_id: str, page: PageRecord) -> str: ...


def _title(page: PageRecord, transcript: Transcript) -> str:
    base = transcript.title or f"{page.notebook_name} p{page.page_index + 1}"
    return base[:200]


def _option(name: str) -> str:
    """Notion select/multi-select option names can't contain commas and max out at 100 chars."""
    return name.replace(",", " ").strip()[:100]


def _text(value: str) -> dict:
    return {"rich_text": [{"type": "text", "text": {"content": value}}]}


class NotionPublisher:
    def __init__(self, client, data_source_id: str) -> None:
        self.client = client
        self.data_source_id = data_source_id
        self._title_prop: str | None = None

    @classmethod
    def from_token(cls, token: str, data_source_id: str) -> NotionPublisher:
        from notion_client import Client

        return cls(Client(auth=token), data_source_id)

    # --- schema -----------------------------------------------------------------
    def ensure_schema(self) -> list[str]:
        """Add any missing InkBridge columns. Never removes or renames user columns."""
        ds = self.client.data_sources.retrieve(data_source_id=self.data_source_id)
        existing = ds["properties"]
        missing = {k: v for k, v in SCHEMA.items() if k not in existing}
        if missing:
            self.client.data_sources.update(data_source_id=self.data_source_id, properties=missing)
        self._title_prop = next(k for k, v in existing.items() if v["type"] == "title")
        return sorted(missing)

    @property
    def title_prop(self) -> str:
        if self._title_prop is None:
            self.ensure_schema()
        return self._title_prop

    # --- lookups ----------------------------------------------------------------
    def find(self, sync_key: str) -> str | None:
        res = self.client.data_sources.query(
            data_source_id=self.data_source_id,
            filter={"property": "Sync key", "rich_text": {"equals": sync_key}},
            page_size=2,
        )
        hits = [r for r in res["results"] if not r.get("in_trash") and not r.get("archived")]
        return hits[0]["id"] if hits else None

    def last_edited(self, notion_page_id: str) -> str:
        return self.client.pages.retrieve(page_id=notion_page_id)["last_edited_time"]

    # --- writes -----------------------------------------------------------------
    def _upload_png(self, png: bytes, filename: str) -> str:
        up = self.client.file_uploads.create(
            mode="single_part", filename=filename, content_type="image/png"
        )
        self.client.file_uploads.send(file_upload_id=up["id"], file=(filename, png, "image/png"))
        return up["id"]

    @staticmethod
    def _tag_properties(page: PageRecord) -> dict:
        """Columns that come from tablet metadata, not from the ink. Safe to rewrite alone."""
        keywords = list(dict.fromkeys(o for o in map(_option, page.keywords) if o))
        folder = _option(page.folder)
        return {
            "Notebook": {"select": {"name": _option(page.notebook_name) or "Untitled"}},
            "Keywords": {"multi_select": [{"name": k} for k in keywords]},
            "Folder": {"select": {"name": folder} if folder else None},
            "Starred": {"checkbox": page.starred},
        }

    def _properties(self, page: PageRecord, transcript: Transcript) -> dict:
        return {
            self.title_prop: {
                "title": [{"type": "text", "text": {"content": _title(page, transcript)}}]
            },
            "Sync key": _text(page.sync_key),
            **self._tag_properties(page),
            "Page": {"number": page.page_index + 1},
            "Content hash": _text(page.content_hash),
            "Transcription": {"select": {"name": transcript.source}},
            "Synced at": {"date": {"start": datetime.now(UTC).isoformat()}},
        }

    def _children(self, page: PageRecord, transcript: Transcript, upload_id: str) -> list[dict]:
        blocks: list[dict] = []
        if transcript.markdown:
            blocks += markdown_to_blocks(transcript.markdown)
        else:
            blocks.append(
                {
                    "object": "block",
                    "type": "callout",
                    "callout": {
                        "rich_text": [{"type": "text", "text": {"content": "Not transcribed yet."}}]
                    },
                }
            )
        blocks.append({"object": "block", "type": "divider", "divider": {}})
        blocks.append(
            {
                "object": "block",
                "type": "image",
                "image": {"type": "file_upload", "file_upload": {"id": upload_id}},
            }
        )
        return blocks

    def _append(self, block_id: str, children: list[dict]) -> None:
        for i in range(0, len(children), 100):
            self.client.blocks.children.append(block_id=block_id, children=children[i : i + 100])

    def create(self, page: PageRecord, transcript: Transcript, png: bytes) -> tuple[str, str]:
        upload_id = self._upload_png(png, f"{page.page_id}.png")
        children = self._children(page, transcript, upload_id)
        created = self.client.pages.create(
            parent={"type": "data_source_id", "data_source_id": self.data_source_id},
            properties=self._properties(page, transcript),
            children=children[:100],
        )
        if len(children) > 100:
            self._append(created["id"], children[100:])
        return created["id"], self.last_edited(created["id"])

    def update_tags(self, notion_page_id: str, page: PageRecord) -> str:
        """Rewrite only the tag columns; title, body and transcript stay as they are."""
        self.client.pages.update(page_id=notion_page_id, properties=self._tag_properties(page))
        return self.last_edited(notion_page_id)

    def update(
        self, notion_page_id: str, page: PageRecord, transcript: Transcript, png: bytes
    ) -> str:
        upload_id = self._upload_png(png, f"{page.page_id}.png")
        self.client.pages.update(
            page_id=notion_page_id, properties=self._properties(page, transcript)
        )
        # Collect first, then delete, so pagination cursors stay valid.
        old_ids: list[str] = []
        cursor = None
        while True:
            kwargs = {"block_id": notion_page_id, "page_size": 100}
            if cursor:
                kwargs["start_cursor"] = cursor
            res = self.client.blocks.children.list(**kwargs)
            old_ids += [b["id"] for b in res["results"]]
            if not res.get("has_more"):
                break
            cursor = res["next_cursor"]
        for block_id in old_ids:
            self.client.blocks.delete(block_id=block_id)
        self._append(notion_page_id, self._children(page, transcript, upload_id))
        return self.last_edited(notion_page_id)
