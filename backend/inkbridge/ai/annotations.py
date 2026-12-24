"""Read pen markup on a printed Notion page and say what change it asks for (Claude vision).

The model sees the printed page with the new ink in red (earlier ink in gray) and the list
of printed blocks with their pixel bands, and returns proposals as JSON. Nothing here edits
Notion: proposals go to the review database and wait for the user's Apply.
"""

from __future__ import annotations

import base64
import io
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass

from inkbridge.adapters.notion.preferences import prompt_section
from inkbridge.sync.ink import Region

log = logging.getLogger(__name__)

ACTIONS = ("replace_text", "delete_block", "check", "uncheck", "add_text", "note")

PROMPT = """This is one page of a Notion document printed as a PDF and read on an e-ink \
tablet. The reader wrote on it with a pen. Pen strokes added since the last check are RED. \
Earlier strokes, already handled, are GRAY: ignore them except as context.

Printed blocks on this page, top to bottom (pixel bands on this image, then the block's \
type and its exact printed text):
{blocks}

For each red annotation, say what change to the Notion document it asks for:
- replace_text: words crossed out and/or new words written in or above a line (a caret, \
a correction above a struck word). Give the block's full new text in "text": the printed \
text with the change applied, everything else verbatim. A to_do whose printed text is empty \
is a blank line to write on: writing on it is replace_text with the writing as "text".
- delete_block: the whole block is struck through or crossed out.
- check / uncheck: a checkbox (☐ or ☑) was ticked, crossed, or filled / was struck out.
- add_text: new text the reader wants added as its own paragraph after the block (an \
arrow or insertion mark, or writing between blocks). Text in "text".
- note: a margin note, question, or comment that is not a direct edit (e.g. "book a \
table", "ask Sam", "?"). Transcribe it into "text". Writing on the Notes page, or anywhere \
with no block nearby, is a note with block "".
Rules:
- One entry per annotation; join strokes that belong together (a strike line and its \
replacement word are one replace_text).
- Underlines, circles, highlights, and stars with no words are emphasis: report them as \
note with text describing the mark (e.g. "underlined: next Friday"), confidence "low".
- block is the B-number of the block the annotation belongs to, or "" if none.
- box: [left, top, right, bottom] pixels around the red strokes of this annotation.
- summary: under 12 words, e.g. "Replace “lake” with “river”".
- confidence: high when the mark and its meaning are clear, medium if the handwriting or \
target is a guess, low if unsure.
- A printed "[?]" marks a word an earlier reading was unsure of. When the reader crosses out \
just the "[?]", the word is right: replace_text with the "[?]" left out. When they correct the \
word before it, leave the "[?]" out too.
- Transcribe handwriting verbatim; write [illegible] for words you cannot read.
- If there is no red ink that means anything (a stray dot), return no edits."""

SCHEMA = {
    "type": "object",
    "properties": {
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "block": {"type": "string"},
                    "action": {"type": "string", "enum": list(ACTIONS)},
                    "text": {"type": "string"},
                    "summary": {"type": "string"},
                    "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
                    "box": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["block", "action", "text", "summary", "confidence", "box"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["edits"],
    "additionalProperties": False,
}


@dataclass
class Proposal:
    block_id: str | None
    action: str
    text: str
    summary: str
    confidence: str
    box: list[int]


def block_list(regs: list[Region]) -> tuple[str, dict[str, str]]:
    """Prompt lines and B-number → block ID."""
    lines, ids = [], {}
    for i, r in enumerate(regs, start=1):
        ref = f"B{i}"
        ids[ref] = r.block_id
        text = r.text.replace("\n", " ")[:400]
        lines.append(f"{ref}: y {r.top}-{r.bottom}, {r.type}: {json.dumps(text, ensure_ascii=False)}")
    return "\n".join(lines) or "(none: this is the blank Notes page)", ids


def parse(raw: str, ids: dict[str, str]) -> list[Proposal]:
    data = json.loads(raw)
    out = []
    for e in data.get("edits", []):
        action = e.get("action")
        if action not in ACTIONS:
            continue
        ref = (e.get("block") or "").strip()
        block_id = ids.get(ref)
        if action != "note" and action != "add_text" and not block_id:
            # An edit with no block to apply to is still worth showing as a note.
            action = "note"
        box = [int(v) for v in (e.get("box") or [])][:4]
        out.append(Proposal(block_id, action, (e.get("text") or "").strip(),
                            (e.get("summary") or "").strip()[:200],
                            e.get("confidence") or "low", box if len(box) == 4 else []))
    return out


class ClaudeAnnotationReader:
    def __init__(
        self,
        api_key: str | None = None,
        model: str = "claude-opus-5-5",
        client=None,
        preferences: Callable[[], str] | None = None,
    ):
        if client is None:
            import anthropic

            client = anthropic.Anthropic(api_key=api_key)
        self.client = client
        self.model = model
        self.preferences = preferences

    def prompt(self, blocks: str) -> str:
        prefs = self.preferences() if self.preferences else ""
        return PROMPT.format(blocks=blocks) + prompt_section(prefs)

    def read(self, image, regs: list[Region]) -> list[Proposal]:
        blocks, ids = block_list(regs)
        buf = io.BytesIO()
        image.save(buf, "PNG", optimize=True)
        response = self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            output_config={
                "effort": "high",
                "format": {"type": "json_schema", "schema": SCHEMA},
            },
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": base64.standard_b64encode(buf.getvalue()).decode(),
                            },
                        },
                        {"type": "text", "text": self.prompt(blocks)},
                    ],
                }
            ],
        )
        if response.stop_reason == "refusal":
            log.warning("annotation reading declined")
            return []
        text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
        return parse(text, ids)
