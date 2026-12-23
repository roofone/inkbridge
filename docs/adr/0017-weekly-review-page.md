# ADR 0017: A weekly review page whose pen marks close the originals

Status: accepted (2026-12-23)

## Context

Actions, decisions, questions and follow-ups are spread over many pages. The owner wants them on
one page on the tablet each week, to mark up by pen, with the marks reaching the originals.

## Decisions

**It is an ordinary Notion page, sent and read like any other.** The PDF, the pen reading, the
log and Undo (ADR 0007, 0008, 0012, 0015) need no second path. It is sent once and always as a
PDF: marks coming back edit the page, and re-sending it for that would only add copies.

**Changes are found by comparing the page with how it last read.** Each line's block ID is
stored with what it stands for. That covers pen marks, ticks made in Notion and Undo with one
rule, and an item closed elsewhere isn't reopened by an old page.

**A pen strike closes; a deletion by hand doesn't.** A strike deletes the block, so it is told
apart by its row in the proposals table. Tidying up the weekly page in Notion must not close
anyone's work.

**Questions and follow-ups close in two places.** They are lines in a text column, not rows. The
line gets "✓ " in Notion; the closed state is also kept locally, because the column is rewritten
when the page is read again. InkBridge's own edit moves the record's last-edited time along
only if the owner hadn't edited it, so conflict detection still works.

**Blank checkboxes are where new actions go.** Writing on one fills the to-do, which becomes a
Tasks row. A paragraph the pen reader puts in that section counts as well.

**Notebooks opt out in Notion**, with a box on their Notebooks row, like "Split by heading".

## Consequences

An old arrow read as a follow-up shows up until it is ticked or its notebook is left out.
Actions with the same words in the same notebook print once and close together.
