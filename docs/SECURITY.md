# Security

- Secrets come only from environment variables (`.env` locally, environment secrets in CI or
  cloud). `.env` and `*.note` are git-ignored. `.env.example` holds names, never values.
- The Notion integration should be shared with the test database only (least privilege).
- Source notebooks are opened read-only (`open(path, "rb")`); a test asserts bytes and mtime are
  unchanged after a sync.
- Transcription sends page images to the configured AI provider. Set `INKBRIDGE_TRANSCRIBER=native`
  or `off` for notebooks that must not leave your machines (spec: private mode). Per-notebook
  control comes in Phase 2.
- The API has no authentication yet. Bind it to localhost; Cloudflare Access fronts it later.
- Use non-sensitive notebooks for testing.
