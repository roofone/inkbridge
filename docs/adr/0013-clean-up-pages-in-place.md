# ADR 0013: Clean up marked pages in place, as editable strokes

Status: accepted (2026-12-17). Amends the "never modify a native notebook" rule (CLAUDE.md,
spec) for pages the owner marks.

## Context

The owner wants messy handwritten pages rewritten neatly, in their own handwriting font, and
kept as native notebook pages (not PDFs), in the same notebook at the same place, without a
second copy cluttering the tablet. The original must still be kept somewhere.

Tablet tests settled the format question:

- A page whose ink is only in the page bitmap (`MAINLAYER`, no strokes) shows, but can't be
  lassoed or erased, and the first eraser touch redraws the page from its strokes, wiping
  the bitmap-only ink. The tablet treats the bitmap as a cache of `TOTALPATH`.
- A page carrying real stroke records in `TOTALPATH` (each with a centre line and the filled
  outline the tablet draws) opens, lassos, moves, erases and syncs like handwritten ink. This
  held for strokes copied from the owner's pen and for strokes generated from a font.

## Decisions

**Opt-in, per page.** Option `clean_up` (default off). A page is cleaned when the owner draws a
circled "c" in its bottom-right corner (the transcription prompt reports it with a final
`[clean up]` line, stripped before publishing) or ticks the record's "Clean up" box in Notion.
Only pages transcribed by Claude can carry the circled-c mark; pages using the tablet's own
recognized text need the Notion box. Per-heading (split) notebooks aren't cleaned.

**What is written.** The page's transcript, laid out on the page and set in the
`handwriting_font`, thinned to centre lines and written as pen strokes (one outline per
stroke, split where it would enclose a hole). The page keeps its PAGEID, template, titles and
keywords; its old strokes and the tablet's recognized text for it are dropped. Text that
doesn't fit one page at a readable size, or that contains `[illegible]`, is not written: the
request fails with the reason on the status page.

**Keeping the layout** (`clean_layout: keep`, the default, added after the first test). A
page reflowed top to bottom loses what the owner drew. So the page's pen strokes are grouped
into word-sized clusters, and Claude, shown the page with the clusters boxed and numbered,
sorts them into lines of text (with their words), drawings, and the circled-c mark; a cluster
mixing words and an arrow gets a second look stroke by stroke. Each text line is then written
in the font where it was written: same left edge and band, its slope kept when 6 degrees or
more (else level and sitting on the nearest ruled line), the page's usual size unless written
clearly bigger or smaller, and shrunk to stay within the original width. Drawing strokes are
kept byte for byte. Safety rules on Claude's answer: a cluster it leaves out stays as drawn,
and only a mark in the bottom-right corner may be removed. A reply that can't be read fails
the request (nothing is written). `clean_layout: reflow`, or no `anthropic_api_key`, writes
the transcript top to bottom as before.

**Tidying** (`clean_layout: tidy`, the default; `keep` skips it), asked for after the second
test. Level lines starting within 30 px start together; a level line landing on a ruled line
another overlapping line already uses moves to the next one; blocks (lines plus the arrows
beside them) move up by whole ruled lines onto consecutive ruled lines (no blank lines; asked for after
the third test), starting on the second writing line unless the page was written from the
first; text lines Claude marks as having a drawn checkbox move,
with their box, under an "Actions" heading on the last ruled lines (left in place if they
don't fit). Spelling follows the transcript, since the words are redrawn from it. Level lines starting
within 160 px right of the template's vertical margin line start 28 px right of it, and no
line runs past the page edge (it shrinks). Claude also reports each line's turn (0 level,
90 running down, -90 running up); turned lines aren't split into rows and their angle is
the ink's long axis taken in that direction. On ruled pages, strokes in different rows don't
group together.

**Safeguards.**

1. Drive: the OAuth sign-in asks for the full `drive` scope only while `clean_up` is on
   (`drive.file` can't write the tablet's files). The service account stays read-only.
2. Freshness: a notebook is rewritten only if its Drive md5 is the version InkBridge last
   synced (so the transcript matches the page) and it hasn't changed for
   `clean_quiet_minutes` (default 10), and again only if the md5 is unchanged right before the
   upload. A change at any point means "wait and retry next poll".
