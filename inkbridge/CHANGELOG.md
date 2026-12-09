# Changelog

## 0.9.0

- Pen edits Claude is sure of are applied right away (row Status "Auto-applied"). New option
  `auto_apply`: `high` (default), `medium`, or `off` to review everything. Margin notes and
  `[illegible]` text always wait for review.
- Undo: set an applied row's Status to Undo to put the block back. To correct an applied
  edit, fix its Proposed text and set Status to Apply again.
- Proposed edits gets two tabs: "To review" (open rows only) and "Done" (newest first).

## 0.8.1

- Send to Supernote: a page linked from the inbox that the Notion integration can't read is
  skipped with a clear message (share it via ••• → Connections). Other inbox pages still send.

## 0.8.0

- Installs from the GitHub repository and updates from Home Assistant's own updater. No more
  Terminal `git pull` and Rebuild.
- A new install can import sync state and the Drive sign-in from `import/` in its config folder
  (one-time move from the local app).

## 0.7.0

- Reads the "Writing preferences" page in Notion before transcribing (option `preferences`).

## 0.6.0

- Sends checkbox tasks to Todoist, with completion both ways (option `todoist_token`).
