# Architecture (Phase 1)

```
 .note files ──► Source adapter ──► Parser ──► Sync engine ──► Notion publisher ──► Notion DB
 (read-only)    (Drive / folder)  (supernote)     │   ▲
                                                  │   └── SQLite state (pages, runs, events)
                                   Renderer ◄─────┤
                                   Transcriber ◄──┘  (tablet text → Claude vision → none)
```

- **Adapters** isolate each outside system behind a small interface (`Publisher`, `Transcriber`,
  `LocalFolderSource`), so Google Drive, Supernote Cloud or Open Private Cloud sources, and other
  AI providers, slot in without touching the engine.
- **Engine** is synchronous and single-process. `inkbridge watch` runs it on a poll loop, skips
  files whose Drive checksum is unchanged, retries transient errors, and backs off failing files
  (ADR 0006).
- **State** is one SQLite file. Phase 6 moves to PostgreSQL only if multi-user is needed.
- **API** is a thin FastAPI wrapper; the CLI is the main interface for now.

Decisions and trade-offs are in `docs/adr/`.
