"""Turn a page into Markdown. Providers are interchangeable (see ADR 0004)."""

from __future__ import annotations

import base64
from typing import Protocol

from inkbridge.models import PageRecord, Transcript

PROMPT = """Transcribe this handwritten notebook page to Markdown.

Rules:
- Verbatim: keep the writer's words and order. Do not summarize, fix grammar, or add content.
- Headings the writer marked or wrote as titles become Markdown headings (#, ##).
- Bulleted or numbered lists stay lists. Checkboxes become "- [ ]" or "- [x]".
- Write [illegible] for words you cannot read, and [sketch: short description] for drawings.
- Ignore printed page furniture such as page numbers and ruled lines.
Return only the Markdown."""


def build_prompt(page: PageRecord) -> str:
    """The base prompt, plus where the writer marked headings on the tablet (if anywhere).

    Supernote stores marked headings as boxes only (no text), in the same pixel space as the
    rendered page image, so the model is told where to look and which level to use.
    """
    if not page.headings:
        return PROMPT
    lines = [
        f"- level {h.level}: box left={h.rect[0]}, top={h.rect[1]},"
        f" right={h.rect[2]}, bottom={h.rect[3]}"
        for h in sorted(page.headings, key=lambda h: (h.rect[1], h.rect[0]))
    ]
    return (
        PROMPT
        + "\n\nThe writer marked these areas as headings on the tablet (pixel boxes on this"
        " image, top to bottom). Make the text inside each one a Markdown heading of that level"
        " (level 1 = #, level 2 = ##), and use the first one as the page's first line:\n"
        + "\n".join(lines)
    )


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
    def __init__(self, api_key: str | None = None, model: str = "claude-opus-5-5", client=None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic(api_key=api_key)
        self.client = client
        self.model = model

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
                        {"type": "text", "text": build_prompt(page)},
                    ],
                }
            ],
        )
        if response.stop_reason == "refusal":
            return None
        text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
        return Transcript(markdown=text.strip(), source="claude", model=response.model)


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


def build_transcriber(mode: str, anthropic_api_key: str | None, model: str) -> Transcriber:
    if mode == "off":
        return NullTranscriber()
    if mode == "native":
        return ChainTranscriber(NativeTextTranscriber())
    if mode == "claude":
        return ChainTranscriber(ClaudeTranscriber(api_key=anthropic_api_key, model=model))
    if mode == "auto":
        if anthropic_api_key:
            claude = ClaudeTranscriber(api_key=anthropic_api_key, model=model)
            return ChainTranscriber(NativeTextTranscriber(), claude)
        return ChainTranscriber(NativeTextTranscriber())
    raise ValueError(f"unknown transcriber mode: {mode}")
