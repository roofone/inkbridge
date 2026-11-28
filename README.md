# InkBridge

Private sync between a Ratta Supernote and Notion. Handwritten pages become Notion pages with a
transcript and the original page image. Originals on the tablet are never modified.

Spec: Notion page "InkBridge — Supernote and Notion integration". This repo is **Phase 0**: a
proof of concept that parses a real notebook, transcribes a page, publishes it to a test Notion
database, and shows that reruns create no duplicates.

## What works

| Step | Status |
| --- | --- |
| Parse `.note` (page IDs, marked headings, keywords, tablet-recognized text) | done; synthetic tests + a real A5 X2 Manta notebook |
| Render a page to PNG | done |
| Transcribe a page (tablet text first, then Claude vision) | done, live run pending API key |
| Publish to a Notion database (properties + transcript + original image) | done, live run pending token |
| Idempotent reruns, edit detection, Notion-side conflict guard | done, tested |
| Real device notebook | parsed and rendered: A5 X2 Manta sample (2 pages) |
| Notion → Supernote PDF (kickoff step 7) | Phase 3 |

## Quick start

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev,server]"
cp .env.example .env          # fill in NOTION_TOKEN, NOTION_DATA_SOURCE_ID, optional INKBRIDGE_ANTHROPIC_API_KEY
pytest                        # unit tests, no network

inkbridge sample --out samples/sample.note   # synthetic notebook if you have no device file
inkbridge inspect samples/sample.note        # page IDs, headings, keywords
inkbridge render samples/sample.note --out out/
inkbridge notion-setup                       # adds InkBridge columns to the test database
inkbridge sync --limit 1                     # run twice: second run reports skipped=1
```

`pytest -m live` runs the end-to-end check against your real test database.

## Layout

```
backend/inkbridge/
  adapters/supernote/   source (local folder) + parser
  adapters/notion/      publisher + Markdown→blocks
  ai/                   transcribers (native text, Claude, chain)
  rendering/            page → PNG
  storage/              SQLite sync state + history
  sync/                 the engine
  api/                  FastAPI (health, sync, runs)
docs/                   architecture, sync protocol, security, plan, ADRs
tests/                  unit (synthetic notebooks, fake Notion) + live integration
```

The spec's `frontend/`, `supernote-plugin/` and `adapters/tasks/` arrive in later phases.
