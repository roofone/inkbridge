# ADR 0006: Phase 1 polls Google Drive with a service account

Status: accepted · 2026-11-28

## Context
Phase 1 must sync new and changed pages to Notion hands-off. The owner chose a 30-minute default
latency (2026-11-28); minutes-level latency remains a config change. The tablet
(A5 X2 Manta) uploads notebooks to Google Drive.

## Decision
- **Auth: service account** with `drive.readonly`, and the user shares only the Supernote Note
  folder with it. OAuth refresh tokens for an unverified "Testing" app expire after 7 days, which
  breaks an unattended service; publishing the app for longer-lived tokens needs Google
  verification for a restricted scope.
- **Change detection: poll `files.list`** every 30 min by default (`INKBRIDGE_POLL_SECONDS`, 60 s to 24 h) and compare `md5Checksum` per file with the
  last fully synced value (`files` table). Unchanged files are not downloaded; changed files go
  through the existing per-page content hash, so only changed pages are rendered and transcribed.
  The Drive Changes API or push notifications would save a few listings but need a public HTTPS
  endpoint or page-token bookkeeping, for no gain at one user's scale.
- **Failure handling**: transient errors (network, 429, 5xx) retry with exponential backoff inside
  a run; a file with a failed page is retried on later polls with backoff of 5 min doubling to
  6 h. A create that may have landed despite a timeout is checked with `find` before retrying,
  so it can't duplicate.
- **Runtime**: one container (`inkbridge watch`) with `/health` and `/status`, packaged as both a
  docker compose service and a Home Assistant local app.

## Consequences
A longer interval batches repeated edits: a page edited several times between polls is
transcribed once, which saves Claude calls. Drive listings are free at any of these rates.
Latency is the poll interval plus tablet upload time. Moving to the Changes API later is a source
adapter change only.
