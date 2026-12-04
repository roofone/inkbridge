# ADR 0010: Writing preferences live in a Notion page

Status: accepted (2026-12-04).

## Context

Some transcription errors come from how one person writes (a digit drawn with serifs read as
another digit, mixed languages, private abbreviations). Rules for that used to be hard-coded
in the transcription prompt, which puts personal details in a public repo and needs a release
to change. The owner also wants to keep facts like name, languages and time zone in one place.

## Decisions

**A Notion page, not an app option or a repo file.** "Writing preferences" sits on the page
that holds the pages database, like Notebooks and Tasks, so it needs no configuration. It is
free text: the owner writes what helps, and the model reads it as context. An HA option
would be a single-line text box; a file under `/app_configs` would need the HA file editor.
Notion is where the owner already works, and edits apply without a rebuild.

**Found without setup.** By the page ID kept in state meta (`preferences_page`), else by
title among the parent page's child pages, else created from a template (a help callout and
three empty headings). Callouts aren't sent; a page with only headings is empty.

**Read rarely, fail soft.** The text is re-read at most every 10 minutes and capped at 4,000
characters. If Notion can't be reached, the last text read is kept.

**Both Claude prompts.** Transcription and annotation reading get the same block, wrapped in
`<writer_preferences>` and marked as context, not text to copy. The tablet's own recognized
text (native transcriber) is unaffected.

**No re-transcription.** Changing preferences doesn't change page content hashes, so pages
already published aren't re-read (ADR 0002). That keeps an edit from costing a full backlog.

## Consequences

The writer-specific digit rule moved out of the prompt into the owner's page. The `preferences`
option (default on) turns the feature off.
