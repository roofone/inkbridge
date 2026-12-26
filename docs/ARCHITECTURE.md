# Architecture

One Python process polls Google Drive and runs a series of passes. A pass that finds nothing changed
does nothing.

```mermaid
flowchart TD
    P["Poll Google Drive"] --> S["Sync: parse, hash, transcribe, publish"]
    S --> C["Appointments, clean-up, Claude's notes"]
    C --> O["Send: weekly review, PDFs, filed pages"]
    O --> A["Pen edits: read new ink, apply to Notion"]
    A --> T["Todoist"]
```

- **Adapters** isolate each outside system (Supernote files, Google Drive, Notion, Todoist, Google
  Calendar), so another source or destination doesn't touch the engine.
- **The engine** is synchronous. It skips files whose Drive checksum is unchanged, retries transient
  errors and backs off files that keep failing (ADR 0006). One lock keeps passes from overlapping.
- **State** is one SQLite file: pages and their hashes, sent pages, clean-ups, undo steps and a log of
  events. If it is lost, existing Notion pages are found again by their sync key.
- **AI** calls sit in `ai/`, each behind a small class that takes plain data and returns plain data, so
  tests can replace it. See [AI.md](AI.md).
- **Rendering** goes both ways: page to PNG, Notion page to an e-ink PDF with a map of where each block
  was printed, and text to pen strokes.
- **The web app** (FastAPI) serves the status page and the Drive sign-in. The CLI runs the same passes by
  hand.

[SYNC_PROTOCOL.md](SYNC_PROTOCOL.md) has the change, conflict and move rules. Decisions and trade-offs are
in [adr/](adr).
