"""Read Notion pages chosen for the tablet (Phase 3, Notion → Supernote).

Two ways to choose a page, both optional:

- Tick the "Send to Supernote" checkbox on a row of a database listed in
  INKBRIDGE_SEND_DATA_SOURCES. InkBridge adds the checkbox (and a "Sent to Supernote" date)
  to those databases the first time.
- Link the page from the "send inbox" page (INKBRIDGE_SEND_INBOX_PAGE): a sub-page, a
  "link to page" block, or an @-mention all count. This works for any page, in a database
  or not.

The integration must be connected to the chosen pages (Notion: ••• → Connections), or
Notion answers 404 and the status page says which page it can't open.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from inkbridge.adapters.notion.notes import is_notes

log = logging.getLogger(__name__)

SEND_PROP = "Send to Supernote"
SENT_PROP = "Sent to Supernote"
SEND_SCHEMA = {SEND_PROP: {"checkbox": {}}, SENT_PROP: {"date": {}}}
# With send_to_notebooks on (ADR 0014): which notebook a page goes into. Options are the
# notebooks InkBridge knows, plus "Keep as PDF"; empty lets Claude pick.
NOTEBOOK_PROP = "Supernote notebook"
KEEP_PDF = "Keep as PDF"
# Bookkeeping columns not worth paper: these, and InkBridge's own sync columns.
HIDDEN_PROPS = {*SEND_SCHEMA, NOTEBOOK_PROP, "Sync key", "Content hash", "Transcription", "Synced at", "Page"}

# Stop runaway pages (huge synced tables, endless nesting) from stalling a poll.
MAX_BLOCKS = 3000
MAX_DEPTH = 8

_ID = re.compile(r"([0-9a-f]{8})-?([0-9a-f]{4})-?([0-9a-f]{4})-?([0-9a-f]{4})-?([0-9a-f]{12})")


def notion_id(value: str) -> str:
    """Page/database/data source ID from a raw ID or any Notion URL (last ID in it wins)."""
    found = _ID.findall(value.lower().split("?")[0]) or _ID.findall(value.lower())
    if not found:
        raise ValueError(f"no Notion ID in {value!r}")
    return "-".join(found[-1])


@dataclass(frozen=True)
class Candidate:
    """A page someone chose for the tablet."""

    page_id: str
    title: str
    last_edited: str
    via: str  # "checkbox" or "inbox"
    has_sent_prop: bool = False
    notebook: str | None = None  # the "Supernote notebook" choice, if any


@dataclass
class PageDoc:
    """A Notion page, read for rendering. `blocks` are API block dicts with `children` filled."""

    page_id: str
    title: str
    url: str
    last_edited: str
    properties: list[tuple[str, str]] = field(default_factory=list)
    blocks: list[dict] = field(default_factory=list)
    truncated: bool = False


def _unreadable(page_id: str, exc: Exception) -> str:
    if getattr(exc, "code", None) == "object_not_found" or "Could not find page" in str(exc):
        return (
            f"Linked page {page_id} isn't shared with the Notion integration. Open the page, "
            "then ••• → Connections, and add the integration (or add it to a parent page)."
        )
    return f"Linked page {page_id}: {exc}"


def plain(rich: list[dict] | None) -> str:
    return "".join(r.get("plain_text", "") for r in rich or [])


def page_title(page: dict) -> str:
    for prop in page.get("properties", {}).values():
        if prop.get("type") == "title":
            return plain(prop["title"]).strip() or "Untitled"
    return "Untitled"


def notebook_choice(page: dict) -> str | None:
    prop = page.get("properties", {}).get(NOTEBOOK_PROP) or {}
    value = prop.get(prop.get("type")) if prop else None
    if prop.get("type") == "select" and value:
        return value.get("name") or None
    if prop.get("type") == "rich_text":
        return plain(value).strip() or None
    return None


def _prop_text(prop: dict) -> str:
    """One property as short text, or "" when empty or not worth printing."""
    t = prop.get("type")
    v = prop.get(t)
    if v in (None, [], ""):
        return ""
    if t in ("rich_text",):
        return plain(v)
    if t in ("select", "status"):
        return v.get("name", "")
    if t == "multi_select":
        return ", ".join(o["name"] for o in v)
    if t == "date":
        return v["start"] + (f" → {v['end']}" if v.get("end") else "")
    if t == "number":
        return str(v)
    if t == "checkbox":
        return "Yes" if v else ""
    if t in ("url", "email", "phone_number"):
        return v
    if t == "people":
        return ", ".join(p.get("name", "") for p in v if p.get("name"))
    if t == "formula":
        inner = v.get(v.get("type"))
        return "" if inner in (None, "") else str(inner)
    return ""  # relation, rollup, files, created_by, ...: noise on paper


def page_properties(page: dict) -> list[tuple[str, str]]:
    out = []
    for name, prop in page.get("properties", {}).items():
        if prop.get("type") == "title" or name in HIDDEN_PROPS:
            continue
        if text := _prop_text(prop).strip():
            out.append((name, text))
    return out


class NotionReader:
    def __init__(self, client) -> None:
        self.client = client
        self._resolved: dict[str, str] = {}
        # From the last inbox read: page ID -> inbox blocks that only link to it.
        self._links: dict[str, list[str]] = {}

    @classmethod
    def from_token(cls, token: str) -> NotionReader:
        from notion_client import Client

        return cls(Client(auth=token))

    # --- choosing pages -------------------------------------------------------------
    def data_source_id(self, ref: str) -> str:
        """Accept a data source ID, a database ID, or a database URL."""
        rid = notion_id(ref)
        if rid in self._resolved:
            return self._resolved[rid]
        try:
            self.client.data_sources.retrieve(data_source_id=rid)
            ds = rid
        except Exception:  # noqa: BLE001 - not a data source; try it as a database
            db = self.client.databases.retrieve(database_id=rid)
            sources = db.get("data_sources") or []
            if not sources:
                raise ValueError(f"database {rid} has no data source") from None
            ds = sources[0]["id"]
        self._resolved[rid] = ds
        return ds

    def ensure_send_schema(self, ref: str, notebooks: list[str] | None = None) -> list[str]:
        """Add the checkbox and date columns if missing, and with `notebooks` the "Supernote
        notebook" choice with an option per notebook (options are only ever added). Never
        touches other columns."""
        ds = self.data_source_id(ref)
        existing = self.client.data_sources.retrieve(data_source_id=ds)["properties"]
        missing = {k: v for k, v in SEND_SCHEMA.items() if k not in existing}
        changes = dict(missing)
        if notebooks is not None:
            prop = existing.get(NOTEBOOK_PROP)
            if prop is None or prop.get("type") == "select":
                have = [o for o in ((prop or {}).get("select") or {}).get("options", [])]
                known = {o["name"].lower() for o in have}
                new = [n[:100] for n in [KEEP_PDF, *notebooks]
                       if n[:100].lower() not in known and "," not in n]
                if new:
                    options = [{"name": o["name"]} for o in have] + [{"name": n} for n in new]
                    changes[NOTEBOOK_PROP] = {"select": {"options": options}}
                    if prop is None:
                        missing[NOTEBOOK_PROP] = changes[NOTEBOOK_PROP]
        if changes:
            self.client.data_sources.update(data_source_id=ds, properties=changes)
        return sorted(missing)

    def ticked(self, ref: str) -> list[Candidate]:
        ds = self.data_source_id(ref)
        out, cursor = [], None
        while True:
            kwargs = {
                "data_source_id": ds,
                "filter": {"property": SEND_PROP, "checkbox": {"equals": True}},
                "page_size": 100,
            }
            if cursor:
                kwargs["start_cursor"] = cursor
            res = self.client.data_sources.query(**kwargs)
            for page in res["results"]:
                if page.get("object") != "page" or page.get("in_trash") or page.get("archived"):
                    continue
                out.append(
                    Candidate(
                        page["id"], page_title(page), page["last_edited_time"], "checkbox",
                        SENT_PROP in page.get("properties", {}), notebook_choice(page),
                    )
                )
            if not res.get("has_more"):
                return out
            cursor = res["next_cursor"]

    def _children(self, block_id: str) -> list[dict]:
        out, cursor = [], None
        while True:
            kwargs = {"block_id": block_id, "page_size": 100}
            if cursor:
                kwargs["start_cursor"] = cursor
            res = self.client.blocks.children.list(**kwargs)
            out.extend(res["results"])
            if not res.get("has_more"):
                return out
            cursor = res["next_cursor"]

    def inbox(self, ref: str, errors: list[str] | None = None) -> list[Candidate]:
        """Pages linked from the inbox page, in order, without duplicates.

        A linked page InkBridge can't read (not shared with the integration) is skipped and
        reported in ``errors`` instead of stopping the whole inbox. Without ``errors`` it raises.
        """
        ids: list[str] = []
        self._links = {}
        for b in self._children(notion_id(ref)):
            t = b["type"]
            if t == "child_page":
                ids.append(b["id"])  # a page inside the inbox: never removed
            elif t == "link_to_page" and b[t].get("type") == "page_id":
                ids.append(b[t]["page_id"])
                self._links.setdefault(b[t]["page_id"], []).append(b["id"])
            else:
                data = b.get(t)
                rich = data.get("rich_text", []) if isinstance(data, dict) else []
                found = []
                for r in rich:
                    m = r.get("mention") or {}
                    if r.get("type") == "mention" and m.get("type") == "page":
                        found.append(m["page"]["id"])
                ids.extend(found)
                # A line holding one page mention and nothing else is that page's link.
                rest = "".join(r.get("plain_text", "") for r in rich
                               if r.get("type") != "mention").strip()
                if len(found) == 1 and not rest and not b.get("has_children"):
                    self._links.setdefault(found[0], []).append(b["id"])
        out, seen = [], set()
        for pid in ids:
            if pid in seen:
                continue
            seen.add(pid)
            try:
                page = self.client.pages.retrieve(page_id=pid)
            except Exception as exc:  # one bad link must not block the rest
                if errors is None:
                    raise
                errors.append(_unreadable(pid, exc))
                continue
            if page.get("in_trash") or page.get("archived"):
                continue
            out.append(
                Candidate(
                    page["id"], page_title(page), page["last_edited_time"], "inbox",
                    SENT_PROP in page.get("properties", {}), notebook_choice(page),
                )
            )
        return out

    def unlink(self, page_id: str) -> int:
        """Delete the inbox lines that only link to this page (as read by the last `inbox`
        call); the page itself is untouched. A sub-page of the inbox, or a mention inside
        other text, stays. Returns how many lines went."""
        gone = 0
        for block_id in self._links.pop(page_id, []):
            self.client.blocks.delete(block_id=block_id)
            gone += 1
        return gone

    # --- reading a page ---------------------------------------------------------------
    def fetch(self, page_id: str) -> PageDoc:
        page = self.client.pages.retrieve(page_id=page_id)
        doc = PageDoc(
            page_id=page["id"],
            title=page_title(page),
            url=page.get("url", ""),
            last_edited=page["last_edited_time"],
            properties=page_properties(page),
        )
        budget = [MAX_BLOCKS]
        doc.blocks = self._tree(page["id"], 0, budget)
        doc.truncated = budget[0] <= 0
        return doc

    def _tree(self, block_id: str, depth: int, budget: list[int]) -> list[dict]:
        if budget[0] <= 0:
            return []
        # Claude's notes stay in Notion: on paper they would read, and come back, as the owner's.
        blocks = [b for b in self._children(block_id) if not is_notes(b)]
        budget[0] -= len(blocks)
        for b in blocks:
            # Sub-pages and databases are printed as a title only, not expanded.
            expand = b["type"] not in ("child_page", "child_database")
            if b.get("has_children") and expand and depth < MAX_DEPTH:
                target = b["id"]
                if b["type"] == "synced_block":
                    src = (b["synced_block"] or {}).get("synced_from") or {}
                    target = src.get("block_id") or b["id"]
                b["children"] = self._tree(target, depth + 1, budget)
        return blocks

    def mark_sent(self, page_id: str, when_iso: str) -> str:
        """Set the "Sent to Supernote" date. Returns the page's new last_edited_time."""
        res = self.client.pages.update(
            page_id=page_id, properties={SENT_PROP: {"date": {"start": when_iso}}}
        )
        return res["last_edited_time"]
