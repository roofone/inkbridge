"""Turn a page into Markdown. Providers are interchangeable (see ADR 0004)."""

from __future__ import annotations

import base64
from collections.abc import Callable
from typing import Protocol

from inkbridge.adapters.notion.preferences import prompt_section
from inkbridge.models import (
    CLEAN_MARK,
    NOTES_MARK,
    RESTRUCTURE_MARK,
    UNDO_MARK,
    PageRecord,
    Transcript,
    split_marks,
)

PROMPT = """Transcribe this handwritten notebook page to Markdown.

Rules:
- Verbatim: keep the writer's words and order. Do not summarize, fix grammar, or add content.
- Headings the writer marked or wrote as titles become Markdown headings (#, ##).
- Bulleted or numbered lists stay lists. Keep the writer's own numbers, including circled
  numbers (write ① ② ③), as text at the start of the item ("- ① text"), in the order the
  items appear on the page; never renumber or reorder them.
- Never add punctuation the writer didn't write. Words written apart (a margin note, an
  amount written off to the side) are separate lines, not joined with commas. A sentence that
  runs on over several lines stays whole: never put a side note in the middle of it; write
  the side note on its own line after it.
- A small hand-drawn square at the start of a line is a checkbox: write "- [ ] text". A tick,
  cross, or fill inside the square means done: write "- [x] text". A square in the left margin
  beside a line is a checkbox for that line too.
- Meeting notes may have a symbol in the left margin (or at the very start of a line) that
  marks the item beside it. Write each marked item as its own list item that starts with the
  symbol: an asterisk (a few short crossing strokes, no outline) or a diamond means a decision,
  write "- ◆ text"; a question mark
  means an open question, write "- ? text"; an arrow means a follow-up or a person, write
  "- → text". An item can run over several lines: join them into one line. Lines without a
  margin symbol are plain notes: transcribe them as usual.
- A line that starts with a hooked, L-shaped arrow ("↳") is a sub-item of the list item just
  above it: write "  - ↳ text". It is not a follow-up arrow.
- Crossed-out writing (a line, or several, drawn through the words): write what was crossed out
  between ~~ marks and never as normal text. For a whole line, keep its list mark or checkbox in
  front: "- ~~text~~", "- [ ] ~~text~~". Leave crossed-out words you can't read out altogether,
  and a word crossed out only to write it again. A line under the words is an underline, not
  this, and so is a "t" bar or a ruled line of the paper that touches them.
- Keep emphasis: underlined words as <u>text</u>, and words the writer boxed, circled, or wrote
  heavier as **text**.
- A hand-drawn five-pointed star (an outlined star shape, not an asterisk in the margin column)
  marks the passage beside it as important. Don't transcribe the
  star itself; start the first line of that passage with "⭐ ".
- Check digits carefully, especially in dates and numbers. A handwritten date is usually
  recent: today is {today}, so a year that reads one off from this year is likely this year.
- Write [illegible] for words you cannot read, and [sketch: short description] for drawings.
- Ignore printed page furniture such as page numbers and ruled lines.
- A small letter "c" with a circle drawn around it, in the bottom-right corner of the page, is
  an instruction to the software, not part of the notes. Don't transcribe it. When it is there,
  end your answer with one last line that reads exactly: [clean up]
- Likewise a small letter "u" with a circle around it, in the bottom-right corner, asks the
  software to undo a clean-up. Don't transcribe it. When it is there, end your answer with one
  last line that reads exactly: [undo clean up]
- A small letter "r" with a circle around it there asks for the page to be reorganised. Don't
  transcribe it. When it is there, end your answer with one last line that reads exactly:
  [restructure]
- A question mark with a circle around it in the bottom-right corner, away from the writing, asks
  for notes on the page. Don't transcribe it. When it is there, end your answer with one last
  line that reads exactly: [claude notes]
  A question mark in the left margin or in the writing, circled or not, is not this.
- A word you can't read with confidence (it may be transcribed wrong): write your best reading
  followed by " [?]", e.g. "Callum [?]". Use [illegible] only when you can't guess at all.
- A "[?]" (a question mark in square brackets) already written after a word is that same mark, from
  an earlier reading: write it as " [?]" after the word, once. It is not a checkbox, an open
  question or a request for notes.
Return only the Markdown."""


def _box(rect: tuple[int, int, int, int]) -> str:
    return f"left={rect[0]}, top={rect[1]}, right={rect[2]}, bottom={rect[3]}"


def base_prompt() -> str:
    """PROMPT with today's date in it (handwritten dates are read against it)."""
    from datetime import UTC, datetime

    return PROMPT.replace("{today}", datetime.now(UTC).date().isoformat())


