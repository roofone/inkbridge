"""Claude reads a page's layout for clean-up (ADR 0013): which groups of pen strokes are
lines of text, which are drawings, and which is the clean-up mark."""

from __future__ import annotations

import base64
import json

ITEM_PROMPT = """This is a handwritten notebook page. Red boxes with blue numbers mark groups of pen strokes.
The page's transcript:
---
{transcript}
---
Sort every numbered box into items. Reply with JSON only: a list of
{{"ids": [box numbers], "kind": "text" | "drawing" | "mark", "text": "...", "mixed": [box numbers],
"checkbox": box number, "angle": degrees}}.
- "text": ONE physical line of handwriting. Never combine two lines, even when a sentence wraps
  onto the next line: each line is its own item. "text" is that line's exact words, spelled as in
  the transcript (fix only misreadings). Leave out list marks, arrows and checkboxes drawn
  before the words.
- "angle" (text only): how far the line is turned, in degrees clockwise: 0 for level
  writing, 90 for writing that runs down the page (letter tops facing right), -90 for writing
  that runs up the page (letter tops facing left). Turned writing is also one item per line:
  each column of sideways writing is its own item.
- "drawing": arrows, lines, brackets, boxes, checkboxes, underlines, sketches. No "text".
- "mark": only the circled c in the bottom-right corner (the clean-up mark). No "text".
- A text line that is a to-do with a drawn checkbox in front of it: give the checkbox's box
  number in "checkbox" (and leave it out of every other item).
- A box holding both words and an arrow, line or other drawing goes under text, with its
  number also in "mixed".
Every box number appears in exactly one item."""

DRAWN_PROMPT = (
    "Handwriting with each pen stroke boxed and numbered. Which strokes belong to an arrow, "
    "line, box or other drawing rather than to letters? Reply with a JSON list of numbers only."
)


def _json(text: str, open_: str, close: str):
    start, end = text.find(open_), text.rfind(close)
    if start < 0 or end < start:
        raise ValueError("no JSON in the reply")
    return json.loads(text[start : end + 1])


class ClaudeLayout:
    def __init__(self, api_key: str | None = None, model: str = "claude-opus-5-5", client=None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic(api_key=api_key)
        self.client = client
        self.model = model

    def _ask(self, png: bytes, prompt: str) -> str:
        response = self.client.messages.create(
            model=self.model,
            max_tokens=8000,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                             "data": base64.standard_b64encode(png).decode()}},
                {"type": "text", "text": prompt},
            ]}],
        )
        return "".join(b.text for b in response.content if getattr(b, "type", None) == "text")

    def label(self, image_png: bytes, transcript: str) -> list[dict]:
        return _json(self._ask(image_png, ITEM_PROMPT.format(transcript=transcript)), "[", "]")

    def drawn(self, image_png: bytes) -> list[int]:
        out = _json(self._ask(image_png, DRAWN_PROMPT), "[", "]")
        return [n for n in out if isinstance(n, int)]
