# InkBridge

Syncs Supernote notebooks (via Google Drive) to Notion, and sends chosen Notion pages back to
the tablet as PDFs. Your notebooks are only read, never changed.

Setup (Google service account, Notion and Anthropic keys, every option) is in
[docs/DEPLOYMENT.md](https://github.com/roofone/inkbridge/blob/main/docs/DEPLOYMENT.md).

- Google key files go in this app's config folder, `/app_configs/<repo-hash>_inkbridge/` in the
  Terminal app (`/addon_configs/...` on older versions).
- Open the status page and the Drive sign-in from **InkBridge** in the sidebar.
- Updates appear in **Settings → Updates** like any other app.
