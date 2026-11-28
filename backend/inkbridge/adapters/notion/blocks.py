"""Minimal Markdown -> Notion blocks for transcripts (headings, lists, to-dos, paragraphs)."""

from __future__ import annotations

import re

MAX_TEXT = 2000  # Notion's per-rich-text limit


_MARK = re.compile(r"(\*\*|~~|<u>|</u>|\*)")
_STYLE = {"**": "bold", "*": "italic", "~~": "strikethrough", "<u>": "underline", "</u>": "underline"}


def _spans(text: str) -> list[tuple[str, frozenset[str]]]:
    """Split inline Markdown (**bold**, *italic*, ~~strike~~, <u>underline</u>) into styled runs.
    If the markers don't pair up, the line is kept as plain text rather than guessed at."""
    on: set[str] = set()
    spans: list[tuple[str, frozenset[str]]] = []
    for tok in _MARK.split(text):
        if not tok:
            continue
        style = _STYLE.get(tok)
        if style is None:
            spans.append((tok, frozenset(on)))
        elif tok == "<u>":
            on.add(style)
        elif tok == "</u>":
            if style not in on:
                return [(text, frozenset())]
            on.discard(style)
        else:
            on.symmetric_difference_update({style})
    if on:
        return [(text, frozenset())]
    return spans


def _rich(text: str) -> list[dict]:
    out: list[dict] = []
    for run, styles in _spans(text) or [("", frozenset())]:
        for i in range(0, max(len(run), 1), MAX_TEXT):
            item: dict = {"type": "text", "text": {"content": run[i : i + MAX_TEXT]}}
            if styles:
                item["annotations"] = {s: True for s in sorted(styles)}
            out.append(item)
    return out


def restyle_rich_text(rich_text: list[dict]) -> list[dict] | None:
    """New rich text for plain text that still holds Markdown markers, or None if unchanged."""
    for r in rich_text:
        styled = any(v is True for v in (r.get("annotations") or {}).values())
        if r.get("type") != "text" or styled or (r.get("text") or {}).get("link"):
            return None  # already formatted, or holds links/mentions/equations: leave it
    text = "".join(r["text"]["content"] for r in rich_text)
    if not _MARK.search(text):
        return None
    new = _rich(text)
    if [r["text"]["content"] for r in new] == [r["text"]["content"] for r in rich_text] and not any(
        "annotations" in r for r in new
    ):
        return None
    return new


def _block(kind: str, text: str, **extra) -> dict:
    return {"object": "block", "type": kind, kind: {"rich_text": _rich(text), **extra}}


_TODO = re.compile(r"^[-*]\s+\[( |x|X)\]\s*(.*)$")
_BULLET = re.compile(r"^[-*•]\s+(.*)$")
_NUMBER = re.compile(r"^\d+[.)]\s+(.*)$")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")


def markdown_to_blocks(md: str) -> list[dict]:
    blocks: list[dict] = []
    para: list[str] = []

    def flush():
        if para:
            blocks.append(_block("paragraph", " ".join(para)))
            para.clear()

    for raw in md.splitlines():
        line = raw.strip()
        if not line:
            flush()
            continue
        if m := _HEADING.match(line):
            flush()
            level = min(len(m.group(1)), 3)
            blocks.append(_block(f"heading_{level}", m.group(2)))
        elif m := _TODO.match(line):
            flush()
            blocks.append(_block("to_do", m.group(2), checked=m.group(1).lower() == "x"))
        elif m := _BULLET.match(line):
            flush()
            blocks.append(_block("bulleted_list_item", m.group(1)))
        elif m := _NUMBER.match(line):
            flush()
            blocks.append(_block("numbered_list_item", m.group(1)))
        else:
            para.append(line)
    flush()
    return blocks
