"""Publish pages to a Notion data source (API version 2025-09-03; see ADR 0003)."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Protocol

from inkbridge.models import PageRecord, Transcript, drop_crossed, first_line_title

from .blocks import markdown_to_blocks, restyle_rich_text

log = logging.getLogger(__name__)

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
    "Highlights": {"rich_text": {}},
    # Words the transcriber wasn't sure of (written "word [?]"), to check against the page.
    "Check words": {"rich_text": {}},
    # Meeting-note margin symbols (actions are checkboxes and go to the Tasks database).
    "Decisions": {"rich_text": {}},
    "Open questions": {"rich_text": {}},
    "Follow-ups": {"rich_text": {}},
    # Clean-up (ADR 0013): the owner ticks the box (or draws a circled c on the page) to have
    # the page rewritten in their font; the page's original .note is kept in "Original".
    "Clean up": {"checkbox": {}},
    # Tick to have the page reorganised as a note-taker would, in the owner's font.
    "Restructure": {"checkbox": {}},
    # Tick to undo the page's clean-up: the page goes back to how it was written.
    "Undo clean-up": {"checkbox": {}},
    "Original": {"files": {}},
}
CLEAN_COLUMN = "Clean up"
UNDO_COLUMN = "Undo clean-up"
RESTRUCTURE_COLUMN = "Restructure"
ORIGINAL_COLUMN = "Original"
# Notion's single-part upload limit; a bigger notebook isn't archived, so isn't cleaned.
MAX_UPLOAD = 20 * 1024 * 1024
_UNSURE = re.compile(r"([\w'’-]+(?:\s[\w'’-]+)?)\s(?:\[\?\]|\(\?\))")


def unsure_words(markdown: str) -> list[str]:
    """Each word the transcriber marked " [?]" (older pages: " (?)"), once, in page order."""
    return list(dict.fromkeys(m.group(1).split()[-1] for m in _UNSURE.finditer(drop_crossed(markdown or ""))))


MARGIN_COLUMNS = {"decisions": "Decisions", "questions": "Open questions", "follow_ups": "Follow-ups"}

# Relation from each synced page to its row in the Notebooks database, and the name of the
# matching column InkBridge creates on the Notebooks side.
NOTEBOOK_RELATION = "Notebook page"
NOTEBOOK_PAGES = "Pages"
NOTEBOOKS_TITLE = "Notebooks"
# Tasks database: one row per checkbox, linked back to the page it was written on.
TASK_RELATION = "Tasks"
TASK_SOURCE = "Source page"
TASKS_TITLE = "Tasks"
TASK_SCHEMA = {
    "Done": {"checkbox": {}},
    "Task ID": {"rich_text": {}},
    "Notebook": {"select": {}},
    # Link to the task in Todoist, when the Todoist option is on.
    "Todoist": {"url": {}},
}

SPLIT_COLUMN = "Split by heading"
SKIP_WEEKLY_COLUMN = "Leave out of weekly review"
NOTES_COLUMN = "Claude's notes"

# Views of a notebook's pages shown in the body of its Notebooks row, so the pages can be
# browsed like sub-pages: a list in page order, and the scans as a gallery.
PAGE_VIEWS = (("Pages", "list", None), ("Scans", "gallery", {"type": "page_content"}))

# Columns of the Notebooks database (one row per .note file). "Name" is its title column.
NOTEBOOK_SCHEMA = {
    "Folder": {"select": {}},
    "Notebook ID": {"rich_text": {}},
    "Path": {"rich_text": {}},
    # Ticked by the owner: publish this notebook as one record per marked heading.
    SPLIT_COLUMN: {"checkbox": {}},
    # Ticked by the owner: this notebook's items stay off the weekly review page (ADR 0017).
    SKIP_WEEKLY_COLUMN: {"checkbox": {}},
    # Ticked by the owner: Claude adds short notes under this notebook's new pages (ADR 0018).
    NOTES_COLUMN: {"checkbox": {}},
}


class Publisher(Protocol):
    def find(self, sync_key: str) -> str | None: ...
    def last_edited(self, notion_page_id: str) -> str: ...
    def trash(self, notion_page_id: str) -> None: ...
    def create(
        self, page: PageRecord, transcript: Transcript, png: bytes, notebook: str | None = None
    ) -> tuple[str, str]: ...
    def update(
        self,
        notion_page_id: str,
        page: PageRecord,
        transcript: Transcript,
        png: bytes,
        notebook: str | None = None,
    ) -> str: ...
    def update_tags(
        self, notion_page_id: str, page: PageRecord, notebook: str | None = None
    ) -> str: ...
    def upsert_notebook(
        self, file_id: str, name: str, folder: str, rel_path: str, known_id: str | None = None
    ) -> str | None: ...


def _title(page: PageRecord, transcript: Transcript) -> str:
    """The page's heading, else its first line, else (a blank page) notebook and number."""
    base = (transcript.title or first_line_title(transcript.markdown.splitlines())
            or f"{page.notebook_name} p{page.page_index + 1}")
    return base[:200]


