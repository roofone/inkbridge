"""Proposed edits from the tablet, and applying the ones the user approves (Phase 4).

InkBridge never edits a page on its own. Each annotation becomes a row in a "Proposed
edits" database next to the synced-pages database. The user reads it (the row shows the
printed text, the proposed text, and a crop of the handwriting), can fix the proposed text,
and sets Status to Apply or Dismiss. Only then does InkBridge change the page, and only if
the block still reads exactly as it did when it was printed; otherwise the row becomes
Conflict and the page is left alone.
"""

from __future__ import annotations

import logging

from inkbridge.adapters.notion.reader import plain

log = logging.getLogger(__name__)

TITLE = "Proposed edits"
NEW, APPLY, DISMISS, APPLIED, CONFLICT, FAILED = (
    "New", "Apply", "Dismiss", "Applied", "Conflict", "Failed"
)
LABELS = {
    "replace_text": "Replace text",
    "delete_block": "Delete block",
    "check": "Tick",
    "uncheck": "Untick",
    "add_text": "Add text",
    "note": "Note",
}
ACTION_OF = {v: k for k, v in LABELS.items()}


def _opts(names, colors):
    return {"select": {"options": [{"name": n, "color": c} for n, c in zip(names, colors, strict=True)]}}


SCHEMA = {
    "Status": _opts([NEW, APPLY, DISMISS, APPLIED, CONFLICT, FAILED],
                    ["blue", "green", "gray", "default", "red", "orange"]),
    "Change": _opts(list(LABELS.values()), ["purple", "red", "green", "yellow", "blue", "gray"]),
    "Page": {"rich_text": {}},
    "Block": {"url": {}},
    "Printed": {"rich_text": {}},
    "Proposed": {"rich_text": {}},
    "Handwriting": {"files": {}},
    "Confidence": _opts(["high", "medium", "low"], ["green", "yellow", "red"]),
    "Source": {"rich_text": {}},
    "Result": {"rich_text": {}},
}

TEXT_BLOCKS = {
    "paragraph", "heading_1", "heading_2", "heading_3", "bulleted_list_item",
    "numbered_list_item", "to_do", "quote", "callout", "toggle",
}


def _rt(text: str) -> list[dict]:
    """Rich text in Notion's 2000-character chunks."""
    text = text or ""
    return [{"type": "text", "text": {"content": text[i:i + 2000]}} for i in range(0, len(text), 2000)][:50]


def block_url(page_id: str, block_id: str | None) -> str:
    base = f"https://www.notion.so/{page_id.replace('-', '')}"
    return f"{base}#{block_id.replace('-', '')}" if block_id else base


class ConflictError(RuntimeError):
    """The block changed in Notion since it was printed."""


def splice(rich: list[dict], old: str, new: str) -> list[dict]:
    """New rich text for a block whose plain text goes from `old` to `new`.

    Keeps formatting and links when the change falls inside one plain text run (the usual
    case: a word or phrase replaced); otherwise the block becomes plain text.
    """
    p = 0
    while p < min(len(old), len(new)) and old[p] == new[p]:
        p += 1
    s = 0
    while s < min(len(old), len(new)) - p and old[len(old) - 1 - s] == new[len(new) - 1 - s]:
        s += 1
    start, end = p, len(old) - s
    pos = 0
    for i, r in enumerate(rich):
        t = r.get("plain_text", "")
        if r.get("type") == "text" and pos <= start and end <= pos + len(t):
            a, b = start - pos, end - pos
            content = t[:a] + new[p:len(new) - s] + t[b:]
            run = {"type": "text", "text": {"content": content, "link": (r.get("text") or {}).get("link")},
                   "annotations": r.get("annotations")}
            out = [_clean(x) for x in rich]
            out[i] = {k: v for k, v in run.items() if v is not None}
            return [x for x in out if x is not None]
        pos += len(t)
    return _rt(new)


def _clean(r: dict) -> dict | None:
    """A read rich-text item as a write item."""
    t = r.get("type")
    if t == "text":
        out = {"type": "text", "text": {"content": r["text"]["content"]}}
        if (r["text"] or {}).get("link"):
            out["text"]["link"] = r["text"]["link"]
    elif t == "mention":
        out = {"type": "mention", "mention": r["mention"]}
    elif t == "equation":
        out = {"type": "equation", "equation": r["equation"]}
    else:
        return None
    if r.get("annotations"):
        out["annotations"] = r["annotations"]
    return out


