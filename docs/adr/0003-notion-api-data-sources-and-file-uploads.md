# ADR 0003: Notion REST API 2025-09-03 with data sources and direct file uploads

Status: accepted · 2026-11-28

## Context
Notion's 2025-09-03 API splits databases into data sources; pages are created with a
`data_source_id` parent. The File Upload API lets an integration attach images directly instead of
hosting them elsewhere (NT-04).

## Decision
- Official `notion-client` (Python) 3.x, which defaults to 2025-09-03.
- Destination configured as a **data source ID**. `inkbridge notion-setup` adds the InkBridge
  columns and never removes user columns.
- Original page image uploaded with `file_uploads` (single part; a PNG page is well under 20 MB)
  and placed as an image block.
- Transcript converted to blocks by our own small Markdown converter (headings, lists, to-dos,
  paragraphs) so output is deterministic and testable. The API's Markdown endpoints are an option
  to revisit when we need richer formatting.
- Updates replace the page body. Safe because of the conflict guard (SYNC_PROTOCOL.md).

## Consequences
Internal integration tokens are per-workspace and must be shared with the database. Public OAuth
is only needed if InkBridge becomes multi-user.
