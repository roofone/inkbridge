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
- Sending PDFs to the tablet (Phase 3) uses Google OAuth with the `drive.file` scope only:
  InkBridge can see and change the files and folder it created, nothing else in the Drive. The
  refresh token lives in `/data/google-oauth-token.json` (mode 0600), never in options, logs or
  source. Revoke it any time at myaccount.google.com/permissions.
- The `/drive` sign-in page has no login, like the status page: anyone on the LAN who opens it
  before you finish could connect a different Google account. Once connected, it only offers
  reconnecting. Keep port 8765 off the internet.
- InkBridge writes only its own PDFs in its own folder. Notebooks and other documents are never
  modified, and a PDF with tablet annotations is never overwritten.
