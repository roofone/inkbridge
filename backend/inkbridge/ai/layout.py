"""Claude reads a page's layout for clean-up (ADR 0013): which groups of pen strokes are
lines of text, which are drawings, and which is the clean-up mark."""

from __future__ import annotations

import base64
import json
import re

ITEM_PROMPT = """This is a handwritten notebook page. Red boxes with blue numbers mark groups of pen strokes.
The page's transcript:
---
{transcript}
---
Sort every numbered box into items. Reply with JSON only: a list of
{{"ids": [box numbers], "kind": "text" | "drawing" | "mark", "text": "...", "mixed": [box numbers],
"checkbox": box number, "angle": degrees}}.
- "text": ONE physical line of handwriting. Never combine two lines, even when a sentence wraps
  onto the next line: each line is its own item. Words written apart from a line (a margin
  note beside it, an amount written off to one side or a little higher) are their own item,
  even when they sit on the same ruled line. "text" is the words the writer meant, spelled
  correctly. Start from the transcript, but it copies slips of the pen and misreads (a
  dropped or swapped letter that makes a different word or no word): write the word that
  fits the sentence instead. Never reword or rephrase. Keep a " [?]" the transcript puts after
  a word it was unsure of. Leave out drawn list marks (dashes, bullets,
  circled numbers), arrows and checkboxes before the words: when one shares a box with the
  words, that box goes in "mixed" so the mark is kept as drawn. A number or letter written
  before a point ("1.", "2)", "a.") is not a drawn mark: keep it at the start of "text".
- "angle" (text only): how far the line is turned, in degrees clockwise: 0 for level
  writing, 90 for writing that runs down the page (letter tops facing right), -90 for writing
  that runs up the page (letter tops facing left). A line that only drifts up or down as it
  was written is 0; give an angle only for writing deliberately turned. Turned writing is also one item per line:
  each column of sideways writing is its own item.
- "drawing": arrows, lines, brackets, boxes, checkboxes, underlines, sketches. No "text".
- "mark": only the circled c in the bottom-right corner (the clean-up mark), and a circled
  question mark there too, if there is one. No "text".
- A text line that is a to-do with a drawn checkbox in front of it: give the checkbox's box
  number in "checkbox" (and leave it out of every other item).
- A box holding both words and an arrow, line or other drawing goes under text, with its
  number also in "mixed". That includes an underline or box that also holds a few letters of
  the line (the end of a word that runs into its underline): those letters are text.
Every box number appears in exactly one item."""

DRAWN_PROMPT = (
    "Handwriting with each pen stroke boxed and numbered. Which strokes belong to an arrow, "
    "line, box, list mark (dash, bullet, circled number) or other drawing rather than to "
    "letters? A stroke that forms any letter is a "
    "letter stroke, even when it runs on into an underline or flourish. Reply with a JSON "
    "list of numbers only."
)


PROOF_PROMPT = """These are lines of a handwritten note, already read from the page. Proofread
them for a clean copy: fix spelling mistakes, slips of the pen and misread words, including a
slip that is itself a real word but doesn't fit the sentence. Never reword, rephrase, add or
drop words, and keep each line's words on that line. Keep every " [?]" mark (it flags a word
that may be misread); when you are sure of the right word, write it without the mark. Reply with JSON only: the list of lines,
same count and order.
{lines}"""


RESTRUCTURE_PROMPT = """These are handwritten notes, already transcribed. Rewrite them as a
master note-taker would, as a clean page in Markdown that is quick to scan.
First decide what kind of page it is (a meeting or 1:1, a brainstorm, a lecture or reading
notes, a to-do list, a plan, a journal entry) and choose the structure that suits it; a to-do
list stays a list, a brainstorm stays loose, a meeting gets its outcomes.
- A "# " title: the writer's own opening line, not shortened. When the notes have a date,
  put it at the end of the title line after " | ", exactly as written ("# Title | 12/17/26");
  it is drawn at the right of the title.
- Right under the title, one bold line, "**TL;DR: ...**", in one or two short sentences:
  what the page is about, then its main outcome and next step when the notes have them.
  Always write it when the page has three or more points; leave it out on a shorter page.
  There is no other summary line.
- Related points grouped under short "## " headings, even when they were written in different
  places on the page, but only real topics named from the notes' own words. Never a filler
  heading ("Other", "Notes", "Numbered points", "Misc"); a short page may need none at all.
- Keep the writer's own structure (their headings, their numbered points ① ② ③, what sits
  under what). A heading the writer wrote mid-page stays a "## " heading at that place, over
  what follows it; it is not the title unless it is the first line. But a word the writer
  marked as a heading in the middle of a sentence (the notes show the start of the line, then
  the word as a "## " heading on the next line: "This is a heading:" then "## Bottel") stays
  in its sentence where it was written ("- This is a heading: Bottle"), unless it heads a
  section of the page: the points after it are about it. a line written with "↳" or indented under another is a sub-bullet of it.
  A line starting "⭐ " was starred by the writer: keep the ⭐.
- A side note is its own point: never join it to a sentence it was written next to.
- One idea per bullet, short. Details of a point go on indented sub-bullets. Never join
  separate points on one line with semicolons or commas to save space. Arrows become "→ ".
- At the end, only the sections that have content, in this order: "## Decisions",
  "## Actions", "## Open questions". Only items the notes state as such. Move an item there,
  with its sub-bullets (a "↳" line under an action stays under that action); don't also
  repeat it above. Each action is "- [ ] Owner: task (due date)", ticked ones
  "- [x] ...", in the writer's own words. Write "Owner: " only when the notes name who
  does it, and "(due date)" only when they give one; never write "?" or guess either one,
  and never add a word to the task (no "Do" in front). Leave out a section that would be
  empty.
- A blank line before each "## " heading.
- Fix spelling mistakes and slips of the pen everywhere, headings included ("heding" →
  "heading"), without changing the meaning.
- Nothing dropped and nothing invented: every fact, name, number and question stays. Where
  the same point is written twice, write it once. Tighten wording only where the meaning is
  unchanged. Keep every " [?]" and [illegible] the notes already have, but never add a new
  "[?]".
- A "(sp)", "(sp?)", "(spelling)" or "(misspelled)" the writer put after a word, on the same
  line or the next, asks for its spelling to be checked: write the word correctly and drop
  the note. It is never a point of its own.
- An item written with "→" is a follow-up, not a decision: keep it as "→ " text where it
  belongs; "## Decisions" only holds what the notes state as decided.
- Last, on its own line: "Keywords: " and at most two keywords someone would search for to
  find this page again: the project, person or subject the page is about, as a singular
  noun ("budget", not "budgets"). Never a word picked out of a sentence, and nothing about
  the page itself. When nothing fits, write "Keywords: " with none. Not counted as a line of
  the page.
- It must fit one notebook page: {max_lines} lines at most, counting blank lines and a long
  line as two. If it is too long, shorten the wording, never drop points.
{sketches}Reply with the Markdown only.
---
{notes}"""

