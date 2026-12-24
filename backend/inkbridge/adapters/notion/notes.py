"""Claude's notes on a synced page: the block they are kept in, and reading the page around it
(ADR 0018).

The notes are one callout under the owner's text and above the scan. Everything InkBridge reads
back from Notion (pages sent to the tablet, a record's own text) leaves that callout out, so
Claude's words never pass for the owner's.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from inkbridge.adapters.notion.publisher import MARGIN_COLUMNS
from inkbridge.models import _plain as _plain_text

TITLE = "Claude's notes"
ICON = "💡"
_MARKDOWN = {
    "heading_1": "# ", "heading_2": "## ", "heading_3": "### ", "bulleted_list_item": "- ",
    "numbered_list_item": "1. ", "paragraph": "", "quote": "> ",
}


def _plain(block: dict) -> str:
    runs = (block.get(block.get("type")) or {}).get("rich_text") or []
    return "".join(r.get("plain_text") or (r.get("text") or {}).get("content", "") for r in runs)


def is_notes(block: dict) -> bool:
    if block.get("type") != "callout":
        return False
    icon = ((block["callout"] or {}).get("icon") or {}).get("emoji")
    return icon == ICON and _plain(block).strip() == TITLE


def notes_block(notes) -> dict:
    """The callout holding these notes (ai.notes.Note): the line each is about, the note, and
    links to the page or source behind it."""
    return {
        "object": "block", "type": "callout",
        "callout": {
            "rich_text": [_run(TITLE, bold=True)],
            "icon": {"type": "emoji", "emoji": ICON},
            "color": "gray_background",
            "children": [
                {"object": "block", "type": "bulleted_list_item", "bulleted_list_item": {
                    "rich_text": [
                        _run(f"“{_short(_line(n.line))}” ", italic=True, color="gray"),
                        _run(n.text),
                        *(r for label, url in n.links
                          for r in (_run(" · "), _run(_short(label, 80) or "source", url=url))),
                    ]}}
                for n in notes
            ],
        },
    }


def _run(text: str, url: str | None = None, **style) -> dict:
    run = {"type": "text", "text": {"content": text, **({"link": {"url": url}} if url else {})}}
    return {**run, "annotations": style} if style else run


def _line(text: str) -> str:
    """The quoted line without its list mark, checkbox and Markdown."""
    return _plain_text(re.sub(r"^\s*(#+|[-*•]|\d+[.)])\s+(\[[ xX]\]\s*)?", "", text))


def _short(text: str, limit: int = 120) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:.") + "…"


@dataclass
class Body:
    """A synced page as it is in Notion."""

    text: str  # the owner's part, as Markdown, without the summary at the top
    after: str | None  # the block the notes go under (None: at the end)
    notes: list[str] = field(default_factory=list)  # IDs of notes already there


class NotesBoard:
    def __init__(self, publisher) -> None:
        self.publisher = publisher
        self.client = publisher.client

    def notebooks(self) -> set[str] | None:
        return self.publisher.notes_notebooks()

    def last_edited(self, page_id: str) -> str:
        return self.publisher.last_edited(page_id)

    def read(self, page_id: str) -> Body:
        blocks: list[dict] = []
        cursor = None
        while True:
            more = {"start_cursor": cursor} if cursor else {}
            res = self.client.blocks.children.list(block_id=page_id, page_size=100, **more)
            blocks += res["results"]
            if not res.get("has_more"):
                break
            cursor = res["next_cursor"]
        notes = [b["id"] for b in blocks if is_notes(b)]
        blocks = [b for b in blocks if not is_notes(b)]
        end = len(blocks)
        while end and blocks[end - 1]["type"] == "image":  # the scans, under a divider
            end -= 1
        if end and blocks[end - 1]["type"] == "divider":
            end -= 1
        else:
            end = len(blocks)
        own = blocks[:end]
        after = own[-1]["id"] if own and end < len(blocks) else None
        dividers = [i for i, b in enumerate(own) if b["type"] == "divider"]
        if (dividers and own[0]["type"] == "heading_3"
                and _plain(own[0]) in ("Actions", *MARGIN_COLUMNS.values())):
            own = own[dividers[0] + 1:]  # past the summary, which repeats the page's lines
        lines = []
        for b in own:
            if b["type"] == "to_do":
                done = (b["to_do"] or {}).get("checked")
                lines.append(f"- [{'x' if done else ' '}] {_plain(b)}")
            elif b["type"] in _MARKDOWN:
                lines.append(_MARKDOWN[b["type"]] + _plain(b))
        return Body("\n".join(lines).strip(), after, notes)

    def write(self, page_id: str, notes) -> str:
        """Put the notes on the page in place of any there. Returns its new last-edited time.
        Reads the page itself, so trying again after a timeout can't leave two sets."""
        body = self.read(page_id)
        for block_id in body.notes:
            self.client.blocks.delete(block_id=block_id)
        if notes:
            self.append(page_id, notes, body.after)
        return self.last_edited(page_id)

    def append(self, page_id: str, notes, after: str | None = None) -> None:
        where = {"after": after} if after else {}
        self.client.blocks.children.append(
            block_id=page_id, children=[notes_block(notes)], **where)
