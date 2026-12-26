# How InkBridge uses AI

An AI model reads handwriting and judges what was meant. Code decides what may be written, checks each
answer, and records how to take it back.

**Models today:** every call uses Anthropic's Claude, and `INKBRIDGE_CLAUDE_MODEL` picks which one. Each
job sits behind a small class, so another provider means writing those classes for it. That provider
would need image input, structured output and, for looked-up facts, web search with citations. The
prompts would need testing again. No other provider has been built or tried.

## The calls

| Job | Input | Output | Code |
| --- | --- | --- | --- |
| Transcribe a page | Page image, plus the tablet's heading and star boxes | Markdown | [`ai/transcriber.py`](../backend/inkbridge/ai/transcriber.py) |
| Read pen marks | Printed page with new ink in red and old ink in gray, plus each block's text and position | JSON (schema) | [`ai/annotations.py`](../backend/inkbridge/ai/annotations.py) |
| Read a page's layout | Page image with numbered boxes around groups of strokes, plus the transcript | JSON list | [`ai/layout.py`](../backend/inkbridge/ai/layout.py) |
| Reorganize a page | Transcript | Markdown | [`ai/layout.py`](../backend/inkbridge/ai/layout.py) |
| Write notes | The page, with other pages from its notebook and the ones you ticked | JSON (schema) | [`ai/notes.py`](../backend/inkbridge/ai/notes.py) |
| Look up a fact | One question, with web search | One cited sentence | [`ai/notes.py`](../backend/inkbridge/ai/notes.py) |
| Find appointments | Transcript, the dates it is read against, and events already added | JSON (schema) | [`ai/appointments.py`](../backend/inkbridge/ai/appointments.py) |
| Pick a notebook for a sent page | Notebook names, the page's title and its start | One name or none | [`ai/matcher.py`](../backend/inkbridge/ai/matcher.py) |

## Keeping answers honest

**Doubt is part of the answer.** The transcriber marks a guess `[?]` and a word it can't read
`[illegible]`. When the model later rewrites the page, `keep_unsure` puts the marks back on the words that
had them and removes any new ones.

**An answer must point at something real.** A pen edit that names no printed block becomes a note, not
an edit. A note is dropped unless its quoted line is on the page and it cites a page the model was shown, or
a web source. A notebook name has to be on the list.

**Leaving something out is safe.** Strokes the layout answer doesn't mention stay as drawn, and only a
mark in the bottom-right corner can be removed. A reorganized page is compared with the notes; if points
are missing, the model is asked once more with those points named, and the fuller version is used.

**Review by exception.** Pen edits go straight on the page. One below high confidence carries `[?]` after
the changed words, and an unsure delete strikes the text through. If you changed the block after it was
printed, your text stays and the pen's version goes under it. Every edit is logged with a picture of the
handwriting and can be undone. An earlier version held unsure edits in a queue, which the owner rarely opened
([ADR 0015](adr/0015-annotations-review-by-exception.md)).

## Untrusted text and private notes

Handwriting and Notion pages end up in prompts, so they can try to steer them. The limits:

- No call that reads a page has tools. Its answer is text or JSON that code acts on.
- The web search call sees one question and nothing else. The prompt says to leave private names out of
  it; code doesn't check that, so treat it as a strong habit, not a guarantee.
- The notes feature ("Claude's notes" in the app) reads only the notebooks you ticked and the page's own.
- Pen edits apply without review by default. `auto_apply: off` changes that.

[SECURITY.md](SECURITY.md) covers what is sent where.

## Adapting to one person's handwriting

A "Writing preferences" page in Notion holds the writer's quirks, languages and names, and is added to the
prompts. Personal rules live there, so the prompts in this repository stay general and the owner can fix
a misreading by editing a page ([ADR 0010](adr/0010-writing-preferences-in-notion.md)).

## Testing prompts

Unit tests use scripted answers, including bad ones, to check the code around the model. They can't say
whether a prompt reads real handwriting well.

For that, [`sync/replay.py`](../backend/inkbridge/sync/replay.py) (option `dev_replay`, off by default) runs
the current prompts on a page already archived in Notion. The clean-up happens in memory, and the picture can go to
a scratch page. Nothing is written to the notebook, its record or the sync state. Prompt changes are tried
this way on pages that went wrong before.

There is no scored accuracy benchmark yet. Results are judged by eye.

## Cost

- A page is transcribed again only when its content hash changes.
- The tablet's own recognized text is used when there is some.
- A page that mentions no day isn't checked for appointments.
- Notes wait until a page has been left alone, so a page added to all day is read once.
