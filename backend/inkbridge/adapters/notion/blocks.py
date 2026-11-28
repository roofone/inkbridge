"""Minimal Markdown -> Notion blocks for transcripts (headings, lists, to-dos, paragraphs)."""

from __future__ import annotations

import re

MAX_TEXT = 2000  # Notion's per-rich-text limit


def _rich(text: str) -> list[dict]:
    chunks = [text[i : i + MAX_TEXT] for i in range(0, len(text), MAX_TEXT)] or [""]
    return [{"type": "text", "text": {"content": c}} for c in chunks]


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
