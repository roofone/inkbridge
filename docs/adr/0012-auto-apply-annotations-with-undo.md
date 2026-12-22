# ADR 0012: Auto-apply confident annotations, with undo

Status: accepted (2026-12-09). Amends ADR 0008. Amended by ADR 0015 (review by exception, [?] on the page).

## Context

ADR 0008 made every pen mark a proposal the owner had to approve. In use, most marks are
clear (a struck word with its replacement, a tick), and approving each one is busywork. Rows
already reviewed also stayed in the one view, mixed with the ones still waiting. The owner
asked for edits to apply on their own, with a way to revert or correct one as the exception.

## Decisions

**Auto-apply above a confidence level.** Claude already rates each proposal high, medium or
low. The `auto_apply` option (`high` by default, `medium`, `off`) applies a fresh proposal at
or above that level as soon as it is read. Never auto-applied: margin notes (comments, not
edits) and any text with `[illegible]`. The conflict rule is unchanged: a block edited in
Notion since it was printed is left alone and the row becomes Conflict.

**Every change keeps its undo.** Before changing a block, InkBridge stores how to put it back
(state DB `proposals.undo`): the original rich text, the previous checkbox state, the id of a
deleted block (restored with `in_trash: false`), or the id of an added paragraph. Status Undo
reverts it, but only if the block still reads as InkBridge left it, so a later hand edit is
never overwritten. A failed undo keeps the row Applied with the reason in Result.

**Correct = undo + apply.** Apply on an applied row whose Proposed text changed reverts the
change and applies the new text against the printed block. That reuses the conflict checks
and keeps formatting outside the changed words. Only text changes take a correction.

**Rows stay; tabs hide them.** Rows are history and the place to undo from, so they aren't
deleted. InkBridge adds a "To review" tab (New, Conflict, Failed) and a "Done" tab (the rest,
newest first) through the Notion views API, once per name.

## Consequences

The CLAUDE.md rule "annotations are proposals" becomes "annotations are logged and
reversible". Edits applied before this release have no undo record; Undo on them says so and
points to the page's history. Notion's page history remains the fallback for anything else.
