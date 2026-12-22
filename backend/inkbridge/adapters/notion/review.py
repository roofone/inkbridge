"""Proposed edits from the tablet: applying them, and undoing them (Phase 4, ADR 0012).

Each annotation becomes a row in a "Proposed edits" database next to the synced-pages
database (the row shows the printed text, the proposed text, and a crop of the handwriting).
An edit Claude is sure enough of (the `auto_apply` option) is applied at once and logged as
Auto-applied; the rest wait for the user to set Status to Apply or Dismiss. Either way a
change is made only if the block still reads exactly as it did when it was printed;
otherwise the row becomes Conflict and the page is left alone.

Every change saves how to put the block back. Status Undo reverts it, and Apply on an
applied row with corrected Proposed text swaps in the correction; both only if the block
still reads as InkBridge left it.
"""

from __future__ import annotations

import logging

from inkbridge.adapters.notion.reader import plain

log = logging.getLogger(__name__)

TITLE = "Proposed edits"
NEW, APPLY, DISMISS, APPLIED, CONFLICT, FAILED = (
    "New", "Apply", "Dismiss", "Applied", "Conflict", "Failed"
)
AUTO_APPLIED, UNDO, UNDONE = "Auto-applied", "Undo", "Undone"
DONE_STATES = (APPLIED, AUTO_APPLIED)  # the page carries the change
OPEN_STATES = (NEW, CONFLICT, FAILED)  # what the "To review" tab shows
# Tabs InkBridge adds to the database: name -> filter and sort.
REVIEW_VIEWS = {
    "To review": {
        "filter": {"or": [{"property": "Status", "select": {"equals": s}} for s in OPEN_STATES]},
        "sorts": [{"property": "Created", "direction": "ascending"}],
    },
    "Done": {
        "filter": {"and": [
            {"property": "Status", "select": {"does_not_equal": s}} for s in OPEN_STATES
        ]},
        "sorts": [{"property": "Created", "direction": "descending"}],
    },
}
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


