# ADR 0018: Claude's notes at the bottom of pages

Status: accepted (2026-12-24). Off until a notebook is ticked or a page asks.

## Context

The owner wants minimal, helpful notes from Claude on synced pages. Samples on real pages showed
two things: few pages earn a note, and the useful ones point to another page, catch two pages
that disagree, or answer a question of fact.

## Decisions

**At the bottom, in one marked box (owner's choice).** The owner's text stays as written. Each
note quotes the line it is about.

**In Notion, the notes exist only in the page's body.** Tasks, the weekly review and the calendar
read the saved transcript, which never holds them, and the reader that prints pages for the
tablet drops the box. Otherwise Claude's words could come back as the owner's.

**The owner says where.** A "Claude's notes" box on the notebook's row, like "Split by heading",
or a circled ? on the page. Not a circled n: handwritten, it is too close to the r that
reorganises a page and the u that undoes a clean-up. Ticking a notebook starts from there; old
pages aren't read.

**Three kinds of note, and each must check out.** Advice, summaries and commentary are ruled out
in the prompt. In code, the quoted line must be on the page, a note about another page must cite
one that was shown, and a looked-up answer must carry a citation. What fails is dropped.

**Two steps, so the web search never sees the notebook.** The first call reads the pages and has
no tools; it may hand over a question worded without private names. The second gets that question
only. This also keeps text on a page from steering a search.

**Claude sees only notebooks the owner chose:** the ticked ones and the page's own.

**The notes pass runs after clean-up and before sending.** A page waiting for clean-up waits,
since it is about to be read again. InkBridge's own edit moves the record's saved last-edited
time along, only when the owner hadn't edited the page.

**On the tablet too, when the page asks (added 2026-12-24, owner's request).** A page with the
circled ? gets the notes in its empty space as pen strokes in small type (owner's choice: it stands
apart from handwriting and saves room). Pages that get
notes because their notebook is ticked don't: rewriting a notebook the owner may be writing in
risks a sync conflict on the tablet, and drawing the mark is asking for it. The strokes carry one
constant, unusual pen pressure, by which InkBridge takes them off a page whenever it reads one,
so they never reach the transcript, the scan, a clean-up or the page's change hash. The
owner's strokes, bitmap and headings are checked to be unchanged, and Drive's copy as it was is
pinned. The letters are drawn whole by their centre lines, because the tablet redraws a stroke from
those when it is moved (their outlines alone lost parts of letters). The notes are written once; rubbed out while the ? stays, they come back.

## Consequences

One more Claude call for each new or changed page in a ticked notebook, half an hour after it was
last written on, so a page added to all day is read once. A page rewritten with the
same words gets its notes back without one. A page edited in Notion gets no new notes. A note can
still be wrong: it links what it rests on.
