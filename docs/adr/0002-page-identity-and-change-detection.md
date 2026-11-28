# ADR 0002: Page identity = FILE_ID + PAGEID; change detection by content hash

Status: accepted · 2026-11-28

## Context
SY-01/SY-02 need stable identity and cheap change detection. Notebooks get renamed, moved,
and pages reordered or inserted.

## Decision
Use the tablet-assigned `FILE_ID` and per-page `PAGEID` as the sync key, and SHA-256 over layer
bitmaps + template + recognized text as the change signal. Store the key in SQLite and in a
Notion `Sync key` column so either can recover the other.

## Rejected
- Path + page number: breaks on rename and page insertion.
- File mtime: changes on every sync/copy and doesn't say which page changed.

## Consequences
Notebooks without `FILE_ID` (very old firmware) fall back to a file hash and will duplicate if
edited. To be checked on a real device file.
