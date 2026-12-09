# InkBridge

Private sync between a Ratta Supernote and Notion. Handwritten pages become Notion pages with a
transcript and the original page image. Originals on the tablet are never modified.

Spec: Notion page "InkBridge — Supernote and Notion integration". **Phase 1**: a long-running
service watches the Supernote folder in Google Drive and publishes new or changed pages to Notion
within minutes. Deploy it with [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) (Home Assistant app or
docker compose).

## What works

| Step | Status |
| --- | --- |
| Parse `.note` (page IDs, marked headings, keywords, tablet-recognized text) | done; synthetic tests + a real A5 X2 Manta notebook |
| Render a page to PNG | done |
| Transcribe a page (tablet text first, then Claude vision) | done, live |
| Publish to a Notion database (properties + transcript + original image) | done, live |
| Idempotent reruns, edit detection, Notion-side conflict guard | done, tested |
| Real device notebook | parsed and rendered: A5 X2 Manta sample (2 pages) |
| Watch Google Drive; sync only changed files and pages | done (Phase 1) |
| Retries, backoff, `/health`, `/status`, webhook alerts | done (Phase 1) |
| Docker image, docker compose, Home Assistant app (installs and updates from this repo) | done |
| Notion → Supernote PDF: tick a page, it lands in Document/InkBridge on the tablet | built (Phase 3); setup in DEPLOYMENT.md §8 |
| Annotations back: pen marks on those PDFs are applied when Claude is sure (with Undo), else become "Proposed edits" rows you Apply or Dismiss | built (Phase 4); DEPLOYMENT.md §9, real `.mark` check pending |

## Quick start

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev,server]"
cp .env.example .env          # fill in NOTION_TOKEN, NOTION_DATA_SOURCE_ID, optional INKBRIDGE_ANTHROPIC_API_KEY
pytest                        # unit tests, no network

inkbridge sample --out samples/sample.note   # synthetic notebook if you have no device file
inkbridge inspect samples/sample.note        # page IDs, headings, keywords
inkbridge render samples/sample.note --out out/
inkbridge notion-setup                       # adds InkBridge columns, and a page list to each notebook
inkbridge sync --limit 1                     # run twice: second run skips the file
inkbridge watch --port 8080                  # run forever; /status shows progress
inkbridge pdf <notion page link>             # preview a page as a tablet PDF
```

For Google Drive, set `INKBRIDGE_SOURCE=gdrive` plus the Drive settings in `.env.example`.

`pytest -m live` runs the end-to-end check against your real test database.

## Layout

```
backend/inkbridge/
  adapters/supernote/   source (local folder) + parser
  adapters/gdrive/      Google Drive source (service account) + PDF writer (OAuth drive.file)
  adapters/notion/      publisher + Markdown→blocks; reader for pages sent to the tablet
  ai/                   transcribers (native text, Claude, chain)
  rendering/            page → PNG; Notion page → e-ink PDF
  storage/              SQLite sync state + history
  sync/                 the engine, Notion → Supernote outbox, retries, watcher loop + alerts
  api/                  FastAPI (health, status, sync, runs)
docs/                   architecture, sync protocol, security, plan, ADRs
tests/                  unit (synthetic notebooks, fake Notion) + live integration
```

The spec's `frontend/`, `supernote-plugin/` and `adapters/tasks/` arrive in later phases.