_NUMBERED = re.compile(r" p\d+$")  # the name a page with no heading used to get


def _body_title(blocks: list[dict]) -> str | None:
    """first_line_title for a page already in Notion. None if it has a heading of its own."""
    kinds = [b["type"] for b in blocks]
    if "divider" not in kinds:
        return None
    if kinds[0] == "heading_3" and _block_text(blocks[0]) in ("Actions", *MARGIN_COLUMNS.values()):
        blocks = blocks[kinds.index("divider") + 1 :]  # past the summary (summary_blocks)
    if any(b["type"].startswith("heading_") for b in blocks):
        return None
    return first_line_title(_block_text(b) for b in blocks)


def _block_text(block: dict) -> str:
    runs = (block.get(block["type"]) or {}).get("rich_text") or []
    text = "".join(r.get("plain_text") or r.get("text", {}).get("content", "") for r in runs)
    return f"> {text}" if block["type"] == "quote" else text


def _option(name: str) -> str:
    """Notion select/multi-select option names can't contain commas and max out at 100 chars."""
    return name.replace(",", " ").strip()[:100]


def _rich_runs(value: str) -> list[dict]:
    return [{"type": "text", "text": {"content": value[:2000]}}] if value else []


def summary_blocks(transcript: Transcript) -> list[dict]:
    """Sections at the top of the page body for meeting notes: Actions, Decisions, Open
    questions, Follow-ups, each only when it has items, then a divider. Only pages with a ◆, ?
    or → item get one, so a plain to-do list isn't repeated above itself. The items stay where
    they were written in the transcript below."""
    margin = transcript.margin_items
    if not any(margin.values()):
        return []
    sections = [
        ("Actions", [("☑ " if done else "☐ ") + text for text, done in transcript.tasks]),
        *((MARGIN_COLUMNS[kind], margin[kind]) for kind in MARGIN_COLUMNS),
    ]
    blocks: list[dict] = []
    for heading, items in sections:
        if not items:
            continue
        blocks.append(
            {"object": "block", "type": "heading_3",
             "heading_3": {"rich_text": [{"type": "text", "text": {"content": heading}}]}}
        )
        blocks += [
            {"object": "block", "type": "bulleted_list_item",
             "bulleted_list_item": {"rich_text": _rich_runs(item)}}
            for item in items
        ]
    if blocks:
        blocks.append({"object": "block", "type": "divider", "divider": {}})
    return blocks


def notion_url(page_id: str) -> str:
    return f"https://www.notion.so/{page_id.replace('-', '')}"


def _text(value: str) -> dict:
    return {"rich_text": [{"type": "text", "text": {"content": value[:2000]}}]}


def _plain_runs(runs: list[dict] | None) -> str:
    return "".join(r.get("plain_text") or (r.get("text") or {}).get("content", "")
                   for r in runs or [])


def _shown(block: dict) -> tuple | None:
    """What a block says and how it looks, for telling whether it was edited. None for one that
    InkBridge doesn't write (a link, a colour, something nested)."""
    kind = block["type"]
    if kind in ("divider", "image"):
        return (kind,)
    body = block.get(kind) or {}
    if block.get("has_children") or body.get("color", "default") != "default":
        return None
    looks: list[tuple[str, frozenset]] = []
    for r in body.get("rich_text") or []:
        marks = r.get("annotations") or {}
        if (r.get("text") or {}).get("link") or r.get("href") \
                or marks.get("color", "default") != "default":
            return None
        style = frozenset(k for k, v in marks.items() if v is True)
        looks += [(c, style) for c in _plain_runs([r])]
    return kind, tuple(looks), bool(body.get("checked"))


