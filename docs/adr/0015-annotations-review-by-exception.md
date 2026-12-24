# ADR 0015: Pen edits, review by exception marked [?] on the page

Status: accepted (2026-12-22). Amends ADR 0012.

## Context

ADR 0012 applied high-confidence pen edits and left the rest as New rows in the "Proposed
edits" database. The owner rarely opens that database, so anything left there was in effect
lost. The owner asked to review only exceptions, marked "[?]", the same mark transcription
already uses for unsure words.

## Decisions

**Everything goes on the page.** `auto_apply: all` (new default) applies every proposal
except a low-confidence margin note (a bare underline or circle with no words, which carries
no text worth adding). Margin notes are added as a paragraph under their line.

**Unsure edits are flagged where they land.** An edit below high confidence, or with an
`[illegible]` word, gets " [?]" after the changed words (whole word, before punctuation). An
unsure tick gets " [?]" at the end of the to-do. An unsure delete strikes the text through and
adds " [?]" instead of deleting: a wrong guess then loses nothing.

**Conflicts are flagged too, never overwritten.** If the block changed in Notion since it was
printed, the owner's text stays and a paragraph "✍️ From the tablet: <pen version> [?]" goes
under it (at the end of the page if the block is gone). The row is Conflict.

**The database becomes a log.** Rows still record every edit with its handwriting crop, and
Undo (ADR 0012) still reverts. Undo accepts a block whose " [?]" the owner removed: clearing
the mark is not an edit that blocks undo.

`high` and `medium` keep the ADR 0012 behaviour for anyone who prefers approval.

## Consequences

The owner finds exceptions by reading pages, in Notion and on the tablet: a page that gets a
" [?]" is sent once more even when it is no longer chosen, as pages sent from the inbox aren't
(`resend_pages` in the state; amended 2026-12-24). Weekly pages are the exception (ADR 0017). The [?] is plain text, so search finds them. Clearing it is a manual edit.
