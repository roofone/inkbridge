# InkBridge

Private one-person sync from a Ratta Supernote (A5 X2 Manta, files land in Google Drive) to
Notion. Phase 1 (Drive watcher) runs in production on the owner's Home Assistant Green.

Spec (source of truth for scope and phases): Notion page "InkBridge — Supernote and Notion
integration", https://app.notion.com/p/425cf5ee5faf81448b8bf7b7675f9362. Phase plan:
`docs/DEVELOPMENT_PLAN.md`. Claude calls and their checks: `docs/AI.md` (update it when a prompt or
check changes). Decisions: `docs/adr/`.

## Rules

- **Never modify a native `.note` notebook**, except pages the owner marks for clean-up
  (ADR 0013). Sources are read-only: Drive uses the `drive.readonly` scope, local files are
  opened `rb`, and a test asserts bytes and mtime are unchanged after a sync. Keep it that way.
  Only `sync/cleanup.py` (and the additions below) writes a notebook, only with `clean_up` on, only marked pages, and
  only after archiving the original in Notion and passing its freshness and rewrite checks. Phase 3 writes to Drive only through OAuth
  `drive.file` (InkBridge's own folder and PDFs), and never replaces a PDF that has a `.mark`
  annotation file (ADR 0007).
  Claude's notes (ADR 0018) are added as extra ink to pages with the circled ?, through
  `adapters/supernote/notes_ink.py` (verifies the owner's ink is unchanged) and
  `sync/tablet_notes.py` (quiet file, md5 recheck, Drive revision pinned first).
  Filing into notebooks (ADR 0014, option `send_to_notebooks`) only appends pages at the end
  of a notebook, through `adapters/supernote/append.py` (verifies every existing page is
  unchanged) and `sync/filing.py` (quiet file, md5 recheck, Drive revision pinned first).
- **Annotations: review by exception, logged and reversible.** Every pen mark becomes a row in
  the "Proposed edits" database (a log). With `auto_apply: all` (default) every edit goes on the
  page; unsure ones (below high confidence, or `[illegible]`) carry " [?]", and an unsure
  delete only strikes the text through. A block the owner changed since it was printed is never
  overwritten: the pen's version goes under it as a "✍️ From the tablet: … [?]" line. The
  owner finds exceptions by reading, not in the database (ADR 0015). Every change stores how
  to revert it; Undo reverts only if the block still reads as InkBridge left it (ADR 0012).
- **On conflict, propose, don't overwrite.** If a Notion page was edited after InkBridge wrote
  it (`last_edited_time`, then `publisher.unedited`, since ticking a box moves that time too),
  leave it alone and log a `conflict` event.
- **No secrets in source.** Config comes from env vars (`.env`, git-ignored) or the HA app's
  options. `.env.example` lists names only.
- **No personal data in the repo.** The repo is public. Never commit the owner's real notebook,
  folder or page names, Notion/Drive IDs, emails, hostnames or handwriting samples, in code,
  defaults, docs, tests or PR text. Per-notebook choices live in Notion (e.g. the Notebooks
  database's "Split by heading" box), not in repo defaults; tests and docs use generic names
  like `My Notebook`.
- The owner merges PRs. Ask before merging.

## Layout and flow

```
Drive watcher → parse .note → hash pages → transcribe → publish to Notion
                                   └──── SQLite state (pages, runs, events)
```

- `backend/inkbridge/adapters/gdrive/` Drive source (service account, skips files with unchanged md5)
- `adapters/supernote/` local-folder source + parser (`supernote` lib)
- `adapters/notion/` publisher (data sources API, file uploads, linked page-list views in each Notebooks row) and Markdown → blocks
- `ai/transcriber.py` chain for `auto`: tablet's own recognized text first, then Claude vision, else none
- `adapters/notion/preferences.py` the owner's "Writing preferences" Notion page (handwriting
  quirks, languages, name), added to both Claude prompts (ADR 0010). Writer-specific rules go
  there, never in prompts in the repo
- `rendering/png.py` page → PNG (uploaded as the original image)
- `storage/state.py` SQLite state. Bump `META_VERSION` to backfill tag/link columns without re-transcribing
- `sync/engine.py` change detection and publish; `watcher.py` poll loop + webhook alerts;
  `retry.py` backoff; `lock.py` one pass at a time (watcher and POST routes); `selection.py` include/exclude/keyword rules
- `api/app.py` FastAPI `/health`, `/status`; `cli.py` entry point (`inkbridge inspect|render|sample|notion-setup|sync|list|watch|pdf|send|annotations|todoist|drive-connect|font-sheet|font-build`)
- Phase 3 (Notion → Supernote): `adapters/notion/reader.py` (chosen pages, block tree),
  `rendering/pdf.py` (WeasyPrint e-ink PDF + block page map), `adapters/gdrive/writer.py`
  (OAuth drive.file uploads, `/drive` sign-in), `sync/outbox.py` (change detection, versions)
- Phase 4 (annotations → Notion, ADR 0008): `adapters/supernote/mark.py` (`.mark` → ink per PDF
  page), `sync/ink.py` (new ink, block bands), `ai/annotations.py` (Claude reads the marks),
  `adapters/notion/review.py` ("Proposed edits" DB and its To review/Done tabs, apply and
  undo with conflict checks),
  `sync/annotations.py` (the pass, run by the watcher after sending)
- Filing (ADR 0014, option `send_to_notebooks`): `sync/filing.py` (which notebook: the page's
  "Supernote notebook" choice, the last one, `ai/matcher.py`, else PDF; safe append) and
  `adapters/supernote/append.py` (new last pages with the printed page as a `user_inkbridge_*`
  background). `filed_pages` state table; the engine skips filed pages; `sync/annotations.py`
  reads their ink (`mark.read_filed`) when the notebook's md5 changes
- Todoist (opt-in, ADR 0009): `adapters/todoist.py` (REST v1 client), `sync/todoist.py` (Tasks
  rows → Todoist tasks, completion both ways; runs after annotations when `todoist_token` is set)
- Calendar (opt-in, ADR 0016, option `calendar_id`): `adapters/gcalendar.py` (one Google
  calendar shared with the service account; `runtime.build_calendar`, None when unset),
  `ai/appointments.py` (Claude lists a transcript's appointments), `sync/appointments.py`
  (each becomes an event once; run by the watcher after the sync, before clean-up). Replay:
  `POST /replay` with `"style": "appointments"`
- Weekly review (opt-in, ADR 0017, options `weekly_day`, `weekly_hour`): `sync/weekly.py` (make
  the page before sending; the outbox sends it once, as a new notebook in the Note folder
  (`filing.create`, never an existing one; a PDF without `send_to_notebooks`); after
  annotations, carry ticks, strikes, renames and new actions back to the originals),
  `adapters/notion/weekly.py`; state tables `weekly_pages`, `weekly_items`
- Claude's notes (ADR 0018, box "Claude's notes" on a Notebooks row, or a circled ? on the page):
  `ai/notes.py` (which lines earn a note; a separate web search that sees only the question),
  `sync/notes.py` (the pass, after clean-up and before sending), `adapters/notion/notes.py` (the
  callout above the scan; `is_notes` keeps it out of everything read back from Notion); state
  tables `note_pages`, `record_texts`. Never put notes in the saved transcript.
  On the tablet (circled ? only, needs `clean_up`): `sync/tablet_notes.py`, `rendering/notestrokes.py`;
  note strokes carry the pen pressure `NOTE_PRESSURE`, and `hide_notes` takes them off in
  `parse_notebook`; `page_aliases` maps the page's new hash to its old one. Replay:
  `POST /replay` with `"style": "notes"`
- `fonts/handwriting.py` handwriting font: tablet writing sheets (one box per character) and
  `.note` pen layer → traced OpenType font (`font` extra). Never commit a real font or sheet.
  Options `handwriting` + `handwriting_font` (Drive file, read by the service account) set
  sent PDFs in it (`runtime.handwriting_font_loader`, `pdf.font_css`; not in the content hash)
- Clean-up (ADR 0013, option `clean_up`): `adapters/supernote/strokes.py` (`TOTALPATH` pen
  strokes: read, write, render), `rendering/handstrokes.py` (transcript → font → centre-line
  strokes, numpy + Pillow only), `rendering/relayout.py` + `ai/layout.py` (option
  `clean_layout: tidy|keep`: Claude labels stroke groups text/drawing/mark; lines redrawn in
  place, drawings kept; tidy closes gaps and gathers checkbox lines under "Actions"), `adapters/supernote/rewrite.py` (replace one page's ink, or with
  `clean_keep_original` add a clean page after it; verify the rest is unchanged), `sync/cleanup.py` (the pass, run by the watcher after each sync).
  `clean_notebooks` limits which notebooks are cleaned. Undo: circled u
  (`[undo clean up]`) or the "Undo clean-up" box; `rewrite.remove_page` / `restore_page`, the
  `cleaned` + `undos` state tables; `corner_mark.py` then takes the old c / r off the page.
  Restructure: circled r (`[restructure]`) or the "Restructure" box queues style
  `restructure`: `ClaudeLayout.restructure` reorganises the transcript, written one line per ruled line (`layout_ruled`).
  Sketches (big drawings with the words around them) stay drawn, moved under the notes (`CleanupPass._sketches`).
  Split notebooks: a marked page is kept on the first section record it belongs to
  (`split_pages` table, `record_key`); its transcript keeps the mark lines (`marks_kept`).
  Redo: `POST /redo` (record + page number) queues an undo with via `redo`; the page's mark then asks again (`forget_cleanup`, cleaned status `redone`).
  Development: option `dev_replay` turns on `POST /replay` (`sync/replay.py`), which re-runs a record's clean-up on its archived original in memory and writes nothing.
  Trigger: circled c bottom-right (transcriber ends with `[clean up]`) or the record's
  "Clean up" box; original zipped into the "Original" column first. Needs full `drive` OAuth (asked for on /drive only while `clean_up` is on)
- `tablet-plugin/` Supernote plugin (React Native, JS only, trial): toolbar buttons that draw the
  circled c / r / u / ? on the open page. Not part of the app image, so no version bump. Tests:
  `npm test` there
- `config.py` settings from env, overridden by HA options in `/data/options.json`

Page identity is the tablet's `FILE_ID` + `PAGEID`. A page is re-transcribed only when its
content hash (layer bitmaps + template + recognized text) changes; tag-only changes (keywords,
folder, star, notebook) update columns only (ADR 0002).

## Develop and test

```sh
pip install -e ".[dev,server]"
ruff check .
pytest -q          # unit tests, no network; CI runs these two on Python 3.13
pytest -m live     # end-to-end against the real Notion DB; needs credentials
```

Use `inkbridge sample` for a synthetic notebook. Don't commit real `.note` files (git-ignored).

### Cloud sessions

- Claude Code strips `ANTHROPIC_API_KEY`. Use `INKBRIDGE_ANTHROPIC_API_KEY` (it wins; the
  other is a fallback).
- The Notion token is injected by the network proxy. Set `INKBRIDGE_NOTION_AUTH_INJECTED=1`
  and leave `NOTION_TOKEN` unset.
- Docker builds need the proxy CA copied into a scratch build context plus `--network host`.
  Keep the repo `Dockerfile` clean.

## Deploy (Home Assistant Green, app from this repo)

Full steps: `docs/DEPLOYMENT.md`. The repo is an HA app repository (`repository.yaml`); the app
is `inkbridge/` (`config.yaml`, `DOCS.md`, `CHANGELOG.md`). HA pulls a prebuilt image,
`ghcr.io/roofone/{arch}-inkbridge:<version>`, built from the root `Dockerfile` (ADR 0011).

- **Every PR that changes the app bumps `version` in `inkbridge/config.yaml` and adds a
  `inkbridge/CHANGELOG.md` entry.** CI fails otherwise. On merge, `docker.yml` pushes the
  images for that version (~10 min); HA then offers the update. Pushes never overwrite a
  published version.
- Update on HA: Settings → Updates → InkBridge → **Update** (or Auto update). No Terminal.
- Google key files: `/app_configs/<repo-hash>_inkbridge/` (mounted as `/config`). Other settings
  are the app's Configuration options. Sync state lives in the app's `/data` and survives updates.
- `INKBRIDGE_IMPORT_DIR` (`/config/import` in the image): on a first start with no state,
  `storage/migrate.py` copies `inkbridge.db*` and the Drive token from there. Used to move from
  the old local app (`local_inkbridge`, `/local_apps/inkbridge` clone); see DEPLOYMENT.md.
- Web UI (status, Drive sign-in) opens from the HA sidebar via ingress (HA login, works over
  Nabu Casa). Host port is closed by default; direct access needs a port plus `lan_access: true`.
  `api/app.py` `gate` refuses non-ingress requests otherwise, bad `Host` headers (DNS
  rebinding), and cross-site POSTs. Keep links prefix-aware (`_base()`), not absolute.
  Defaults: poll every 1800 s, 25 pages per poll, `split` empty (legacy; the "Split by heading"
  box in the Notebooks database is the way to choose notebooks, and the option only ticks it).
- App options map to env vars (`x` → `INKBRIDGE_X`, `notion_*` → `NOTION_*`). A new option
  needs `config.yaml` (options + schema), a matching `Settings` field in `config.py`, and a name
  and description in `inkbridge/translations/en.yaml`. An advanced option has no default in
  `config.yaml` and goes in `ADVANCED_DEFAULTS`, so HA hides it until set. Never rename or nest
  an option: HA drops saved values (tokens too) whose key left the schema.
