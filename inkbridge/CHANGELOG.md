# Changelog

## 0.30.2

- Clean up and Restructure work again on a page after an undo. The undo now takes the old
  circled c or r off the page; before, a new one drawn by the tablet button landed exactly on it
  and wasn't noticed.
- A checkbox line that Restructure splits in two ("Call Sam — before lunch") keeps its one task.
  It used to get a second one in Tasks and Todoist.

## 0.30.1

- Claude's notes on the tablet stay readable when you move them with the lasso. Letters such as d, p
  and k lost parts. To replace a damaged note, rub it out and leave the circled ?: it is written
  again after the next sync.

## 0.30.0

- Claude's notes on the tablet too: a page with the circled ? gets them in its empty space, in
  small type that stands apart from your handwriting, under a "Claude's notes" heading. Pages that already asked get theirs
  after the update. They are ordinary ink you can move or rub out, and InkBridge leaves them out
  when it reads the page. No room on the page: they stay in Notion. Needs Clean-up on, with
  full Drive access. Notebooks you ticked keep their notes in Notion only, so InkBridge
  doesn't write to a notebook you may be writing in.

## 0.29.0

- The weekly review is now a notebook of its own in the Note folder, "Weekly review <date>",
  instead of a PDF in Document/InkBridge. Ticks, corrections and new actions work as before, and
  a page you add to it syncs like any note. Needs `send_to_notebooks` and full Drive access;
  without them it stays a PDF. The latest review moves over at the next check. Its PDF goes to
  the Drive trash, unless you wrote on it.

## 0.28.2

Fixes from a review of the whole app.

Clean up, Restructure and undo:
- A page whose Clean up or Restructure box you ticked updates in Notion again afterwards. The tick
  counted as your edit, so InkBridge left the record alone from then on.
- A request that can't be done is unticked, with the reason in the log. It used to be tried, and
  paid for, at every check.
- When Claude or Notion is busy, the request waits and is tried again less and less often.
- New handwriting on a record you edited in Notion is read before the page is rewritten. Clean up
  could write the older text over it.
- A reply from Claude that is cut short never replaces a page, and a garbled one is asked for again.
- Undo works after a page moves to another notebook, and puts stars back.
- Clean up works again in a notebook that is no longer split by heading.

Notion and tasks:
- A checkbox that is read a little differently after a change keeps its Tasks row and Todoist task,
  instead of getting a second one.
- An update that fails partway is finished at the next check, not mistaken for your edit.
- Deleting a Tasks row no longer stops the rest of its page. "Check words" can be any length.
- Pen edits aren't made twice when Notion fails partway through.

Files and the app:
- Copies the tablet makes when a sync conflicts (`_CONFLICT_` in the name) aren't synced as a second
  notebook. They are listed on the status page data as `conflict_copies`.
- A notebook deleted or replaced on Drive stops being reported as failing.
- A long check no longer looks like a hang, which made Home Assistant restart the app. Two checks
  never run at once, and an unexpected error no longer stops the checks.
- The log leaves out web requests, some of which held private links. Old history is dropped.

## 0.28.1

- Clean up works on pages with an underlined line. It used to stop with an error, and tried the
  page again at every check. An unexpected error now fails that page alone, once, with a note.

## 0.28.0

- Clean up and Restructure write " [?]" after the words Claude wasn't sure of, as in Notion.
  Before, clean pages left the marks out. Rub one out on the tablet and it goes from Notion with
  the next sync. A line kept in your own writing gets no mark. Pages cleaned earlier don't change.

## 0.27.2

- Clean up works on pages with ink written while a toolbar or menu was open on the tablet. It
  used to refuse them ("ink in a form InkBridge can't read yet").

## 0.27.1

- Claude's notes: a question of public fact is looked up on the web wherever it stands, also in
  the middle of work notes. Questions only you or your colleagues can answer still get nothing.
- Development: `POST /replay` with style "notes" can try another prompt (`prompt`).

## 0.27.0

