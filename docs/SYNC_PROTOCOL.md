# Sync protocol

## Identity

Each page's **sync key** is `FILE_ID:PAGEID`, both written by the tablet into the `.note` file.
They survive renaming or moving the notebook and reordering pages. If an old file lacks
`FILE_ID`, InkBridge falls back to a hash of the file (marked `sha256-…`), which is stable until
the file changes.

The sync key is stored in two places: the local SQLite `pages` table and the Notion page's
`Sync key` column. Either is enough to find the page again.

## Change detection

`content_hash` = SHA-256 over every layer's bitmap, the page template, and tablet-recognized text.
A page is re-processed only when the hash changes. Unchanged pages cost nothing: no render, no
transcription, no Notion call.

`meta_hash` covers what the tablet knows *about* a page rather than its ink: notebook name,
folder, keywords, whether a five-pointed star was drawn, and the page's row in the Notebooks
database. These can change without the ink
changing (moving a notebook, adding a keyword), so they are tracked separately and written to
Notion's tag columns alone, without rendering or transcribing (`retagged` in run counts).

## Per-file decision (Phase 1)

Before reading a notebook, the engine compares the source's file fingerprint (Drive
`md5Checksum`, or size + mtime for a local folder) with the `files` table. If that exact version
was fully synced under the same path, the file is skipped without downloading (Drive keeps the
md5 when a notebook is renamed or moved, so the path is compared too). If it failed, it is skipped until its
`retry_at` (5 min, doubling to 6 h). A file is marked synced only when every changed page
succeeded and no page was deferred by `INKBRIDGE_PAGE_LIMIT`. Each synced file also records
`meta_version`; when a release adds a tag column (`META_VERSION` in `storage/state.py`), files
synced under an older version are downloaded once more so existing Notion pages get the new
column filled in. Tag-only writes don't count toward the page limit.

## Per-page decision

| Local state | Hash | Notion page edited since our last write? | Action |
| --- | --- | --- | --- |
| none | – | – | look up by `Sync key` in Notion; update if found, else create |
| exists | same, tags same | – | skip |
| exists | same, tags changed | no | update tag columns only (title and body untouched) |
| exists | same, tags changed | yes | **conflict**: skip and log |
| exists | changed | no | update in place (properties + body) |
| exists | changed | yes | **conflict**: skip and log; nothing is overwritten |

"Edited since our last write" compares Notion's `last_edited_time` with the value saved after our
own write. Notion rounds this to the minute, so an edit in the same minute as a sync can be
missed. Phase 4 replaces this with block-level diffing and proposed edits.

Moved page: the tablet keeps a page's `PAGEID` when it is moved to another notebook, so a page
with no local state whose `PAGEID` already has a record under another notebook is a candidate
move. If that notebook no longer holds the page (read this run, or read now if it changed, or
gone from the source), the record is handed over: local state, stored transcript and task rows
are re-keyed, and the Notion page's `Sync key`, `Page`, notebook and tag columns are rewritten.
No new transcription, and links to the page keep working. If the old notebook still holds the
page it was copied, and the new notebook gets its own record. A record edited in Notion is not
handed over (the move gets a new record, and the edited one is kept).

Removed page: when a notebook is read in full, records for its pages that are no longer in it
are queued (`gone_keys` in `meta`). At the end of a run in which every changed file was read to
the end (none deferred by the page limit, none failed), queued records not claimed by a move,
and records of notebooks no longer listed by the source, are moved to Notion's trash
(restorable for 30 days). One edited in Notion since our last write is kept and InkBridge stops
tracking it. An empty listing removes nothing.

Recovery case: if the local DB is lost, existing Notion pages are found by `Sync key` and updated
(not duplicated). They are treated as InkBridge-owned in that case.

## History

Every run writes a `runs` row (counts) and one `events` row per created/updated/conflict/error page.

## Notion → Supernote (Phase 3)

State: `sent_pages` (one row per chosen Notion page: status `active`, `removed` or `released`,
current Drive file, version, printable-content hash, last seen edit time) and `sent_files` (one
row per PDF ever uploaded, with its block page map and printed text for Phase 4).

Each poll, after the notebook sync:

1. Collect chosen pages (ticked rows, inbox links). If every source answered, pages no longer
   chosen become `released`.
2. Per chosen page: skip if `removed` (deleted on the tablet). If the PDF is gone from Drive,
   mark `removed`. If Notion's edit time is unchanged, skip without fetching.
3. Fetch blocks; hash the printable HTML. Same hash: record the edit time, no upload.
4. Render. First send: upload `Title.pdf`. Update with no `.mark` file beside the PDF: replace
   in place. Otherwise: upload `Title (vN).pdf` and keep the annotated one.
5. Set "Sent to Supernote" (if the page has the column) and store the edit time Notion returns.

## Never

- Open a source notebook for writing.
- Delete a Notion page outright. Records InkBridge replaced, or whose page is gone from the
  tablet, go to Notion's trash, and only if nobody edited them in Notion.
- Overwrite a Notion page someone edited after our last write.
- Write to Drive outside InkBridge's own folder, or replace a PDF that has tablet annotations.