SKETCH_NOTE = """- These words belong to sketches that stay drawn on the page, under the notes: leave them
  out, and leave out every "[sketch: ...]" line: {words}
"""


RETRY_NOTE = """
---
An earlier version left out these points of the notes. Keep every one of them this time,
in the writer's words (shorten other wording if the page is too full):
{points}"""

_WORD = re.compile(r"[A-Za-z0-9]{3,}")


def _words(line: str) -> list[str]:
    return [w.lower()[:4] for w in _WORD.findall(line)]


def missing_points(notes: str, restructured: str, sketched: list[str] = ()) -> list[str]:
    """Lines of the notes most of whose words the restructured version doesn't have (a
    point left out). Sketch lines and the words of kept sketches don't count."""
    have = set(_words(restructured))
    skip = {w for s in sketched for w in _words(s)}
    out = []
    for line in notes.splitlines():
        text = line.strip()
        if not text or text.startswith("[sketch:") or text in ("[clean up]", "[restructure]"):
            continue
        words = [w for w in _words(re.sub(r"<[^>]+>", "", text)) if w not in skip]
        if words and sum(w in have for w in words) < 0.5 * len(words):
            out.append(re.sub(r"^[#\-*\s]+", "", text))
    return out


def _json_list(text: str) -> list:
    """The JSON list in a reply: the longest one, when Claude wrote more than one (a first try
    it then corrected) or brackets in the words around it."""
    best, size, at = None, 0, 0
    while (at := text.find("[", at)) >= 0:
        try:
            found, end = json.JSONDecoder().raw_decode(text, at)
        except ValueError:
            at += 1
            continue
        if end - at > size:
            best, size = found, end - at
        at = end
    if best is None:
        raise ValueError("no list in the reply")
    return best


def _items(text: str) -> list[dict]:
    out = _json_list(text)
    if not out or not all(isinstance(it, dict) for it in out):  # a list cut off inside, say
        raise ValueError("no list of items in the reply")
    return out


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
        prompt = ITEM_PROMPT.format(transcript=transcript)
        try:
            return _items(self._ask(image_png, prompt))
        except ValueError:  # a garbled reply: once more
            return _items(self._ask(image_png, prompt))

    def drawn(self, image_png: bytes) -> list[int]:
        out = _json_list(self._ask(image_png, DRAWN_PROMPT))
        return [n for n in out if isinstance(n, int)]

    def restructure(self, markdown: str, max_lines: int = 30,
                    sketched: list[str] | None = None) -> str:
        """The notes reorganised as a note-taker would (Markdown), in at most `max_lines`
        lines (the page's ruled lines). A version that leaves out a point of the notes is
        asked for once more, naming the points it left out; the one that keeps more wins."""
        prompt = RESTRUCTURE_PROMPT.format(
            notes=markdown, max_lines=max_lines,
            sketches=SKETCH_NOTE.format(words=", ".join(sketched) or "(none)")
            if sketched is not None else "")
        text = self._restructure_once(prompt)
        missing = missing_points(markdown, text, sketched or [])
        if missing:
            again = self._restructure_once(prompt + RETRY_NOTE.format(
                points="\n".join(f"- {m}" for m in missing)))
            if len(missing_points(markdown, again, sketched or [])) < len(missing):
                text = again
        return text

    def _restructure_once(self, prompt: str) -> str:
        response = self.client.messages.create(
            model=self.model, max_tokens=8000,
            messages=[{"role": "user", "content": prompt}])
        if getattr(response, "stop_reason", None) == "max_tokens":
            raise ValueError("the reply was cut short")  # writing it would lose the rest
        text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
        text = text.strip().removeprefix("```markdown").removeprefix("```").removesuffix("```")
        if not text.strip():
            raise ValueError("empty restructured notes")
        return text.strip()

    def proofread(self, lines: list[str]) -> list[str]:
        """The lines with spelling and slips fixed (same count), or unchanged on a bad reply."""
        response = self.client.messages.create(
            model=self.model,
            max_tokens=4000,
            messages=[{"role": "user", "content": PROOF_PROMPT.format(lines=json.dumps(lines))}],
        )
        text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
        try:
            out = _json_list(text)
        except ValueError:
            return lines
        if len(out) != len(lines) or not all(isinstance(x, str) and x.strip() for x in out):
            return lines
        return [x.strip() for x in out]