STATUS_OPTIONS = {
    NEW: "blue", APPLY: "green", DISMISS: "gray", APPLIED: "default", CONFLICT: "red",
    FAILED: "orange", AUTO_APPLIED: "brown", UNDO: "purple", UNDONE: "pink",
}
SCHEMA = {
    "Status": _opts(list(STATUS_OPTIONS), list(STATUS_OPTIONS.values())),
    "Change": _opts(list(LABELS.values()), ["purple", "red", "green", "yellow", "blue", "gray"]),
    "Page": {"rich_text": {}},
    "Block": {"url": {}},
    "Printed": {"rich_text": {}},
    "Proposed": {"rich_text": {}},
    "Handwriting": {"files": {}},
    "Confidence": _opts(["high", "medium", "low"], ["green", "yellow", "red"]),
    "Source": {"rich_text": {}},
    "Result": {"rich_text": {}},
    # The tabs sort by it (the views API ignores a created_time timestamp sort).
    "Created": {"created_time": {}},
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
    """Apply, Dismiss or Undo from the Status column, or from the word typed alone into
    Result (an easy slip: Result is a text column next to Status): Apply/Dismiss on a New
    row, Undo on an applied one."""
    if status in (APPLY, DISMISS, UNDO):
        return status
    word = result.strip().strip(".!").lower()
    if status == NEW and word in ("apply", "dismiss"):
        return APPLY if word == "apply" else DISMISS
    if status in DONE_STATES and word == "undo":
        return UNDO
    return None


FLAG = " [?]"  # after words InkBridge put on a page without being sure (ADR 0015)
TABLET_LINE = "✍️ From the tablet: "


def auto_ok(action: str, confidence: str, text: str, threshold: str) -> bool:
    """Whether a fresh proposal goes on the page without review.

    `all` (review by exception, ADR 0015): everything but a low-confidence margin note (a
    bare underline or circle); unsure edits go on flagged, see flagged(). `high` / `medium`
    (ADR 0012): only edits at that confidence or above, never margin notes or anything
    Claude couldn't fully read."""
    if threshold == "all":
        return not (action == "note" and confidence == "low")
    levels = {"high": ("high",), "medium": ("high", "medium")}.get(threshold, ())
    return action != "note" and confidence in levels and "[illegible]" not in (text or "")


def flagged(confidence: str, text: str, threshold: str) -> bool:
    """Whether an auto-applied edit carries a " [?]" on the page for the owner to check."""
    return threshold == "all" and (confidence != "high" or "[illegible]" in (text or ""))


def mark_change(old: str, new: str) -> str:
    """`new` with " [?]" right after the words that differ from `old`."""
    p = 0
    while p < min(len(old), len(new)) and old[p] == new[p]:
        p += 1
    s = 0
    while s < min(len(old), len(new)) - p and old[len(old) - 1 - s] == new[len(new) - 1 - s]:
        s += 1
    end = len(new) - s
    # Finish the word the change ends in, so the mark doesn't split it.
    while end < len(new) and not new[end].isspace() and new[end] not in ",.;:!?)":
        end += 1
    return new[:end] + FLAG + new[end:]


def _reads(current: str, now: str) -> bool:
    """The block still reads as InkBridge left it (the owner may have cleared a [?])."""
    return current in (now, now.replace(FLAG, ""))


def tablet_line(action: str, printed: str, text: str) -> str:
    """What the pen asked for, as a line to put under a block the owner changed since."""
    what = {
        "check": f"tick “{printed}”",
        "uncheck": f"untick “{printed}”",
        "delete_block": f"delete “{printed}”",
    }.get(action, text)
    return f"{TABLET_LINE}{what}{FLAG}"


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
                    status = _missing_status_options(ds["properties"].get("Status"))
                    if status:
                        missing["Status"] = status
                    if missing:
                        self.client.data_sources.update(data_source_id=known_id, properties=missing)
                    self.title_prop = next(
                        k for k, v in ds["properties"].items() if v["type"] == "title"
                    )
                    self.data_source_id = known_id
                    self.ensure_views((ds.get("parent") or {}).get("database_id"))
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
        self.ensure_views(db["id"])
        return self.data_source_id

    def ensure_views(self, database_id: str | None) -> list[str]:
        """Add the "To review" and "Done" tabs where no tab has that name (a deleted one comes
        back on the next start; rename it to opt out). Never raises: tabs are a convenience.
        Returns the names added."""
        if not database_id:
            return []
        added = []
        try:
            have = set()
            for v in self.client.views.list(database_id=database_id).get("results", []):
                # The list returns bare ids; the name needs a retrieve.
                have.add(v["name"] if "name" in v else self.client.views.retrieve(v["id"]).get("name"))
            for name, spec in REVIEW_VIEWS.items():
                if name in have:
                    continue
                self.client.views.create(
                    database_id=database_id, data_source_id=self.data_source_id, name=name,
                    type="table", configuration={"type": "table"}, **spec,
                )
                added.append(name)
        except Exception as exc:  # noqa: BLE001
            log.warning("couldn't add the review tabs to Proposed edits: %s", exc)
        return added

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
        status: str = NEW, result: str | None = None,
    ) -> str:
        props = {
            self.title_prop: {"title": _rt(summary or LABELS[action])},
            "Status": {"select": {"name": status}},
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
        if result:
            props["Result"] = {"rich_text": _rt(result)}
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
                    {"property": "Status", "select": {"equals": UNDO}},
                    # People also type the word into Result; decision() checks the rest.
                    {"property": "Result", "rich_text": {"contains": "apply"}},
                    {"property": "Result", "rich_text": {"contains": "dismiss"}},
                    {"property": "Result", "rich_text": {"contains": "undo"}},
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
    def apply(self, action: str, page_id: str, block_id: str | None, printed: str,
              text: str, flag: bool = False) -> tuple[str, dict]:
        """Make one change. Returns a message for the row and how to undo it. Raises
        ConflictError if the block moved on since it was printed. With `flag`, the change
        is marked " [?]" on the page, and an unsure delete strikes the text through instead."""
        if action in ("add_text", "note"):
            return self._add(page_id, block_id, text + FLAG if flag and text.strip() else text)
        block = self._current(block_id)
        t = block["type"]
        data = block.get(t) or {}
        rich = data.get("rich_text") if isinstance(data, dict) else None
        if rich is not None and plain(rich) != printed:
            raise ConflictError("the block was edited in Notion after it was printed")
        original = [x for x in (_clean(r) for r in rich or []) if x is not None]
        if action == "delete_block":
            if flag and rich is not None:
                struck = [dict(r, annotations={**(r.get("annotations") or {}), "strikethrough": True})
                          for r in original]
                self.client.blocks.update(block_id=block_id, **{t: {"rich_text": struck + _rt(FLAG)}})
                return ("Struck through, marked [?] (not deleted: unsure).",
                        {"kind": "text", "block_id": block_id, "type": t, "rich": original,
                         "now": printed + FLAG})
            self.client.blocks.delete(block_id=block_id)
            return "Block deleted.", {"kind": "deleted", "block_id": block_id}
        if action in ("check", "uncheck"):
            if t != "to_do":
                raise ConflictError(f"the block is a {t}, not a to-do")
            want = action == "check"
            undo = {"kind": "checked", "block_id": block_id, "was": bool(data.get("checked")),
                    "now": want}
            update = {"checked": want}
            if flag:
                update["rich_text"] = original + _rt(FLAG)
                undo.update(rich=original, text=printed + FLAG)
            self.client.blocks.update(block_id=block_id, to_do=update)
            msg = "Ticked." if want else "Unticked."
            return (msg[:-1] + ", marked [?]." if flag else msg), undo
        if action == "replace_text":
            if t not in TEXT_BLOCKS or rich is None:
                raise ConflictError(f"InkBridge can't edit the text of a {t} block")
            if not text.strip():
                raise ConflictError("the proposed text is empty; use Delete block instead")
            new = mark_change(printed, text) if flag else text
            self.client.blocks.update(block_id=block_id, **{t: {"rich_text": splice(rich, printed, new)}})
            undo = {"kind": "text", "block_id": block_id, "type": t, "rich": original, "now": new}
            return ("Text replaced, marked [?]." if flag else "Text replaced."), undo
        raise ValueError(f"unknown change {action}")

    def add_tablet_line(self, page_id: str, block_id: str | None, line: str) -> str:
        """Put the pen's version under a block the owner changed since it was printed (or at
        the end of the page if the block is gone), leaving the owner's text as it is."""
        try:
            block = self._current(block_id) if block_id else None
        except ConflictError:
            block = None
        para = [{"type": "paragraph", "paragraph": {"rich_text": _rt(line)}}]
        if block:
            parent = block.get("parent") or {}
            parent_id = parent.get("page_id") or parent.get("block_id") or page_id
            self.client.blocks.children.append(block_id=parent_id, children=para, after=block_id)
            return "Your Notion text kept; the tablet's version is below it, marked [?]."
        self.client.blocks.children.append(block_id=page_id, children=para)
        return "The block is gone; the tablet's version is at the end of the page, marked [?]."

    def undo(self, record: dict) -> str:
        """Put a block back as it was before apply(). Raises ConflictError if it was edited
        in Notion since InkBridge changed it (clearing a [?] doesn't count)."""
        kind, block_id = record["kind"], record["block_id"]
        if kind == "deleted":
            try:
                block = self.client.blocks.retrieve(block_id=block_id)
            except Exception as exc:
                raise ConflictError(f"the deleted block can't be found: {exc}") from exc
            if block.get("in_trash") or block.get("archived"):
                self.client.blocks.update(block_id=block_id, in_trash=False)
            return "Block restored."
        if kind == "added":
            try:
                block = self._current(block_id)
            except ConflictError:
                return "The added text was already removed."
            t = block["type"]
            if not _reads(plain((block.get(t) or {}).get("rich_text")), record["now"]):
                raise ConflictError("the added text was edited in Notion")
            self.client.blocks.delete(block_id=block_id)
            return "Added text removed."
        block = self._current(block_id)
        t = block["type"]
        data = block.get(t) or {}
        if kind == "checked":
            if bool(data.get("checked")) != record["now"]:
                raise ConflictError("the checkbox was changed in Notion")
            update = {"checked": record["was"]}
            if record.get("rich") is not None:
                if not _reads(plain(data.get("rich_text")), record["text"]):
                    raise ConflictError("the to-do was edited in Notion after InkBridge changed it")
                update["rich_text"] = record["rich"]
            self.client.blocks.update(block_id=block_id, to_do=update)
            return "Tick undone."
        if kind == "text":
            if t != record["type"] or not _reads(plain(data.get("rich_text")), record["now"]):
                raise ConflictError("the block was edited in Notion after InkBridge changed it")
            self.client.blocks.update(block_id=block_id, **{t: {"rich_text": record["rich"]}})
            return "Printed text restored."
        raise ValueError(f"unknown undo {kind}")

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

    def _add(self, page_id: str, block_id: str | None, text: str) -> tuple[str, dict]:
        if not text.strip():
            raise ConflictError("nothing to add: the proposed text is empty")
        para = [{"type": "paragraph", "paragraph": {"rich_text": _rt(text)}}]
        if block_id:
            block = self._current(block_id)
            parent = block.get("parent") or {}
            parent_id = parent.get("page_id") or parent.get("block_id") or page_id
            res = self.client.blocks.children.append(block_id=parent_id, children=para, after=block_id)
            msg = "Added after the block."
        else:
            res = self.client.blocks.children.append(block_id=page_id, children=para)
            msg = "Added at the end of the page."
        new_id = _added_id(res, text)
        return msg, ({"kind": "added", "block_id": new_id, "now": text} if new_id else {})


def _added_id(res, text: str) -> str | None:
    """The id of the paragraph just appended (the API returns the new blocks)."""
    for b in (res or {}).get("results", []) if isinstance(res, dict) else []:
        if b.get("type") == "paragraph" and plain((b.get("paragraph") or {}).get("rich_text")) == text:
            return b["id"]
    return None


def _missing_status_options(prop: dict | None) -> dict | None:
    """The Status column with the options a newer InkBridge needs added (existing options
    are kept as they are), or None if nothing is missing."""
    if not prop or prop.get("type") != "select":
        return None
    have = (prop.get("select") or {}).get("options") or []
    names = {o.get("name") for o in have}
    extra = [{"name": n, "color": c} for n, c in STATUS_OPTIONS.items() if n not in names]
    if not extra:
        return None
    keep = [{k: o[k] for k in ("id", "name", "color") if k in o} for o in have]
    return {"select": {"options": keep + extra}}