- Claude's notes: tick the new "Claude's notes" box on a notebook's row in Notebooks, and Claude
  adds a few short notes at the bottom of its new and changed pages in Notion: another page of
  yours that answers a line, two that disagree, or a looked-up fact with its source. Most pages
  get none. For a single page, draw a ? with a circle around it in the bottom-right corner. Off
  until you do either. The notes aren't sent to the tablet and don't reach Tasks, the weekly
  review or the calendar.
- Writing you crossed out shows struck through in Notion instead of as normal text, and stays
  out of Tasks, Decisions, Open questions, Follow-ups and Highlights. Crossing out a checkbox
  line that already has a Tasks row closes it. A restructured page leaves crossed-out writing
  out. Pages already in Notion change the next time you write on them.
- Development: `POST /replay` with style "transcript" reads a record's scan again, and with style
  "notes" shows the notes a record would get. Neither changes the record.

## 0.26.0

- Configuration tab: every setting has a plain name and a one-line explanation, and settings are
  in order by feature. The 14 advanced ones are at the end, hidden behind "Show unused optional
  configuration options" unless you have set them. No setting was renamed, so saved values and
  keys carry over.
- `/status` lists which advanced settings are saved (`advanced_options`, names only).

## 0.25.0

- Todoist: tasks are sorted by notebook. They go to one project (`todoist_project`, now
  "InkBridge" when empty; "Inbox" still means the Inbox), each in a section named after the
  notebook it was written in. Turn the sections off with `todoist_sections`.
- `POST /todoist?backlog=true` adds open tasks written before the token was set, once.

## 0.24.0

- Weekly review page (option `weekly_day`, off by default; `weekly_hour`). Once a week,
  InkBridge gathers every open action, question and follow-up, plus the last seven days'
  decisions and the week's calendar (with `calendar_id` set), by notebook, on a page under "Weekly reviews" in Notion and sends it to the
  tablet as a PDF. Ticking or crossing out a line closes the original; corrected wording of
  an action renames its task; writing on the blank lines makes new tasks.
- New "Leave out of weekly review" box in the Notebooks database.
- Sent PDFs: an empty checkbox prints as a line to write on, and a heading no longer sits
  alone at the foot of a page above a checkbox list.

## 0.23.0

- Appointments you write in a notebook ("Dentist Jan 5, 2pm") become Google Calendar events
  that link back to the page. Off until you set the new `calendar_id` option and share that
  calendar with the service account (docs/DEPLOYMENT.md, section 11). Page dates, due dates and
  repeating events are left out; unsure readings get " [?]" after the title. Correcting the
  time on the page moves the event. Nothing is ever deleted.

## 0.21.3

- Pages with no heading are named from their first line instead of "<notebook> p<N>". Pages
  already in Notion are renamed once, on the first check after the update, unless you edited
  them there. Blank pages keep the notebook name and page number.

## 0.21.2

- `POST /redo` also retries a page whose clean-up failed (say, one word read as
  `[illegible]`), reading the page afresh first.

## 0.21.1

- Clean-up: a page that was cleaned badly can be cleaned again with the current version, with
  no new mark on the tablet. `POST /redo` with `{"record": "<Notion page id>", "page": <page
  number>}` puts the archived original back on the next pass, and the pass after that cleans
  it again from its own mark. Works for pages kept on a split notebook's section record.

## 0.21.0

- Pen edits on sent pages: review by exception. Every edit now goes on the page (new
  `auto_apply` level `all`, the default). Edits Claude wasn't sure of are marked " [?]" after
  the changed words; an unsure strike-through crosses the text out instead of deleting it.
  Margin notes are added under their line. If you changed the block in Notion since it was
  printed, your text stays and the pen's version goes under it as "✍️ From the tablet: … [?]".
  Proposed edits becomes a log; Undo still works there.

## 0.20.4

- Restructure: when the transcriber saw no sketch on the page, two small drawings beside a
  word (hooks, dashes, underlines) no longer count as a pair of arrows to keep as drawn.
  They took the page's first lines with them: kept as raw ink at the foot, and left out of
  the notes.

## 0.20.3

- Restructure: words with big arrows or a slanted underline are rewritten in the font, not
  kept as a sketch, unless the transcriber saw a sketch there. They were left as the
  original ink at the foot of the page, and written out in the notes as well.
