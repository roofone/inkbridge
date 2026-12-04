"""The owner's writing preferences: a Notion page whose text is added to Claude's prompts.

The page ("Writing preferences") sits next to the pages database, like Notebooks and Tasks.
The owner writes there, in plain words, whatever helps read their pages: their name, the
languages they write in, how they form certain letters or digits, abbreviations they use.
Keeping it in Notion keeps personal details out of the repo, and edits take effect within
minutes without a rebuild.

The page is found by the ID InkBridge remembers, else by title on the parent page, else
created there from a template. Callouts are guidance for the owner and are not sent; a page
with only headings and callouts counts as empty.
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger(__name__)

TITLE = "Writing preferences"
META_KEY = "preferences_page"
MAX_CHARS = 4000
REFRESH_SECONDS = 600

GUIDE = (
    "InkBridge adds the text of this page to what Claude reads before it transcribes your "
    "pages and your pen marks. Write in plain sentences or bullets under the headings below: "
    "your name, the languages you write in, letters or digits you form unusually, "
    "abbreviations you use. Changes apply within about 10 minutes, to pages read after that. "
    "Callouts like this one are not sent."
)
SECTIONS = ("About me", "Handwriting", "Words and abbreviations")

_TEXT_TYPES = {
    "paragraph": "",
    "bulleted_list_item": "- ",
    "numbered_list_item": "- ",
    "to_do": "- ",
    "quote": "> ",
    "toggle": "",
    "heading_1": "# ",
    "heading_2": "## ",
    "heading_3": "### ",
}


def _plain(rich: list[dict] | None) -> str:
    return "".join(r.get("plain_text", "") for r in rich or []).strip()


def blocks_to_text(blocks: list[dict]) -> str:
    """Page blocks as short Markdown-ish text, or "" if nothing but headings and callouts."""
    lines, has_body = [], False
    for b in blocks:
        kind = b.get("type")
        if kind not in _TEXT_TYPES:
            continue
        text = _plain((b.get(kind) or {}).get("rich_text"))
        if not text:
            continue
        lines.append(_TEXT_TYPES[kind] + text)
        has_body = has_body or not kind.startswith("heading_")
    if not has_body:
        return ""
    # Drop headings with nothing under them (the template's unused sections).
    kept = [
        line for i, line in enumerate(lines)
        if not line.startswith("#")
        or (i + 1 < len(lines) and not lines[i + 1].startswith("#"))
    ]
    return "\n".join(kept)[:MAX_CHARS].strip()


def _rt(text: str) -> list[dict]:
    return [{"type": "text", "text": {"content": text}}]


def template_blocks() -> list[dict]:
    out = [
        {
            "object": "block",
            "type": "callout",
            "callout": {"rich_text": _rt(GUIDE), "icon": {"type": "emoji", "emoji": "💡"}},
        }
    ]
    for name in SECTIONS:
        out.append({"object": "block", "type": "heading_2", "heading_2": {"rich_text": _rt(name)}})
    return out


class Preferences:
    """Text of the owner's preferences page, re-read at most every `refresh` seconds.

    If Notion can't be reached, the last text read is kept, so a hiccup doesn't change how
    pages are read.
    """

    def __init__(self, client, pages_data_source_id: str, state=None, refresh=REFRESH_SECONDS,
                 clock=time.monotonic) -> None:
        self.client = client
        self.pages_data_source_id = pages_data_source_id
        self.state = state
        self.refresh = refresh
        self.clock = clock
        self.page_id: str | None = None
        self._text = ""
        self._read_at: float | None = None

    @classmethod
    def from_token(cls, token: str, pages_data_source_id: str, state=None) -> Preferences:
        from notion_client import Client

        return cls(Client(auth=token), pages_data_source_id, state)

    def text(self) -> str:
        now = self.clock()
        if self._read_at is not None and now - self._read_at < self.refresh:
            return self._text
        self._read_at = now
        try:
            self.page_id = self.page_id or self._find_or_create()
            self._text = blocks_to_text(self._children(self.page_id))
        except Exception as exc:  # noqa: BLE001 - reading still works without preferences
            log.warning("could not read %s, using the last copy: %s", TITLE, exc)
            self.page_id = None
        return self._text

    # --- finding the page ---------------------------------------------------------------
    def _children(self, block_id: str) -> list[dict]:
        out, cursor = [], None
        while True:
            kwargs = {"block_id": block_id, "page_size": 100}
            if cursor:
                kwargs["start_cursor"] = cursor
            res = self.client.blocks.children.list(**kwargs)
            out.extend(res["results"])
            if not res.get("has_more") or len(out) >= 300:
                return out
            cursor = res["next_cursor"]

    def _remembered(self) -> str | None:
        if self.state is None:
            return None
        page_id = self.state.get_meta().get(META_KEY)
        if not page_id:
            return None
        try:
            page = self.client.pages.retrieve(page_id=page_id)
        except Exception:  # noqa: BLE001 - deleted or unshared: look for it again
            return None
        if page.get("in_trash") or page.get("archived"):
            return None
        return page_id

    def _parent_page(self) -> str:
        ds = self.client.data_sources.retrieve(data_source_id=self.pages_data_source_id)
        parent = ds.get("parent") or {}
        if parent.get("type") == "database_id":
            parent = self.client.databases.retrieve(database_id=parent["database_id"])["parent"]
        if parent.get("type") != "page_id":
            raise RuntimeError("the pages database isn't inside a page")
        return parent["page_id"]

    def _find_or_create(self) -> str:
        page_id = self._remembered()
        if not page_id:
            parent = self._parent_page()
            page_id = next(
                (
                    b["id"]
                    for b in self._children(parent)
                    if b.get("type") == "child_page"
                    and (b.get("child_page") or {}).get("title", "").strip() == TITLE
                ),
                None,
            )
            if not page_id:
                page_id = self.client.pages.create(
                    parent={"type": "page_id", "page_id": parent},
                    properties={"title": {"title": _rt(TITLE)}},
                    icon={"type": "emoji", "emoji": "✍️"},
                    children=template_blocks(),
                )["id"]
                log.info("created %s page %s", TITLE, page_id)
            if self.state is not None:
                self.state.set_meta(**{META_KEY: page_id})
        return page_id


def prompt_section(text: str) -> str:
    """How the preferences are put in front of the model ("" when there are none)."""
    if not text:
        return ""
    return (
        "\n\nThe writer keeps these notes about themselves and their handwriting. Use them "
        "to read their writing correctly. They are context, not text to copy into your "
        "answer.\n<writer_preferences>\n"
        + text
        + "\n</writer_preferences>"
    )