3. The original first: before any write, the page (a one-page copy of the notebook with its
   titles and keywords, zipped) and the page scan are added to the record's "Original" files
   column in Notion. No archive, no rewrite. (Until 0.17.2 the whole notebook was kept; a
   growing notebook passed Notion's 5 MiB free-plan upload limit and blocked clean-up.)
4. Nothing else moves: the rewritten file is parsed back and must have the same pages in the
   same order, the same notebook ID, and every other page's strokes, layers and recognition
   data byte-for-byte unchanged. Pages with ink on extra layers, text boxes, or landscape
   pages are refused.
5. The sync itself still never writes: only the clean-up pass does, and only for marked pages.

**After a rewrite** the next sync sees the page changed, transcribes it again and updates the
record (body and image now show the clean page; the scan of the original stays in
"Original").

## Consequences

The rule becomes: InkBridge never modifies a native notebook, except pages the owner marks
for clean-up with `clean_up` on. Restoring a page means downloading the zip from "Original"
and putting the .note back on Drive. The stroke format is undocumented by Ratta; it was read
from the owner's files and cross-checked with community notes
(github.com/philips/supernote-typescript, plans/vector-format-spec.md). If a firmware update changes
the format, the tablet may not accept new strokes; test on a scratch notebook after updates.

**Keeping the original page** (`clean_keep_original`, added for testing). Instead of
replacing the marked page, the clean ink goes on a new page inserted right after it: a copy
of the marked page's metadata and template under a new PAGEID. Titles, keywords and links on
later pages shift one page with their pages. The same check runs before upload: every
original page byte-for-byte unchanged and in order, the new page only after its original,
titles/keywords/links still on the same PAGEIDs. The original's Ⓒ stays, but its request is
done for that page version, so it isn't cleaned twice. `clean_notebooks` limits the pass to
named notebooks; other requests fail with a note so a later mark can retry.

**Polish after the first tablet test** (0.14.1). The "Actions" heading is drawn with a pen
1.8× the text's width. Checkboxes on action lines are redrawn as squares (0.55× the usual
text size) on one right edge, sitting on the line's base; boxes on turned lines stay as
written. A line is only written turned when it is long enough for its slope to mean
something (3× as long as tall) or Claude says it is turned. Flat strokes under a level line's words (covering most of them, within 1.5
body heights below) are its underline and are redrawn straight under the new words. Lines are
capped at 1.3× the usual size; lines whose words would overlap are redrawn smaller (0.88× per
step); a line that would leave the page is moved back on. Gap closing moves level lines only.

**Undo** (0.15.0). Triggers: a circled u bottom-right (the transcriber ends with
`[undo clean up]`) or the record's "Undo clean-up" box. InkBridge records each clean-up
(`cleaned` table: the clean page's key, the marked page's key, mode added|replaced, archive
name). Undo on the clean page, or on the original when a page was added: an added page is
removed (`rewrite.remove_page`: titles/keywords/links on it go, later ones move up, every
other page checked byte for byte); a replaced page gets its layers, strokes and recognition
back from the archived notebook named in the record (`rewrite.restore_page`, template must
match). Before writing, the notebook as it is now is archived on the marked page's record
(`... undo.zip`), and the same quiet/md5 checks run as for clean-up. The circled c or r
that asked for the clean-up is taken off the page (0.30.2, `adapters/supernote/corner_mark.py`):
the tablet plugin draws a new one on exactly the same spot, and the page would look unchanged.
The plugin's mark is known by its place and shape; a hand-drawn one only goes when it is the
corner's one circle with something in it. A mark left on asks for nothing, even when the page is
edited, and a clean-up it queued is dropped: rub it out, sync, and draw it again, or tick
"Clean up", to clean again. A redo keeps the mark, which has to ask again.

**Restructure** (0.16.0). A circled r bottom-right (the transcriber ends with
`[restructure]`) or the record's "Restructure" box queues the page with style `restructure`
in the `cleanups` table. Instead of the layout pass, one text-only Claude call reorganises
the transcript (title, grouped headings, then Decisions / Actions / Open questions; told to
drop and invent nothing, and to fit the page's ruled lines) and the result is written one
line per ruled line (`handstrokes.layout_ruled`), from the margin line; a page with no rules,
or text that won't fit them, is written top to bottom instead. Everything else (archive,
quiet/md5 checks, `clean_keep_original`, `clean_notebooks`, undo) is the same. Unsure words
carry " (?)" from the transcriber and are written onto the page as they are.


**Titles, keywords and line spacing** (0.17.0). The tablet's titles (table of contents) and
keywords on a cleaned page are kept: on a tidied page each moves onto the redrawn line its
original ink was on (title bitmap cut from the new ink); a restructured page's `#`/`##`
headings become titles (level 1/2) and Claude's "Keywords:" line becomes tablet keywords,
alongside the page's own. Rewrite checks allow titles and keywords to change only on the
rewritten or added page; links never. `clean_line_rules: 2` treats every other ruled line as
the writing lines. A line whose ink has clearly more inked columns than its text needs (at the
page's own letters-per-column rate) is kept as written: the reading left words out. A re-clean
while the clean-up is live keeps the first archived original and, with `clean_keep_original`,
rewrites the existing clean copy.

## Amendment (2026-12-24): unsure words are marked on the clean page

A clean page shows " [?]" after each word the transcriber was unsure of; it used to leave the
marks to the record's "Check words" column. `models.keep_unsure` holds Claude's rewrite to the
transcript's own marks: none on other words, none lost while the word stands. The next sync reads
the marks back as the same marks, so rubbing one out clears it in Notion. Pages that aren't
marked for clean-up are never written on, so they show no marks.
