# Development plan

| Phase | Deliverable | State |
| --- | --- | --- |
| 0 | Parse real notebook, transcribe one page, publish to test DB, idempotent reruns | done |
| 1 | Outbound MVP: watch Drive/Cloud folder, schedule, retries, all pages | done; running on the HA Green |
| 2 | Structured metadata: split by heading, stars, checkboxes → tasks, routing rules | Keywords/folder/star columns, Notebooks DB, marked headings, starred passages → Highlights, checkboxes → Tasks DB, meeting margin symbols → Decisions/Open questions/Follow-ups done. Split-by-heading records and routing rules not yet. |
| 3 | Notion → Supernote e-ink PDF | built (ADR 0007); needs one-time Google OAuth setup and a device check |
| 4 | Annotation extraction → proposed Notion edits | built (ADR 0008): `.mark` → Claude → "Proposed edits" DB → Apply; auto-apply with Undo (ADR 0012); review by exception, unsure edits marked [?] on the page (ADR 0015); needs a check with a real `.mark` |
| 5 | Native plugin | |
| – | Checkbox tasks → Todoist (opt-in) | built (ADR 0009): Tasks rows → Todoist tasks, completion both ways |
| – | Weekly review page (opt-in) | built (ADR 0017): open items of every notebook in one weekly notebook, pen marks close the originals; pen marks checked on a real tablet 2026-12-24 (as a PDF) |
| – | Writing preferences | built (ADR 0010): a Notion page of handwriting quirks, languages, name, added to Claude's prompts |
| – | Handwritten appointments → Google Calendar (opt-in) | built (ADR 0016) |
| – | Claude's notes at the bottom of pages (opt-in per notebook or page) | built (ADR 0018) |
| 6 | Security, dashboard, docs, hardening | |

## Phase 0 exit checklist

- [x] `inkbridge inspect` and `render` on a real device notebook (2026-11-28: A5 X2 Manta,
  file version SN_FILE_VER_20230015, 1920×2560, 2 pages; FILE_ID and PAGEIDs present; renders match the device)
- [ ] Same with a notebook that uses marked headings and keywords (the first sample had none)
- [ ] One real page transcribed and published to the test database with its original image
- [ ] Second `inkbridge sync` reports `skipped` and creates nothing
- [ ] Editing the page on the tablet updates the same Notion page
- [ ] Editing the Notion page then the tablet page produces a conflict, not an overwrite
- [ ] Benchmark against Flowstate on the same pages (spec recommendation)
