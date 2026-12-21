# ADR 0014: File sent Notion pages into matching notebooks

Status: accepted (2026-12-19). Off by default (`send_to_notebooks`) until a tablet check of a
notebook with picture backgrounds passes. Amends ADR 0007 (sent pages are PDFs in
InkBridge's own folder) and, for appending only, the "never modify a native notebook" rule.

## Context

Pages sent to the tablet land as PDFs in Document/InkBridge, apart from the notebooks they
belong with. The owner chose to have them filed inside the matching notebook instead.

## Decisions

**Where.** New pages at the end of the notebook. Nothing already in the notebook moves or
changes, so the owner's page numbers, titles, keywords and links stay where they were.

**What.** Each printed page (the same WeasyPrint render as the PDF, without the Notes page,
since a notebook has room to write already) becomes a page whose template (`BGLAYER`) is the
printed page as a PNG, `PAGESTYLE user_inkbridge_<md5>`: one template name per picture, so the
tablet can't show one page's background on another. The pen layer is empty.

**Which notebook.** In order: the page's "Supernote notebook" choice (a select InkBridge
adds to `send_databases`, listing the notebooks it knows plus "Keep as PDF"), or a
"Notebook: <name>" line in the page's first ten blocks (0.20.1; works for inbox pages); the notebook the
page was filed into before; Claude's pick from the notebook names, only when one clearly fits;
else a PDF as before. A page that went out as a PDF because nothing fitted stays a PDF unless
the owner picks a notebook (no new Claude call on every edit).

**Safeguards** (as ADR 0013): full Drive access; the notebook quiet on Drive for
`clean_quiet_minutes`; downloaded bytes match Drive's md5; the new file is checked before
upload (same pages first, byte-for-byte; same FILE_ID; titles, keywords and links unchanged;
new pages carry their background); the Drive revision being replaced is pinned
(`keepForever`) and must be the one read; Drive is checked again right before the upload.
Instead of archiving the notebook in Notion (5 MiB upload limit), the pinned revision is the
copy to go back to. Non-Manta notebooks get a PDF.

**Edits.** A changed Notion page is filed again as new pages after the old ones; the old
pages stay, as an annotated PDF does (ADR 0007).

**Marks.** Filed pages are recorded (`filed_pages`: notebook FILE_ID, PAGEID, printed page)
with the same block map as a PDF. The sync engine skips them, so they never become note
records. When the notebook's md5 changes, the annotation pass reads the ink on its filed
pages (pen layers, background hidden) against the background picture, and the rest of Phase 4
(proposed edits, auto-apply, undo) works unchanged.

**Leftover PDFs** (0.20.0). Once a page is filed, its earlier PDFs in InkBridge's folder go to
the Drive trash (recoverable for 30 days), except any with a `.mark` (the owner's
handwriting) or when the service account can't list the folder; those stay.

## Consequences

- The option needs the full `drive` scope, like clean-up; /drive asks for it when either is on.
- Each filing pins one Drive revision of the notebook (Drive allows 200 per file).
- Not yet checked on the tablet: that a `user_*` PNG template written by the library displays,
  takes writing and erasing without losing the background, and survives a reopen and sync.