- Development replay takes `"archive": "p14 "` to pick one page of a record that holds
  several (a split notebook's heading).

## 0.20.2

- Clean-up works in notebooks split by heading: a circled c, r or u on a page is queued like
  any other page, and its original is archived on the record of the heading it sits under.
  Ticking a box on a heading's record (which can span pages) asks for a page mark instead.
- Pages of split notebooks read in the last two days are read once more, so a mark drawn
  before this version is found.

## 0.20.1

- Filing into notebooks: name the notebook on the page itself with a line near the top,
  `Notebook: Work` (`Notebook: PDF` keeps it a PDF). It comes before Claude's pick; a name
  no notebook has falls back to Claude, then a PDF.

## 0.20.0

- Filing into notebooks: once a page is filed, its earlier PDFs in Document/InkBridge go to
  the Drive trash. PDFs you've written on (with a `.mark`) stay.
- New option `send_clear_inbox` (on by default): once a page is on the tablet, its link line
  in the Send to Supernote inbox is deleted (the page itself stays). Edits after that stay
  in Notion until the page is linked again.

## 0.19.17

- Meeting notes: an asterisk in the left margin marks a decision (easier to draw than a
  diamond, which still works). Clean pages draw a decision with an asterisk.

## 0.19.16

- Restructure: a title highlight or keyword box over a word inside a line is placed with the
  handwriting font's own letter widths, so it lines up with the word.

## 0.19.15

- Restructure: a heading word left in its sentence gets its tablet title there even when the
  page title reads a bit like it; kept sketches without written words no longer come back as
  "Sketch: ..." text lines.

## 0.19.14

- Restructure leaves a word marked as a heading mid-sentence in its sentence, where it was
  written, unless it heads a section; its tablet title (and highlight) goes over the word
  there.

## 0.19.13

- Restructure: a pair of small drawings is a sketch when it fans out from a written word on its
  left (two arrows from "Topic"), not by its own placement; list marks down the left of the
  page still aren't.
- Restructure checks that every point of the notes made it in, and asks Claude once more,
  naming the left-out points, when one didn't.

## 0.19.12

- Restructure: hooks, bullets and circled numbers that start written lines are no longer
  taken for a pair of small drawings (a whole page of list notes was kept as raw ink).
- Restructure keeps as many sketches as fit, smallest first, instead of none when all of
  them together leave too little room.

## 0.19.11

- A word the transcriber is unsure of is now marked " [?]" instead of " (?)" (older " (?)"
  marks still count for the "Check words" column and are still left off clean pages).

## 0.19.10

- Transcription: the sub-item rule covers only a line starting with "↳" (the wider "indented
  line" rule made the page title go missing or move).

## 0.19.9

- Transcription: a hooked arrow ("↳") or an indented line is written as a sub-item of the line
  above, not as a follow-up arrow.

## 0.19.8

- Restructure: an item moved under Actions, Decisions or Open questions keeps its sub-bullets
  (a "↳" line written under an action stays under it).

## 0.19.7

- Restructure: actions keep the writer's words, with an owner or due date only when the notes
  give one (no "?:" placeholder, no added verb); one TL;DR line on every page with three or
  more points, and no separate summary line; "(misspelled)" works like "(sp)".

## 0.19.6

- Restructure keeps two small drawings side by side (a pair of arrows) as a sketch, with the
  words around them, even when the transcriber didn't call them one.

## 0.19.5

- Restructure also keeps a small sketch whose arrow Claude reads as part of the word it points
  to; the clean-up log lists what it read as sketches.

## 0.19.4

- Restructure keeps small sketches too (two short arrows, say) when the transcriber saw a
  sketch there; before, only drawings two ruled lines tall were kept and the rest became text.

## 0.19.3

- Restructure: a stroke that links two sketches (a line from one circled word to another)
  is kept, and the sketches it links stay together as drawn.

## 0.19.2

- Clean pages no longer show " (?)" after unsure words; those words stay listed in the
  record's "Check words" column (now also refreshed when a clean-up is redone).
- Restructure keeps each sketch exactly as drawn, its words included, and keeps the small
  strokes inside it (such as a line linking two circled words).

## 0.19.1

- Ticking "Clean up" or "Restructure" again on a page that was already cleaned redoes it: the
  page is read afresh first (so transcriber improvements apply), and its existing clean copy
  is rewritten in place. The box is now also unticked when only the first original is kept.

## 0.19.0

- New option `send_to_notebooks` (off by default): a page sent to the Supernote goes inside a
  matching notebook, as new pages at its end with the printed page as their background,
  instead of a PDF. Choose the notebook in the new "Supernote notebook" column, or let Claude
  pick one that clearly fits; otherwise it is still a PDF. Marks on filed pages become
  proposed edits. Needs Drive connected with full access. See ADR 0014.

## 0.18.3

- Restructure: a title that wraps onto a second row gets its date once, on the first row.
- Restructure: the writer's own star (a tablet star) and drawings under two ruled lines tall
  aren't kept as sketches; the notes already have the star.

## 0.18.2

- Fix: a page holding a stroke record of a kind InkBridge can't read made a restructure
  fail (0.17.12 reads the ink to keep sketches). Restructure now skips that record; a layout
  clean-up stops with a clear message instead of an error, so no ink is lost.

## 0.18.1

- Replay: `post_to` puts the result (picture, transcript, details) on a scratch Notion page
  instead of in the reply.

## 0.18.0

- New development option `dev_replay` (off by default): `POST /replay` re-runs a record's
  clean-up or restructure on its archived original, in memory, and returns the clean page's
  picture, transcript, tablet titles, keywords and stars. Nothing is written to the notebook,
  the record or the sync state.

## 0.17.12

- Restructure keeps sketches: arrows, shapes and circled, linked words stay drawn (their
  words in the font), moved under the restructured notes, instead of becoming text.
- A marked heading is only the words inside its box; the rest of that line stays ordinary
  text, so only those words are highlighted.
- A tablet keyword on a restructured page points at its word on the page, not the corner.

## 0.17.11

- Restructure: a keyword Claude suggests isn't added when the page already has it in another
  form ("arrow" beside the tablet's "arrows").

## 0.17.10

- Restructure: only the headings the writer marked on the tablet come back as tablet
  headings (matched by their text, spelling fixes allowed). Section labels the restructure
  adds ("Decisions", "Actions") and unmarked title lines stay plain writing.
- Redrawn tablet headings are highlighted in the page the way the tablet does it (the box
  shaded and the writing in contrast, from the heading's own style).

## 0.17.9

- Restructure: a writer's "(sp)" after a word means "check the spelling": the word is
  corrected and the "(sp)" dropped. No new "(?)" marks on reworded actions. A "→" line stays
  a follow-up instead of becoming a decision.

## 0.17.8

- Clean-up: a keyword whose page the file no longer records (page 0 and no page in its index
  key) is treated as on no page and left as it is, instead of counting as the last page,
  which made every clean-up that adds a page fail with "keywords changed".

## 0.17.7

- Keywords the tablet saves with page 0 (it keeps the real page only in the file's index)
  are now read on their page. Before, they showed in no Notion record, and a clean-up
  refused to run ("keywords changed") because they would have moved to the last page.

## 0.17.6

- Clean-up: when the titles/keywords safety check fails, the app log lists each title or
  keyword before and after the rewrite (page, box, stored fields; not the words), to find
  why one went missing.

## 0.17.5

- Clean-up: when the safety check refuses a rewrite because titles or keywords would change,
  the message says which ones (page and text), e.g. "keywords changed: p30 'Abacus' missing".

## 0.17.4

- Clean-up: a keyword the tablet stored without its text (no recognized word yet) is kept
  when the notebook is rewritten. Before, it was dropped, and the safety check stopped the
  clean-up with "keywords changed".

## 0.17.3

- Clean-up: tablet headings added to a clean page now show their words in the tablet's
  heading list (the picture is stored at the size of the heading's box, as the tablet does)
  and keep their level (TITLESTYLE).
- Clean-up: a tablet star moved onto the redrawn star lands in the right place (FIVESTAR is
  in the tablet's pen space, not pixels). The drawn ⭐ is about as tall as a capital letter.
- Transcriber: a heading marked on the tablet stays where it is written instead of moving to
  the top (split notebooks still start each record with it).
- Restructure: fixes spelling in headings too; a heading written mid-page stays there; at most
  two keywords, singular, about what the page is about (or none).

## 0.17.2

- Clean-up: the original kept in Notion's "Original" column is now just the marked page (with
  its titles and keywords), not the whole notebook. A big notebook made the archive pass
  Notion's 5 MiB upload limit (free plan), and then no page of it could be cleaned. Undo works
  from these one-page archives and from older whole-notebook ones.
- Clean-up: a page that can't be cleaned is logged with its reason.

## 0.17.1

- Restructure: the date stays at the right end of the title's row, written as in the notes,
  however Claude sets it off ("| 12/17/26", "- 12/17/26", "(12/17/26)"). No blank line right
  under a section heading.
- Restructure: the tablet's own stars (a hand-drawn ⭐ the tablet recognises) move onto the
  redrawn star, so the page stays starred where the star now is.
- Transcriber: knows today's date, so a year that reads one off (a 6 read as a 5) is read as
  this year.

## 0.17.0

- Clean-up: a line whose reading left words out (its ink holds clearly more letters than the
  text) stays in the writer's own hand instead of losing them, and a list number the
  transcript has ("2. ...") is put back on its line.
- New option `clean_line_rules` (1 or 2): with 2, tidy and restructured lines each take two
  ruled lines, in bigger writing.
- New "Check words" column on Synced pages: the words the transcriber marked "(?)".
- Cleaning a page again keeps the first archived original (no new copy each time), and with
  `clean_keep_original` rewrites the existing clean copy instead of adding another.
- Tablet titles and keywords follow the page: on a tidied page they move onto the redrawn
  line; an in-place undo brings the page's own back. A restructured page's headings become
  tablet titles (in the table of contents) and Claude adds one to three keywords.
- Restructure: picks a structure for the kind of page (meeting, brainstorm, lecture, to-do),
  a bold TL;DR line under the title, actions as "Owner: verb + task (due)" with "?" for what
  the notes don't say, repeated points written once, a closing summary line, starred lines
  keep a drawn star.
- Small dots (the top dot of ":" and ";", the dots of "!" and "?") are no longer lost when the
  font's letters are turned into pen strokes.

## 0.16.2

- Clean pages draw checkboxes as squares (ticked when done), "->" as the font's own arrow,
  and ↳ as a hooked arrow, instead of the typed characters.
- Tidy clean-up writes every line at one size, small enough to sit between two ruled lines,
  with each line's words resting on a rule. Lines are no longer shrunk because a descender
  touches the line below.
- Tidy: a sentence carried on down the page, each line starting further right, starts every
  line at the first line's left edge, on the next rule down. Under a numbered or bulleted
  line it starts under the text, not the number.
- Undo sticks: after an undo, the page's old circled c no longer cleans it again when the page
  is edited (rub the c out and draw it again, or tick "Clean up", to clean again). A clean-up
  queued before the undo ran is dropped.
- Clean-up keeps written list numbers ("1.", "2)"): Claude was told to leave out list marks
  and dropped them; proofreading can no longer drop them either.
- Clean-up: a descender (g, p) touching the line below no longer pulls that line's words
  into its own line; words are shared out by word groups when they match the text.
- Restructure: no filler headings ("Other", "Numbered points"), the writer's own opening
  words kept as the title, ↳ lines kept as sub-points, and side notes never joined to a
  sentence. The transcriber keeps a sentence whole when a side note sits beside it.

## 0.16.1

- Clean-up: a dot (the i's dot, a full stop) no longer counts as a line of its own. Before,
  it could take the first word of a line and swap words around.
- Clean-up: a line written word by word down the page is kept as one line, and in tidy mode
  a line that only drifted up or down is written level (Claude is told to give an angle only
  for writing turned on purpose). Turned writing still keeps its turn.
- Restructured pages read more easily: headings in a heavier pen with a free ruled line
  above them, wrapped list items indented past their bullet, one point per line (Claude is
  told not to join points with semicolons, to keep the writer's own structure and numbering,
  and to shorten wording rather than merge points to fit the page).

## 0.16.0

- Restructured clean-up: draw a circled r in the bottom-right corner (or tick the record's
  new "Restructure" box in Notion) and the page is rewritten as tidy notes instead of
  keeping its layout: a title, the points grouped under headings, then Decisions, Actions
  and Open questions. Claude only reorganises the page's own transcript; nothing is dropped
  or added. Written in the handwriting font, one line per ruled line of the page's
  template (Claude is asked to fit the page's lines). Same safeguards as clean-up.
- Words the transcription isn't sure of get " (?)" after them, in Notion and on clean pages.
  `[illegible]` is now kept for words with no reasonable guess.
- Circled numbers (① ② ③) are written as a number in a circle; the handwriting font has no
  glyph for them, so they used to vanish from clean pages.

## 0.15.0

- Undo a clean-up: draw a circled u in the bottom-right corner of the clean page, or tick
  the record's new "Undo clean-up" box in Notion. A clean page InkBridge added after the
  original is taken out again; a page cleaned in place gets its ink back from the archived
  original. The notebook as it is just before the undo (with anything written since) is
  archived in the original page's "Original" column first. Same freshness checks as
  clean-up, and `clean_notebooks` applies. The status page counts undos.

## 0.14.1

- Clean-up: the "Actions" heading is written bold; checkboxes are redrawn as clean squares,
  all the same size, lined up and sitting on their line.
- A short word written level stays level (one short word gives no reliable slope; only
  Claude's own reading turns it).
- Letters that run on into an underline are rewritten as text instead of kept as a drawing.
- Underlines are redrawn straight under the new words, at their width, instead of staying
  where they were drawn.
- List marks (dashes, bullets, circled numbers) before words are kept as drawn.
- A line written bigger is drawn at most 1.3× the usual size; lines whose new words would
  overlap are drawn smaller until they clear; nothing runs off the page.
- Closing gaps ignores sideways writing, so a sideways note no longer holds the page still.
- Proofreading that only changes capitals is ignored.
- Transcripts keep the writer's own (circled) numbers in page order and add no punctuation;
  words written apart stay separate lines.

## 0.14.0

- Clean-up keeps the page's layout (new option `clean_layout`, default `tidy`): each line is
  redrawn in your font where you wrote it, at its angle when it is turned, at an even size
  and sitting on the ruled lines; arrows, lines, boxes and sketches stay exactly as drawn,
  and the circled c is removed. Claude reads which strokes are text and which are drawings
  (needs `anthropic_api_key`).
- `tidy` also tidies the page: lines that start nearly together start together, two lines on
  one ruled line are spread out, blank lines close, so the text sits on consecutive ruled
  lines (it moves up by whole ruled lines, with its arrows), and lines with a drawn checkbox move to an "Actions" heading at the foot
  of the page with their boxes. `keep` skips the tidying; `reflow` keeps the old
  top-to-bottom rewrite.
- Spelling and slips of the pen are fixed line by line before redrawing (a short extra
  Claude call). Lines that start a little right of the page's margin line start just right of it; a line
  never runs off the page; sideways writing (Claude reports how far each line is turned)
  stays sideways, one line per column; a line never pulls in the line below through a
  descender, and no ink is ever dropped when a line is split.
- New option `clean_keep_original` (off by default): the marked page stays as you wrote it
  and the clean page is added right after it, on the same template. Titles, keywords and
  links on later pages move with their pages.
- New option `clean_notebooks`: clean only these notebooks (names without `.note`); marks in
  any other notebook are ignored and reported. Empty cleans every notebook.
- Page previews now leave the inside of drawn boxes and loops white.

## 0.13.0

- Clean-up (off by default; new options `clean_up` and `clean_quiet_minutes`): draw a small
  circled **c** in the bottom-right corner of a page, or tick **Clean up** on its record in
  Notion, and InkBridge rewrites that page in your handwriting font, in place in the same
  notebook, as real pen strokes you can lasso, move and erase. Needs `handwriting_font` and
  Google Drive connected again with full access (open the status page's Drive link).
- Before rewriting, InkBridge keeps the notebook as it was (zipped) and the page scan in the
  record's new **Original** column. It waits until the notebook has been unchanged for
  `clean_quiet_minutes` (default 10) and checks again just before uploading. Pages with
  `[illegible]` text, more text than fits one page, extra layers, text boxes or landscape
  orientation are not rewritten; the status page says why.

## 0.12.0

- PDFs sent to the Supernote can be set in your handwriting font. New options: `handwriting`
  (on/off, default off) and `handwriting_font` (a Google Drive link or file ID of the font,
  in a folder InkBridge's service account can read). Body text and headings use the font,
  sized to match the typed text; characters it lacks fall back to the typed font. Turning
  it on doesn't resend pages: each page picks it up the next time it changes. A new font
  file is picked up within 10 minutes; if it can't be read, PDFs use typed text.

## 0.11.2

- Handwriting font: optional sheets 3–4 take two more copies of each lowercase letter and
  digit. The font swaps between the copies along a word, so repeated letters vary.
- Handwriting font: tighter letter spacing, plus automatic kerning of every letter pair (sets
  the closest ink of each pair to the same gap).
- Handwriting font: `font-build --neat` (default 0.85) evens out letter heights, overly wide
  letters and baselines, drops stray pen taps, and adds a little weight, as if written more
  carefully; `--neat 0` keeps it as written. Punctuation keeps clear space when kerned.
- Handwriting font: `font-build --make-variants` fills empty #2/#3 boxes with slightly varied
  copies of each letter (a small warp, lean and size change), so sheets 3–4 are optional.
  Strokes that run past a box (long descenders, wide letters) are kept. Nothing changes in
  the running app.

## 0.11.1

- New commands to make a font from your handwriting: `inkbridge font-sheet` writes tablet
  templates with one box per character, and `inkbridge font-build` turns a notebook written
  on them into an OpenType font. Run on a computer; nothing changes in the running app.

## 0.11.0

- Meeting notes: items marked in the left margin with ◆ (decision), ? (open question) or →
  (follow-up or person) are listed in new Decisions, Open questions and Follow-ups columns on
  the page's record. A □ in the margin is an action: a checkbox and a Tasks row, as before.
  Such pages also get Actions / Decisions / Open questions / Follow-ups sections at the top of
  the transcript (only sections with items); the items stay in place below too. Applies to
  pages transcribed from now on.

## 0.10.0

- Pen edits Claude is sure of are applied right away (row Status "Auto-applied"). New option
  `auto_apply`: `high` (default), `medium`, or `off` to review everything. Margin notes and
  `[illegible]` text always wait for review.
- Undo: set an applied row's Status to Undo to put the block back. To correct an applied
  edit, fix its Proposed text and set Status to Apply again.
- Proposed edits gets two tabs: "To review" (open rows only) and "Done" (newest first).

## 0.9.0

- A page moved to another notebook on the tablet keeps its Notion record: it moves to the new
  notebook (page number, notebook link and columns updated) instead of being published twice.
  No new transcription.
- A page deleted on the tablet, or a notebook deleted from Drive, has its record moved to
  Notion's trash (restorable for 30 days). Records edited in Notion are kept.
- The Page column now follows pages when a notebook's pages are renumbered.
- First start after updating re-reads every notebook once (no transcription) to catch moves and
  deletions that happened before this version.

## 0.8.1

- Send to Supernote: a page linked from the inbox that the Notion integration can't read is
  skipped with a clear message (share it via ••• → Connections). Other inbox pages still send.

## 0.8.0

- Installs from the GitHub repository and updates from Home Assistant's own updater. No more
  Terminal `git pull` and Rebuild.
- A new install can import sync state and the Drive sign-in from `import/` in its config folder
  (one-time move from the local app).

## 0.7.0

- Reads the "Writing preferences" page in Notion before transcribing (option `preferences`).

## 0.6.0

- Sends checkbox tasks to Todoist, with completion both ways (option `todoist_token`).
