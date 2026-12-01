# Security

- Secrets come only from environment variables (`.env` locally, environment secrets in CI or
  cloud). `.env` and `*.note` are git-ignored. `.env.example` holds names, never values.
- Share the Notion integration only with the pages InkBridge needs: the synced-pages database's
  parent page and the pages or databases you send to the tablet (least privilege).
- Source notebooks are opened read-only (`open(path, "rb")`); a test asserts bytes and mtime are
  unchanged after a sync.
- Transcription sends page images to the configured AI provider. Set `INKBRIDGE_TRANSCRIBER=native`
  or `off` for notebooks that must not leave your machines (spec: private mode). Per-notebook
  control comes in Phase 2.
- The web UI has no login of its own. On Home Assistant it opens through ingress (the sidebar),
  so HA's login guards it, and the host port is closed by default. Requests that don't come from
  the ingress proxy are refused unless the `lan_access` option is on. Every request must also
  name a safe `Host` (an IP, a single-label name, `*.local`, or `allowed_hosts`), which stops
  DNS-rebinding pages, and cross-site POSTs are refused. docker-compose binds the port to
  localhost only.
- Use non-sensitive notebooks for testing.
- Sending PDFs to the tablet (Phase 3) uses Google OAuth with the `drive.file` scope only:
  InkBridge can see and change the files and folder it created, nothing else in the Drive. The
  refresh token lives in `/data/google-oauth-token.json` (mode 0600), never in options, logs or
  source. Revoke it any time at myaccount.google.com/permissions.
- Google Drive sign-in (`/drive`) uses PKCE and requires the pasted address to carry this
  attempt's `state`. The pasted address is POSTed, so the code stays out of access logs. Each
  connect records the Google account, shows it on `/drive`, logs it, and sends a `notify_url`
  alert, so a reconnect to someone else's account is visible.
- Images in pages sent to the tablet are fetched only over https from public addresses (every
  redirect hop is checked), so a page can't make InkBridge call into the home network. The PDF
  renderer may load only the `data:` URIs InkBridge embeds.
- Secrets at rest: Home Assistant keeps app options (Notion token, Anthropic key, webhook URL)
  in `/data/options.json`; the service-account key sits in the app's config folder and the Drive
  refresh token in `/data`. All are in HA backups: keep backups encrypted, and rotate the
  service-account key yearly.
- Text from handwriting and Notion pages reaches Claude prompts and can try to steer them.
  The model only ever proposes: nothing in Notion changes until you set a row to Apply, and an
  apply is refused if the block no longer reads as printed.
- InkBridge writes only its own PDFs in its own folder. Notebooks and other documents are never
  modified, and a PDF with tablet annotations is never overwritten.
