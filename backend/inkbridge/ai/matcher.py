"""Claude picks the notebook a Notion page sent to the tablet belongs in (ADR 0014)."""

from __future__ import annotations

import json
import re

PROMPT = """A page from Notion is going onto a Supernote tablet. File it inside the notebook it
belongs in, if one clearly fits.

Notebooks:
{names}

The page's title: {title}
The start of the page:
---
{text}
---
Reply with JSON only: {{"notebook": "<one name exactly as listed>"}}, or {{"notebook": null}}
when no notebook clearly fits (a guess is worse than none: the page then stays a separate
document)."""


class ClaudeNotebookMatcher:
    def __init__(self, api_key: str | None = None, model: str = "claude-opus-5-5", client=None):
        if client is None:
            import anthropic

            client = anthropic.Anthropic(api_key=api_key)
        self.client = client
        self.model = model

    def match(self, title: str, text: str, names: list[str]) -> str | None:
        if not names:
            return None
        response = self.client.messages.create(
            model=self.model,
            max_tokens=200,
            messages=[{"role": "user", "content": PROMPT.format(
                names="\n".join(f"- {n}" for n in names), title=title, text=text[:3000])}],
        )
        reply = "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
        return pick(reply, names)


def pick(reply: str, names: list[str]) -> str | None:
    """The listed name the reply chose, or None (no choice, or a name not on the list)."""
    m = re.search(r"\{.*\}", reply, re.DOTALL)
    try:
        chosen = json.loads(m.group(0)).get("notebook") if m else None
    except (ValueError, AttributeError):
        return None
    if not isinstance(chosen, str):
        return None
    by_lower = {n.lower(): n for n in names}
    return by_lower.get(chosen.strip().lower())
