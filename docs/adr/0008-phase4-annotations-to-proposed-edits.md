# ADR 0008: Phase 4, pen marks on sent PDFs become proposed Notion edits

Status: accepted (2026-11-28). Built and checked against Notion and Claude with a simulated
annotation layer; the real `.mark` file from the A5 X2 Manta is not yet verified.
Amended by ADR 0012: confident edits now apply without approval, and every change can be undone.

## Context

Spec requirement NT-08: return annotations as proposed edits, never as direct edits. Rules:
never modify native notebooks, propose rather than overwrite on conflict, no secrets in
source. Phase 3 (ADR 0007) sends each chosen Notion page as a PDF to an `InkBridge` folder in
`Supernote/Document` and records, per file version, where every block sits on each PDF page
and what text it printed.

## Decisions

**Source: the tablet's `.mark` sidecar, read by the service account.** The Supernote doesn't
write into a PDF; handwriting on a document goes to `<name>.pdf.mark` next to it (`<name>.mark`
is also checked). The format is the `.note` container with a `mark` signature, which the
`supernote` library already parses; footer keys `PAGE<n>` give the PDF page. The OAuth
client's `drive.file` scope can't see files the tablet created, so the service account (which
InkBridge made a reader of its folder in Phase 3) lists the folder and downloads the `.mark`
and the PDF. Read-only: nothing is ever written back to either file.

**Only new ink.** A `.mark` is re-read when its Drive checksum changes. Per PDF page,
InkBridge keeps the ink it has already turned into proposals (a 1-bit PNG in the state DB)
and only the difference goes on. Erasing is ignored. Less than 120 new pixels is a smudge.

**Interpretation: one Claude vision call per annotated page.** The model gets the printed
page (rendered from the PDF with pdfium at the layer's size) with new ink in red and older
ink in gray, plus the printed blocks with their pixel bands (from the page map) and exact
text. Structured output returns edits: `replace_text` (full new text of the block),
`delete_block`, `check`/`uncheck`, `add_text`, `note`, each with the block, a box around the
strokes, a one-line summary and a confidence. Block IDs are given as short B-numbers so the
model can't invent one; an edit that names no known block becomes a note.

**Approval: a "Proposed edits" database, not comments.** The integration has no comment
capability (the comments API answers 403), and a database is also the spec's review
dashboard ("original text vs proposed changes, accept/reject"). InkBridge creates it next to
the synced-pages database (or finds an existing one by name). Each row: summary, Status,
Change, a mention of the page, a link to the block, Printed text, Proposed text (editable),
a crop of the printed line with the handwriting, Confidence, Source file/page, Result.
The user sets Status to **Apply** or **Dismiss**. Nothing on the page changes until Apply.

**Applying, with a conflict check.** On Apply, InkBridge re-reads the block. If its text no
longer matches what was printed, or it was deleted, the row becomes **Conflict**, a
`conflict` event is logged, and the page is left alone. Otherwise: text replacements keep
formatting and links when the change sits inside one text run (else the block becomes plain
text); ticks set `checked`; deletions archive the block (recoverable from page history);
added text and notes become a paragraph after the block, or at the end of the page for
Notes-page writing. The row's Proposed text is read at apply time, so the user can fix the
transcription first, and Change can be switched (e.g. Note → Add text).

Rejected: Notion comments (no capability on this integration; would also need reply
parsing for approval); applying high-confidence edits automatically (breaks the
"never edit without approval" rule); local OCR (worse on handwriting, and Claude vision is
already the transcription path).

## Open questions (need the device)

- `.mark` naming and page keys on current firmware (`Title.pdf.mark` and `PAGE<n>` assumed).
- Layer size: assumed to cover the whole PDF page (the PDF is the screen's exact shape); a
  zoomed or offset layer would shift block mapping.
- Cost: one Claude call per page with new ink (a few cents at most).