def build_prompt(page: PageRecord, preferences: str = "") -> str:
    """The base prompt, plus where the tablet says headings and stars are (if anywhere), plus
    the writer's own notes from their Writing preferences page in Notion.

    Supernote stores marked headings and stars as boxes only (no text), in the same pixel space
    as the rendered page image, so the model is told where to look.
    """
    prompt = base_prompt()
    if page.headings:
        level = "of that level (level 1 = #, level 2 = ##)"
        if page.split:
            level = "of level 1 (#), whatever its level on the tablet"
        lines = [
            f"- level {h.level}: box {_box(h.rect)}"
            for h in sorted(page.headings, key=lambda h: (h.rect[1], h.rect[0]))
        ]
        where = (", and use the first one as the page's first line" if page.split else
                 ", each in its place among the page's lines (where it is written, not moved"
                 " to the top)")
        prompt += (
            "\n\nThe writer marked these areas as headings on the tablet (pixel boxes on this"
            " image, top to bottom). Make the text inside each one a Markdown heading " + level
            + where + ". Only the words inside the box are the heading: when the box holds"
            " part of a line, the words before it go on their own line above the heading and"
            " the words after it on their own line below:\n"
            + "\n".join(lines)
        )
    if page.split:
        prompt += (
            "\n\nThis notebook is split into one record per marked heading. Use a level-1"
            " heading (#) only for the marked areas listed above, and ## or lower for any"
            " other titles. If no areas are listed, use no # heading at all."
        )
    if page.stars:
        lines = [f"- star at {_box(r)}" for r in sorted(page.stars, key=lambda r: (r[1], r[0]))]
        prompt += (
            "\n\nThe tablet recognized these hand-drawn stars (pixel boxes on this image). Mark"
            " the passage each one sits beside with \"⭐ \" as described above:\n"
            + "\n".join(lines)
        )
    return prompt + prompt_section(preferences)


class Transcriber(Protocol):
    def transcribe(self, page: PageRecord, png: bytes) -> Transcript | None: ...


class NullTranscriber:
    def transcribe(self, page: PageRecord, png: bytes) -> Transcript | None:
        return Transcript(markdown="", source="none")


class NativeTextTranscriber:
    """Uses the tablet's own handwriting recognition when the notebook has it."""

    def transcribe(self, page: PageRecord, png: bytes) -> Transcript | None:
        if not page.recognized_text:
            return None
        return Transcript(markdown=page.recognized_text, source="native")


class ClaudeTranscriber:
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

    def transcribe(self, page: PageRecord, png: bytes) -> Transcript | None:
        response = self.client.beta.messages.create(
            model=self.model,
            max_tokens=16000,
            output_config={"effort": "medium"},
            # If a safety classifier declines, retry on a fallback model in the same call.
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
                                "data": base64.standard_b64encode(png).decode(),
                            },
                        },
                        {"type": "text", "text": build_prompt(page, self._preferences())},
                    ],
                }
            ],
        )
        if response.stop_reason == "refusal":
            return None
        text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
        if response.stop_reason == "max_tokens":  # keep what there is, but never rewrite from it
            text = text.rstrip() + "\n\n[illegible]"
        markdown, marks = split_marks(text.strip())
        return Transcript(markdown=markdown, source="claude", model=response.model,
                          clean_up=CLEAN_MARK in marks, undo_clean=UNDO_MARK in marks,
                          restructure=RESTRUCTURE_MARK in marks, ask_notes=NOTES_MARK in marks)

    def _preferences(self) -> str:
        return self.preferences() if self.preferences else ""


class ChainTranscriber:
    """First provider that returns a transcript wins."""

    def __init__(self, *providers: Transcriber) -> None:
        self.providers = providers

    def transcribe(self, page: PageRecord, png: bytes) -> Transcript | None:
        for p in self.providers:
            result = p.transcribe(page, png)
            if result is not None:
                return result
        return Transcript(markdown="", source="none")


def build_transcriber(
    mode: str,
    anthropic_api_key: str | None,
    model: str,
    preferences: Callable[[], str] | None = None,
) -> Transcriber:
    """`preferences()` returns the writer's notes to add to Claude's prompt ("" for none)."""
    if mode == "off":
        return NullTranscriber()
    if mode == "native":
        return ChainTranscriber(NativeTextTranscriber())
    if mode == "claude":
        return ChainTranscriber(ClaudeTranscriber(api_key=anthropic_api_key, model=model, preferences=preferences))
    if mode == "auto":
        if anthropic_api_key:
            claude = ClaudeTranscriber(api_key=anthropic_api_key, model=model, preferences=preferences)
            return ChainTranscriber(NativeTextTranscriber(), claude)
        return ChainTranscriber(NativeTextTranscriber())
    raise ValueError(f"unknown transcriber mode: {mode}")