def _is_gone(exc: Exception) -> bool:
    """Whether a write failed because the row is deleted or in Notion's trash."""
    return getattr(exc, "status", None) == 404 or (
        getattr(exc, "status", None) == 400 and "archived" in str(exc).lower())


class NotionPublisher:
    def __init__(self, client, data_source_id: str) -> None:
        self.client = client
        self.data_source_id = data_source_id
        self._title_prop: str | None = None
        self.notebooks_data_source_id: str | None = None
        self._notebooks_title = "Name"
        self.tasks_data_source_id: str | None = None
        self._tasks_title = "Name"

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
        try:
            self._ensure_notebooks(ds, existing)
        except Exception as exc:  # noqa: BLE001 - pages still sync, just without the link
            log.warning("Notebooks database unavailable, pages won't link to it: %s", exc)
            self.notebooks_data_source_id = None
        try:
            self._ensure_tasks(ds, existing)
        except Exception as exc:  # noqa: BLE001 - checkboxes stay as to-dos on the page
            log.warning("Tasks database unavailable, checkboxes stay on the page: %s", exc)
            self.tasks_data_source_id = None
        return sorted(missing)

    def _ensure_notebooks(self, ds: dict, existing: dict) -> None:
        ds_id, title = self._ensure_linked(
            ds, existing, NOTEBOOK_RELATION, NOTEBOOK_PAGES, NOTEBOOKS_TITLE, "📓", NOTEBOOK_SCHEMA
        )
        self.notebooks_data_source_id, self._notebooks_title = ds_id, title

    def _ensure_tasks(self, ds: dict, existing: dict) -> None:
        ds_id, title = self._ensure_linked(
            ds, existing, TASK_RELATION, TASK_SOURCE, TASKS_TITLE, "☑️", TASK_SCHEMA
        )
        self.tasks_data_source_id, self._tasks_title = ds_id, title

    def _ensure_linked(
        self, ds, existing, relation, synced_name, title, emoji, schema
    ) -> tuple[str, str]:
        """Find or create a database that sits next to the pages database and links to it.

        The pages database's relation column says where it is, so nothing extra is configured.
        It is created on the page that holds the pages database the first time.
        Returns (data source ID, name of its title column).
        """
        rel = existing.get(relation)
        if rel and rel.get("type") == "relation":
            ds_id = rel["relation"]["data_source_id"]
            linked = self.client.data_sources.retrieve(data_source_id=ds_id)
            title_prop = next(k for k, v in linked["properties"].items() if v["type"] == "title")
            missing = {k: v for k, v in schema.items() if k not in linked["properties"]}
            if missing:
                self.client.data_sources.update(data_source_id=ds_id, properties=missing)
            return ds_id, title_prop
        parent = ds.get("parent") or {}
        if parent.get("type") == "database_id":
            parent = self.client.databases.retrieve(database_id=parent["database_id"])["parent"]
        if parent.get("type") != "page_id":
            raise RuntimeError("the pages database isn't inside a page")
        db = self.client.databases.create(
            parent={"type": "page_id", "page_id": parent["page_id"]},
            title=[{"type": "text", "text": {"content": title}}],
            icon={"type": "emoji", "emoji": emoji},
            initial_data_source={"properties": {"Name": {"title": {}}, **schema}},
        )
        ds_id = db["data_sources"][0]["id"]
        self.client.data_sources.update(
            data_source_id=self.data_source_id,
            properties={
                relation: {
                    "relation": {
                        "data_source_id": ds_id,
                        "type": "dual_property",
                        "dual_property": {"synced_property_name": synced_name},
                    }
                }
            },
        )
        log.info("created %s database %s", title, db["id"])
        return ds_id, "Name"

    # --- one-time fixes -------------------------------------------------------------
    def reformat_blocks(self, notion_page_id: str) -> bool:
        """Turn literal **bold**, *italic*, ~~strike~~ and <u>underline</u> markers in the page's
        text blocks into Notion formatting. Returns True if anything changed."""
        changed = False
        cursor = None
        while True:
            kwargs = {"block_id": notion_page_id, "page_size": 100}
            if cursor:
                kwargs["start_cursor"] = cursor
            res = self.client.blocks.children.list(**kwargs)
            for b in res["results"]:
                body = b.get(b["type"])
                if not isinstance(body, dict) or "rich_text" not in body:
                    continue
                new = restyle_rich_text(body["rich_text"])
                if new is not None:
                    self.client.blocks.update(block_id=b["id"], **{b["type"]: {"rich_text": new}})
                    changed = True
            if not res.get("has_more"):
                return changed
            cursor = res["next_cursor"]

    def name_untitled(self, notion_page_id: str) -> bool:
        """Name a page still called "<notebook> p<N>" from its first line. True if renamed."""
        props = self.client.pages.retrieve(page_id=notion_page_id)["properties"]
        title = "".join(t.get("plain_text", "") for t in props[self.title_prop]["title"])
        if not _NUMBERED.search(title):
            return False
        res = self.client.blocks.children.list(block_id=notion_page_id, page_size=100)
        name = _body_title(res["results"])
        if not name:
            return False  # blank page
        self.client.pages.update(
            page_id=notion_page_id,
            properties={self.title_prop: {"title": [{"type": "text", "text": {"content": name}}]}},
        )
        return True

    # --- tasks (one row per checkbox) -------------------------------------------------
    def create_task(
        self, task_id: str, text: str, done: bool, source_page: str | None, notebook_name: str
    ) -> str | None:
        """Create the checkbox's row, or find it again by Task ID. None if no Tasks database."""
        if not self.tasks_data_source_id:
            return None
        res = self.client.data_sources.query(
            data_source_id=self.tasks_data_source_id,
            filter={"property": "Task ID", "rich_text": {"equals": task_id}},
            page_size=2,
        )
        hits = [r for r in res["results"] if not r.get("in_trash") and not r.get("archived")]
        if hits:
            self.set_task_done(hits[0]["id"], done)
            return hits[0]["id"]
        created = self.client.pages.create(
            parent={"type": "data_source_id", "data_source_id": self.tasks_data_source_id},
            properties={
                self._tasks_title: {
                    "title": [{"type": "text", "text": {"content": text[:2000] or "(task)"}}]
                },
                "Done": {"checkbox": done},
                "Task ID": _text(task_id),
                "Notebook": {"select": {"name": _option(notebook_name) or "Untitled"}},
                **({TASK_SOURCE: {"relation": [{"id": source_page}]}} if source_page else {}),
            },
        )
        return created["id"]

    def _update_task(self, task_page_id: str, properties: dict) -> None:
        """Change a Tasks row. One the owner deleted stays deleted, and stops nothing else."""
        try:
            self.client.pages.update(page_id=task_page_id, properties=properties)
        except Exception as exc:
            if not _is_gone(exc):
                raise
            log.info("Tasks row %s was deleted in Notion; left alone", task_page_id)

    def set_task_done(self, task_page_id: str, done: bool) -> None:
        self._update_task(task_page_id, {"Done": {"checkbox": done}})

    def set_task_title(self, task_page_id: str, text: str) -> None:
        self._update_task(task_page_id, {self._tasks_title: {"title": [
            {"type": "text", "text": {"content": text[:2000] or "(task)"}}]}})

    def task_state(self, task_page_id: str) -> tuple[str, bool] | None:
        """(words, done) of a Tasks row as it is in Notion, or None when it was deleted."""
        try:
            page = self.client.pages.retrieve(page_id=task_page_id)
        except Exception as exc:
            if _is_gone(exc):
                return None
            raise
        if page.get("in_trash") or page.get("archived"):
            return None
        props = page["properties"]
        return (_plain_runs(props[self._tasks_title]["title"]),
                bool((props.get("Done") or {}).get("checkbox")))

    def reword_task(self, task_page_id: str, task_id: str, text: str | None) -> None:
        """The row's checkbox reads differently now. `text`: its new title, None to keep it."""
        title = {self._tasks_title: {"title": [
            {"type": "text", "text": {"content": text[:2000]}}]}} if text else {}
        self._update_task(task_page_id, {"Task ID": _text(task_id), **title})

    def set_task_link(self, task_page_id: str, url: str) -> None:
        self.client.pages.update(page_id=task_page_id, properties={"Todoist": {"url": url}})

    def list_tasks(self) -> dict[str, dict]:
        """Every live row of the Tasks database: page ID -> {title, done, source, notebook}."""
        if not self.tasks_data_source_id:
            return {}
        out: dict[str, dict] = {}
        cursor = None
        while True:
            kwargs = {"data_source_id": self.tasks_data_source_id, "page_size": 100}
            if cursor:
                kwargs["start_cursor"] = cursor
            res = self.client.data_sources.query(**kwargs)
            for r in res["results"]:
                if r.get("in_trash") or r.get("archived"):
                    continue
                props = r["properties"]
                title = "".join(
                    t.get("plain_text", "") for t in props.get(self._tasks_title, {}).get("title", [])
                )
                source = (props.get(TASK_SOURCE) or {}).get("relation") or []
                notebook = (props.get("Notebook") or {}).get("select") or {}
                out[r["id"]] = {
                    "title": title,
                    "done": bool((props.get("Done") or {}).get("checkbox")),
                    "source": source[0]["id"] if source else None,
                    "notebook": notebook.get("name") or "",
                    "url": r.get("url") or notion_url(r["id"]),
                }
            if not res.get("has_more"):
                return out
            cursor = res["next_cursor"]

    # --- notebooks ----------------------------------------------------------------
    def upsert_notebook(
        self, file_id: str, name: str, folder: str, rel_path: str, known_id: str | None = None
    ) -> str | None:
        """Create or update the notebook's row. Returns its page ID, or None if unavailable."""
        if not self.notebooks_data_source_id:
            return None
        folder = _option(folder)
        props = {
            self._notebooks_title: {
                "title": [{"type": "text", "text": {"content": name[:200] or "Untitled"}}]
            },
            "Folder": {"select": {"name": folder} if folder else None},
            "Notebook ID": _text(file_id),
            "Path": _text(rel_path[:2000]),
        }
        notebook_id = known_id
        if notebook_id:
            page = self.client.pages.retrieve(page_id=notebook_id)
            if page.get("in_trash") or page.get("archived"):
                notebook_id = None
        if not notebook_id:
            res = self.client.data_sources.query(
                data_source_id=self.notebooks_data_source_id,
                filter={"property": "Notebook ID", "rich_text": {"equals": file_id}},
                page_size=2,
            )
            hits = [r for r in res["results"] if not r.get("in_trash") and not r.get("archived")]
            notebook_id = hits[0]["id"] if hits else None
        if notebook_id:
            self.client.pages.update(page_id=notebook_id, properties=props)
            return notebook_id
        created = self.client.pages.create(
            parent={"type": "data_source_id", "data_source_id": self.notebooks_data_source_id},
            properties=props,
            icon={"type": "emoji", "emoji": "📓"},
        )
        self.add_page_views(created["id"])
        return created["id"]

    def add_page_views(self, notebook_page_id: str) -> bool:
        """Put a linked view of the notebook's synced pages in the body of its Notebooks row,
        filtered to that notebook and in page order. Does nothing if the row already has a
        view of the pages database (so a view the owner changed is left alone). Never raises:
        the view is a convenience and must not stop a sync. Returns True if one was added."""
        try:
            if self._has_page_view(notebook_page_id):
                return False
            match = {
                "filter": {"property": NOTEBOOK_RELATION, "relation": {"contains": notebook_page_id}},
                "sorts": [{"property": "Page", "direction": "ascending"}],
            }
            linked_db = None
            for name, kind, cover in PAGE_VIEWS:
                where = (
                    {"database_id": linked_db}
                    if linked_db
                    else {"create_database": {"parent": {"type": "page_id", "page_id": notebook_page_id}}}
                )
                config = {"type": kind, **({"cover": cover} if cover else {})}
                view = self.client.views.create(
                    data_source_id=self.data_source_id,
                    name=name,
                    type=kind,
                    configuration=config,
                    **where,
                    **match,
                )
                linked_db = linked_db or view["parent"]["database_id"]
            return True
        except Exception as exc:  # noqa: BLE001 - the page list is optional
            log.warning("couldn't add the page list to notebook %s: %s", notebook_page_id, exc)
            return False

    def _has_page_view(self, notebook_page_id: str) -> bool:
        cursor = None
        while True:
            kwargs = {"block_id": notebook_page_id, "page_size": 100}
            if cursor:
                kwargs["start_cursor"] = cursor
            res = self.client.blocks.children.list(**kwargs)
            for b in res["results"]:
                if b.get("type") != "child_database" or b.get("in_trash"):
                    continue
                views = self.client.views.list(database_id=b["id"])
                for v in views.get("results", []):
                    full = v if "data_source_id" in v else self.client.views.retrieve(v["id"])
                    if full.get("data_source_id") == self.data_source_id:
                        return True
            if not res.get("has_more"):
                return False
            cursor = res["next_cursor"]

    def add_all_page_views(self) -> int:
        """Add the page list to every notebook row that lacks one. Returns how many were added."""
        if not self.notebooks_data_source_id:
            return 0
        added, cursor = 0, None
        while True:
            kwargs = {"start_cursor": cursor} if cursor else {}
            res = self.client.data_sources.query(
                data_source_id=self.notebooks_data_source_id, page_size=100, **kwargs
            )
            for r in res["results"]:
                if not (r.get("in_trash") or r.get("archived")):
                    added += self.add_page_views(r["id"])
            if not res.get("has_more"):
                return added
            cursor = res["next_cursor"]

    def split_notebooks(self) -> set[str] | None:
        """Notebook IDs whose "Split by heading" box is ticked."""
        return self._ticked_notebooks(SPLIT_COLUMN)

    def notes_notebooks(self) -> set[str] | None:
        """Notebook IDs whose "Claude's notes" box is ticked."""
        return self._ticked_notebooks(NOTES_COLUMN)

    def _ticked_notebooks(self, column: str) -> set[str] | None:
        """Notebook IDs (the tablet's FILE_ID) whose box is ticked in this column. None when
        there is no Notebooks database."""
        if not self.notebooks_data_source_id:
            return None
        ids: set[str] = set()
        cursor = None
        while True:
            kwargs = {"start_cursor": cursor} if cursor else {}
            res = self.client.data_sources.query(
                data_source_id=self.notebooks_data_source_id,
                filter={"property": column, "checkbox": {"equals": True}},
                page_size=100,
                **kwargs,
            )
            for r in res["results"]:
                if r.get("in_trash") or r.get("archived"):
                    continue
                runs = r["properties"].get("Notebook ID", {}).get("rich_text", [])
                file_id = "".join(x.get("plain_text") or x["text"]["content"] for x in runs)
                if file_id:
                    ids.add(file_id)
            if not res.get("has_more"):
                return ids
            cursor = res["next_cursor"]

    def tick_split(self, notebook_page_id: str) -> None:
        """Tick the notebook row's "Split by heading" box."""
        self.client.pages.update(
            page_id=notebook_page_id, properties={SPLIT_COLUMN: {"checkbox": True}}
        )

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

    def trash(self, notion_page_id: str) -> None:
        self.client.pages.update(page_id=notion_page_id, in_trash=True)

    def last_edited(self, notion_page_id: str) -> str:
        return self.client.pages.retrieve(page_id=notion_page_id)["last_edited_time"]

    def unedited(self, notion_page_id: str, page: PageRecord, markdown: str,
                 closed: set[str] = frozenset()) -> bool:
        """Whether a record still reads as InkBridge wrote it from `markdown`, though Notion says
        it was edited: ticking a box counts as an edit there. `page`: the page as it is now.
        `closed`: lines closed on a weekly review page, whose "✓ " InkBridge put there."""
        from inkbridge.adapters.notion.notes import is_notes
        from inkbridge.adapters.notion.weekly import CLOSED
        from inkbridge.sync.weekly import same

        def column(name: str) -> str:
            lines = _plain_runs((props.get(name) or {}).get("rich_text")).split("\n")
            return "\n".join(x.removeprefix(CLOSED) if same(x) in closed else x for x in lines)

        transcript = Transcript(markdown, "")
        props = self.client.pages.retrieve(page_id=notion_page_id)["properties"]
        title = _plain_runs(props[self.title_prop]["title"])
        named = transcript.title or first_line_title(markdown.splitlines())
        if title != named[:200] if named else not _NUMBERED.search(title):
            return False
        margin = transcript.margin_items
        columns = {col: "\n".join(margin[kind]) for kind, col in MARGIN_COLUMNS.items()}
        columns["Highlights"] = "\n".join(transcript.highlights)
        if any(column(c) != v[:2000] for c, v in columns.items()):
            return False
        # A tag the tablet doesn't have was added in Notion: writing the page would drop it.
        tags = {o["name"] for o in (props.get("Keywords") or {}).get("multi_select") or []}
        if not tags <= set(map(_option, page.keywords)):
            return False
        if (props.get("Starred") or {}).get("checkbox") and not page.starred:
            return False
        blocks: list[dict] = []
        cursor = None
        while True:
            more = {"start_cursor": cursor} if cursor else {}
            res = self.client.blocks.children.list(block_id=notion_page_id, page_size=100, **more)
            blocks += [b for b in res["results"] if not is_notes(b)]
            if not res.get("has_more"):
                break
            cursor = res["next_cursor"]
        wrote = [_shown(b) for b in self._children(page, transcript, "scan")]
        return [_shown(b) for b in blocks] == wrote

    # --- clean-up (ADR 0013) ------------------------------------------------------
    def clean_requests(self) -> list[str]:
        """Records whose "Clean up" box is ticked."""
        return self._ticked(CLEAN_COLUMN)

    def restructure_requests(self) -> list[str]:
        """Records whose "Restructure" box is ticked."""
        return self._ticked(RESTRUCTURE_COLUMN)

    def undo_requests(self) -> list[str]:
        """Records whose "Undo clean-up" box is ticked."""
        return self._ticked(UNDO_COLUMN)

    def untick_undo(self, notion_page_id: str) -> str:
        self.client.pages.update(
            page_id=notion_page_id, properties={UNDO_COLUMN: {"checkbox": False}}
        )
        return self.last_edited(notion_page_id)

    def original_file(self, notion_page_id: str, name: str) -> bytes | None:
        """A file kept in the record's "Original" column, by name (None if it isn't there)."""
        import httpx

        page = self.client.pages.retrieve(page_id=notion_page_id)
        for f in (page["properties"].get(ORIGINAL_COLUMN) or {}).get("files") or []:
            kind = f.get("type")
            if f.get("name") == name and kind in ("file", "external"):
                r = httpx.get(f[kind]["url"], timeout=120, follow_redirects=True)
                r.raise_for_status()
                return r.content
        return None

    def _ticked(self, column: str) -> list[str]:
        ids: list[str] = []
        cursor = None
        while True:
            kwargs = {"start_cursor": cursor} if cursor else {}
            res = self.client.data_sources.query(
                data_source_id=self.data_source_id,
                filter={"property": column, "checkbox": {"equals": True}},
                page_size=100,
                **kwargs,
            )
            ids += [r["id"] for r in res["results"] if not r.get("in_trash")]
            if not res.get("has_more"):
                return ids
            cursor = res["next_cursor"]

    def archive_original(
        self, notion_page_id: str, filename: str, archive: bytes, png: bytes | None,
        untick: str | None = None,
    ) -> str:
        """Add the notebook as it was (a .zip holding the .note) and the page scan to the
        record's "Original" column, keeping earlier ones, and untick "Clean up". Returns the
        record's new last-edited time."""
        if len(archive) > MAX_UPLOAD:
            raise ValueError(f"notebook too large to keep in Notion ({len(archive) >> 20} MB)")
        page = self.client.pages.retrieve(page_id=notion_page_id)
        files = list((page["properties"].get(ORIGINAL_COLUMN) or {}).get("files") or [])
        kept = []
        for f in files:  # a files write replaces the list, so send the earlier ones back
            kind = f.get("type")
            if kind in ("file", "external"):
                kept.append({"name": f["name"], "type": kind, kind: {"url": f[kind]["url"]}})
        new = [{"name": filename, "type": "file_upload",
                "file_upload": {"id": self._upload(archive, filename, "application/zip")}}]
        if png:
            scan = filename.rsplit(".", 1)[0] + ".png"
            new.append({"name": scan, "type": "file_upload",
                        "file_upload": {"id": self._upload(png, scan, "image/png")}})
        self.client.pages.update(
            page_id=notion_page_id,
            properties={
                ORIGINAL_COLUMN: {"files": kept + new},
                **({untick: {"checkbox": False}} if untick else {
                    CLEAN_COLUMN: {"checkbox": False}, RESTRUCTURE_COLUMN: {"checkbox": False}}),
            },
        )
        return self.last_edited(notion_page_id)

    def set_check_words(self, notion_page_id: str, markdown: str) -> str:
        """Fill "Check words" from a new reading of the page; returns the new last-edited time."""
        self.client.pages.update(
            page_id=notion_page_id,
            properties={"Check words": _text(", ".join(unsure_words(markdown)))},
        )
        return self.last_edited(notion_page_id)

    def untick_clean(self, notion_page_id: str) -> str:
        self.client.pages.update(
            page_id=notion_page_id,
            properties={CLEAN_COLUMN: {"checkbox": False}, RESTRUCTURE_COLUMN: {"checkbox": False}},
        )
        return self.last_edited(notion_page_id)

    # --- writes -----------------------------------------------------------------
    def _upload(self, data: bytes, filename: str, content_type: str) -> str:
        up = self.client.file_uploads.create(
            mode="single_part", filename=filename, content_type=content_type
        )
        self.client.file_uploads.send(
            file_upload_id=up["id"], file=(filename, data, content_type)
        )
        return up["id"]

    def _upload_png(self, png: bytes, filename: str) -> str:
        up = self.client.file_uploads.create(
            mode="single_part", filename=filename, content_type="image/png"
        )
        self.client.file_uploads.send(file_upload_id=up["id"], file=(filename, png, "image/png"))
        return up["id"]

    def _tag_properties(self, page: PageRecord, notebook: str | None = None) -> dict:
        """Columns that come from tablet metadata, not from the ink. Safe to rewrite alone."""
        keywords = list(dict.fromkeys(o for o in map(_option, page.keywords) if o))
        folder = _option(page.folder)
        props = {
            "Notebook": {"select": {"name": _option(page.notebook_name) or "Untitled"}},
            "Keywords": {"multi_select": [{"name": k} for k in keywords]},
            "Folder": {"select": {"name": folder} if folder else None},
            "Starred": {"checkbox": page.starred},
            # A page moved to another notebook or place keeps its record: key and number follow.
            "Sync key": _text(page.sync_key),
            "Page": {"number": page.page_index + 1},
        }
        if self.notebooks_data_source_id:
            props[NOTEBOOK_RELATION] = {"relation": [{"id": notebook}] if notebook else []}
        return props

    def _properties(self, page: PageRecord, transcript: Transcript, notebook=None) -> dict:
        margin = transcript.margin_items
        return {
            self.title_prop: {
                "title": [{"type": "text", "text": {"content": _title(page, transcript)}}]
            },
            **self._tag_properties(page, notebook),
            "Content hash": _text(page.content_hash),
            "Highlights": {"rich_text": _rich_runs("\n".join(transcript.highlights))},
            "Check words": _text(", ".join(unsure_words(transcript.markdown))),
            **{
                col: {"rich_text": _rich_runs("\n".join(margin[kind]))}
                for kind, col in MARGIN_COLUMNS.items()
            },
            "Transcription": {"select": {"name": transcript.source}},
            "Synced at": {"date": {"start": datetime.now(UTC).isoformat()}},
        }

    def _uploads(self, page: PageRecord, png) -> list[str]:
        """Upload the page image, or every page image of a heading section (png is a list)."""
        pngs = png if isinstance(png, list) else [png]
        name = page.page_id.replace("#", "-")
        return [
            self._upload_png(p, f"{name}-{i + 1}.png" if len(pngs) > 1 else f"{name}.png")
            for i, p in enumerate(pngs)
        ]

    def _children(self, page: PageRecord, transcript: Transcript, upload_ids) -> list[dict]:
        blocks: list[dict] = []
        if transcript.markdown:
            blocks += summary_blocks(transcript)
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
        for upload_id in [upload_ids] if isinstance(upload_ids, str) else upload_ids:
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

    def create(
        self, page: PageRecord, transcript: Transcript, png: bytes, notebook: str | None = None
    ) -> tuple[str, str]:
        children = self._children(page, transcript, self._uploads(page, png))
        created = self.client.pages.create(
            parent={"type": "data_source_id", "data_source_id": self.data_source_id},
            properties=self._properties(page, transcript, notebook),
            children=children[:100],
        )
        if len(children) > 100:
            self._append(created["id"], children[100:])
        return created["id"], self.last_edited(created["id"])

    def update_tags(
        self, notion_page_id: str, page: PageRecord, notebook: str | None = None
    ) -> str:
        """Rewrite only the tag columns; title, body and transcript stay as they are."""
        self.client.pages.update(
            page_id=notion_page_id, properties=self._tag_properties(page, notebook)
        )
        return self.last_edited(notion_page_id)

    def update(
        self,
        notion_page_id: str,
        page: PageRecord,
        transcript: Transcript,
        png: bytes,
        notebook: str | None = None,
    ) -> str:
        upload_ids = self._uploads(page, png)
        self.client.pages.update(
            page_id=notion_page_id, properties=self._properties(page, transcript, notebook)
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
        self._append(notion_page_id, self._children(page, transcript, upload_ids))
        return self.last_edited(notion_page_id)
