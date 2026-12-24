"""Notion side of the weekly review page (ADR 0017): what is still open, and the page itself."""

from __future__ import annotations

import logging

from .publisher import (
    MARGIN_COLUMNS,
    NOTEBOOK_RELATION,
    SKIP_WEEKLY_COLUMN,
    NotionPublisher,
    _rich_runs,
)
from .reader import plain

log = logging.getLogger(__name__)

PARENT_TITLE = "Weekly reviews"
CLOSED = "✓ "  # starts a question or follow-up line that was ticked on a weekly page


class WeeklyBoard:
    def __init__(self, publisher: NotionPublisher) -> None:
        self.publisher = publisher  # with ensure_schema() done
        self.client = publisher.client

    def _query(self, data_source_id: str, **kwargs):
        cursor = None
        while True:
            more = {"start_cursor": cursor} if cursor else {}
            res = self.client.data_sources.query(
                data_source_id=data_source_id, page_size=100, **kwargs, **more
            )
            yield from (r for r in res["results"]
                        if not (r.get("in_trash") or r.get("archived")))
            if not res.get("has_more"):
                return
            cursor = res["next_cursor"]

    def _children(self, block_id: str) -> list[dict]:
        out, cursor = [], None
        while True:
            more = {"start_cursor": cursor} if cursor else {}
            res = self.client.blocks.children.list(block_id=block_id, page_size=100, **more)
            out += res["results"]
            if not res.get("has_more"):
                return out
            cursor = res["next_cursor"]

    # --- what is open -----------------------------------------------------------------
    def left_out(self) -> tuple[set[str], set[str]]:
        """Notebooks whose "Leave out of weekly review" box is ticked: (row IDs, names)."""
        ds = self.publisher.notebooks_data_source_id
        if not ds:
            return set(), set()
        ids, names = set(), set()
        for r in self._query(ds, filter={"property": SKIP_WEEKLY_COLUMN,
                                         "checkbox": {"equals": True}}):
            ids.add(r["id"])
            for p in r["properties"].values():
                if p.get("type") == "title":
                    names.add(plain(p["title"]).replace(",", " ").strip()[:100])
        return ids, names

    def open_actions(self) -> list[dict]:
        """Tasks rows not done, oldest first: {id, text, notebook}."""
        ds = self.publisher.tasks_data_source_id
        if not ds:
            return []
        out = []
        for r in self._query(
            ds, filter={"property": "Done", "checkbox": {"equals": False}},
            sorts=[{"timestamp": "created_time", "direction": "ascending"}],
        ):
            p = r["properties"]
            title = next((plain(v["title"]) for v in p.values() if v.get("type") == "title"), "")
            out.append({"id": r["id"], "text": title,
                        "notebook": ((p.get("Notebook") or {}).get("select") or {}).get("name", "")})
        return out

    def margin_records(self) -> list[dict]:
        """Synced pages with decisions, questions or follow-ups, oldest first:
        {id, notebook, notebook_id, synced_at, decisions, questions, follow_ups}."""
        out = []
        for r in self._query(
            self.publisher.data_source_id,
            filter={"or": [{"property": c, "rich_text": {"is_not_empty": True}}
                           for c in MARGIN_COLUMNS.values()]},
            sorts=[{"timestamp": "created_time", "direction": "ascending"}],
        ):
            p = r["properties"]
            rel = (p.get(NOTEBOOK_RELATION) or {}).get("relation") or []
            out.append({
                "id": r["id"],
                "notebook": ((p.get("Notebook") or {}).get("select") or {}).get("name", ""),
                "notebook_id": rel[0]["id"] if rel else None,
                "synced_at": ((p.get("Synced at") or {}).get("date") or {}).get("start"),
                **{kind: plain((p.get(col) or {}).get("rich_text")).splitlines()
                   for kind, col in MARGIN_COLUMNS.items()},
            })
        return out

    # --- the page -----------------------------------------------------------------------
    def parent(self, known_id: str | None) -> str:
        """The "Weekly reviews" page next to the synced pages; made the first time."""
        if known_id:
            try:
                page = self.client.pages.retrieve(page_id=known_id)
                if not (page.get("in_trash") or page.get("archived")):
                    return known_id
            except Exception as exc:  # noqa: BLE001 - deleted or unshared: find or make one
                log.warning("Weekly reviews page unavailable (%s)", exc)
        ds = self.client.data_sources.retrieve(data_source_id=self.publisher.data_source_id)
        home = ds.get("parent") or {}
        if home.get("type") == "database_id":
            home = self.client.databases.retrieve(database_id=home["database_id"])["parent"]
        if home.get("type") != "page_id":
            raise RuntimeError("the synced pages database isn't inside a page")
        for b in self._children(home["page_id"]):
            if b["type"] == "child_page" and b["child_page"].get("title") == PARENT_TITLE:
                return b["id"]
        return self.client.pages.create(
            parent={"type": "page_id", "page_id": home["page_id"]},
            properties={"title": {"title": _rich_runs(PARENT_TITLE)}},
            icon={"type": "emoji", "emoji": "🗓️"},
        )["id"]

    def create_page(self, parent_id: str, title: str, blocks: list[dict]) -> tuple[str, list[str]]:
        """Make the page. Returns its ID and its block IDs, one per block given, in order."""
        page = self.client.pages.create(
            parent={"type": "page_id", "page_id": parent_id},
            properties={"title": {"title": _rich_runs(title)}},
            children=blocks[:100],
        )
        try:
            for i in range(100, len(blocks), 100):
                self.client.blocks.children.append(
                    block_id=page["id"], children=blocks[i:i + 100])
            made = self._children(page["id"])
            if [b["type"] for b in made] != [b["type"] for b in blocks]:
                raise RuntimeError("Notion returned a different page than was written")
        except Exception:
            self.client.pages.update(page_id=page["id"], in_trash=True)
            raise
        return page["id"], [b["id"] for b in made]

    def read_page(self, page_id: str) -> list[dict] | None:
        """The page's blocks as {id, type, text, checked}, or None if it was deleted."""
        page = self.client.pages.retrieve(page_id=page_id)
        if page.get("in_trash") or page.get("archived"):
            return None
        out = []
        for b in self._children(page_id):
            data = b.get(b["type"]) or {}
            out.append({"id": b["id"], "type": b["type"], "text": plain(data.get("rich_text")),
                        "checked": bool(data.get("checked"))})
        return out

    # --- back to where the item was written ---------------------------------------------
    def set_action(self, task_id: str, *, done: bool | None = None, text: str | None = None) -> None:
        if done is not None:
            self.publisher.set_task_done(task_id, done)
        if text is not None:
            self.publisher.set_task_title(task_id, text)

    def set_margin_line(self, record_id: str, kind: str, old: str, new: str) -> tuple[str, str] | None:
        """Swap one line of a record's Open questions / Follow-ups column. Returns the
        record's last-edited time before and after, or None if the line isn't there."""
        col = MARGIN_COLUMNS[kind]
        page = self.client.pages.retrieve(page_id=record_id)
        if page.get("in_trash") or page.get("archived"):
            return None
        lines = plain((page["properties"].get(col) or {}).get("rich_text")).splitlines()
        if old not in lines:
            return None
        lines[lines.index(old)] = new
        self.client.pages.update(
            page_id=record_id, properties={col: {"rich_text": _rich_runs("\n".join(lines))}}
        )
        return page["last_edited_time"], self.publisher.last_edited(record_id)