def decision(status: str | None, result: str) -> str | None:
    """Apply or Dismiss from the Status column, or from the word Apply/Dismiss typed alone
    into Result on a New row (an easy slip: Result is a text column next to Status)."""
    if status in (APPLY, DISMISS):
        return status
    word = result.strip().strip(".!").lower()
    if status == NEW and word in ("apply", "dismiss"):
        return APPLY if word == "apply" else DISMISS
    return None


class ReviewBoard:
    def __init__(self, client) -> None:
        self.client = client
        self.data_source_id: str | None = None
        self.title_prop = "Name"

    @classmethod
    def from_token(cls, token: str) -> ReviewBoard:
        from notion_client import Client

        return cls(Client(auth=token))

    # --- the database ---------------------------------------------------------------
    def ensure(self, known_id: str | None, pages_data_source_id: str | None) -> str:
        """Use the known review data source, or create one next to the synced pages."""
        if known_id:
            try:
                ds = self.client.data_sources.retrieve(data_source_id=known_id)
                if not ds.get("in_trash") and not ds.get("archived"):
                    missing = {k: v for k, v in SCHEMA.items() if k not in ds["properties"]}
                    if missing:
                        self.client.data_sources.update(data_source_id=known_id, properties=missing)
                    self.title_prop = next(
                        k for k, v in ds["properties"].items() if v["type"] == "title"
                    )
                    self.data_source_id = known_id
                    return known_id
            except Exception as exc:  # noqa: BLE001 - deleted or unshared: make a new one
                log.warning("Proposed edits database %s unavailable (%s); creating one", known_id, exc)
        if not pages_data_source_id:
            raise RuntimeError("NOTION_DATA_SOURCE_ID is needed to place the Proposed edits database")
        ds = self.client.data_sources.retrieve(data_source_id=pages_data_source_id)
        parent = ds.get("parent") or {}
        if parent.get("type") == "database_id":
            parent = self.client.databases.retrieve(database_id=parent["database_id"])["parent"]
        if parent.get("type") != "page_id":
            raise RuntimeError("the synced pages database isn't inside a page")
        found = self._existing(parent["page_id"])
        if found:
            return self.ensure(found, None)
        db = self.client.databases.create(
            parent={"type": "page_id", "page_id": parent["page_id"]},
            title=[{"type": "text", "text": {"content": TITLE}}],
            icon={"type": "emoji", "emoji": "✍️"},
            initial_data_source={"properties": {"Name": {"title": {}}, **SCHEMA}},
        )
        self.data_source_id = db["data_sources"][0]["id"]
        self.title_prop = "Name"
        log.info("created the Proposed edits database %s", db["id"])
        return self.data_source_id

    def _existing(self, page_id: str) -> str | None:
        """A "Proposed edits" database already on the page (made by an earlier install)."""
        cursor = None
        while True:
            kwargs = {"block_id": page_id, "page_size": 100}
            if cursor:
                kwargs["start_cursor"] = cursor
            res = self.client.blocks.children.list(**kwargs)
            for b in res["results"]:
                if b["type"] == "child_database" and b["child_database"].get("title") == TITLE:
                    db = self.client.databases.retrieve(database_id=b["id"])
                    sources = db.get("data_sources") or []
                    if sources:
                        return sources[0]["id"]
            if not res.get("has_more"):
                return None
            cursor = res["next_cursor"]

    def _upload_png(self, png: bytes, filename: str) -> str:
        up = self.client.file_uploads.create(
            mode="single_part", filename=filename, content_type="image/png"
        )
        self.client.file_uploads.send(file_upload_id=up["id"], file=(filename, png, "image/png"))
        return up["id"]

    def add(
        self, *, summary: str, action: str, page_id: str, page_title: str, block_id: str | None,
        printed: str, proposed: str, confidence: str, source: str, crop: bytes | None,
    ) -> str:
        props = {
            self.title_prop: {"title": _rt(summary or LABELS[action])},
            "Status": {"select": {"name": NEW}},
            "Change": {"select": {"name": LABELS[action]}},
            "Page": {"rich_text": [
                {"type": "mention", "mention": {"type": "page", "page": {"id": page_id}},
                 "plain_text": page_title}
            ]},
            "Block": {"url": block_url(page_id, block_id)},
            "Printed": {"rich_text": _rt(printed)},
            "Proposed": {"rich_text": _rt(proposed)},
            "Confidence": {"select": {"name": confidence}},
            "Source": {"rich_text": _rt(source)},
        }
        if crop:
            try:
                fid = self._upload_png(crop, "handwriting.png")
                props["Handwriting"] = {"files": [
                    {"type": "file_upload", "file_upload": {"id": fid}, "name": "handwriting.png"}
                ]}
            except Exception as exc:  # noqa: BLE001 - the row is still useful without it
                log.warning("handwriting crop upload failed: %s", exc)
        row = self.client.pages.create(
            parent={"type": "data_source_id", "data_source_id": self.data_source_id},
            properties=props,
        )
        return row["id"]

    def decided(self) -> list[dict]:
        """Rows the user set to Apply or Dismiss: [{row_id, status, proposed}]."""
        out, cursor = [], None
        while True:
            kwargs = {
                "data_source_id": self.data_source_id,
                "filter": {"or": [
                    {"property": "Status", "select": {"equals": APPLY}},
                    {"property": "Status", "select": {"equals": DISMISS}},
                    # People also type the word into Result; decision() checks the rest.
                    {"property": "Result", "rich_text": {"contains": "apply"}},
                    {"property": "Result", "rich_text": {"contains": "dismiss"}},
                ]},
                "page_size": 100,
            }
            if cursor:
                kwargs["start_cursor"] = cursor
            res = self.client.data_sources.query(**kwargs)
            for row in res["results"]:
                p = row.get("properties", {})
                status = decision(
                    ((p.get("Status") or {}).get("select") or {}).get("name"),
                    plain((p.get("Result") or {}).get("rich_text")),
                )
                if status is None:
                    continue
                out.append({
                    "row_id": row["id"],
                    "status": status,
                    "proposed": plain((p.get("Proposed") or {}).get("rich_text")),
                    "change": ((p.get("Change") or {}).get("select") or {}).get("name"),
                })
            if not res.get("has_more"):
                return out
            cursor = res["next_cursor"]

    def set_status(self, row_id: str, status: str, result: str | None = None) -> None:
        props = {"Status": {"select": {"name": status}}}
        if result is not None:
            props["Result"] = {"rich_text": _rt(result)}
        self.client.pages.update(page_id=row_id, properties=props)

    # --- applying ---------------------------------------------------------------------
    def apply(self, action: str, page_id: str, block_id: str | None, printed: str, text: str) -> str:
        """Make one approved change. Raises ConflictError if the block moved on."""
        if action in ("add_text", "note"):
            return self._add(page_id, block_id, text)
        block = self._current(block_id)
        t = block["type"]
        data = block.get(t) or {}
        rich = data.get("rich_text") if isinstance(data, dict) else None
        if rich is not None and plain(rich) != printed:
            raise ConflictError("the block was edited in Notion after it was printed")
        if action == "delete_block":
            self.client.blocks.delete(block_id=block_id)
            return "Block deleted (restore it from the page's history if needed)."
        if action in ("check", "uncheck"):
            if t != "to_do":
                raise ConflictError(f"the block is a {t}, not a to-do")
            self.client.blocks.update(block_id=block_id, to_do={"checked": action == "check"})
            return "Ticked." if action == "check" else "Unticked."
        if action == "replace_text":
            if t not in TEXT_BLOCKS or rich is None:
                raise ConflictError(f"InkBridge can't edit the text of a {t} block")
            if not text.strip():
                raise ConflictError("the proposed text is empty; use Delete block instead")
            self.client.blocks.update(block_id=block_id, **{t: {"rich_text": splice(rich, printed, text)}})
            return "Text replaced."
        raise ValueError(f"unknown change {action}")

    def _current(self, block_id: str | None) -> dict:
        if not block_id:
            raise ConflictError("no block to change")
        try:
            block = self.client.blocks.retrieve(block_id=block_id)
        except Exception as exc:
            raise ConflictError(f"the block is gone: {exc}") from exc
        if block.get("in_trash") or block.get("archived"):
            raise ConflictError("the block was deleted in Notion")
        return block

    def _add(self, page_id: str, block_id: str | None, text: str) -> str:
        if not text.strip():
            raise ConflictError("nothing to add: the proposed text is empty")
        para = [{"type": "paragraph", "paragraph": {"rich_text": _rt(text)}}]
        if block_id:
            block = self._current(block_id)
            parent = block.get("parent") or {}
            parent_id = parent.get("page_id") or parent.get("block_id") or page_id
            self.client.blocks.children.append(block_id=parent_id, children=para, after=block_id)
            return "Added after the block."
        self.client.blocks.children.append(block_id=page_id, children=para)
        return "Added at the end of the page."
