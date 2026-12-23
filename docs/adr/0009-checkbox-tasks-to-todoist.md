# ADR 0009: Checkbox tasks to Todoist, completion both ways

Status: accepted (2026-12-03).

## Context

Hand-drawn checkboxes become rows in the Notion **Tasks** database (Phase 2). The owner
manages day-to-day tasks in Todoist and wants those tasks there too, without a second tool
reading the handwriting again (duplicate tasks, two sets of recognition errors, no link back).

## Decisions

**Opt-in by token.** `todoist_token` (HA password option / `INKBRIDGE_TODOIST_TOKEN`) turns it
on; nothing runs without it. `todoist_project` picks the project (created if missing), empty =
Inbox.

**Notion stays the hub.** The sync engine keeps writing tablet ticks to the Tasks row; a
separate pass (`sync/todoist.py`, run by the watcher after the other passes) mirrors each row
to one Todoist task. The task's description links to the Tasks row and the source page, and
the row's **Todoist** URL column links back.

**Identity and no duplicates.** The `tasks` state table gains `todoist_id` and
`todoist_status` (`open`/`done` = last state both sides agreed, `skipped`, `gone`). Before
creating, open tasks whose description already holds the row's Notion link are reused, so a
crash between create and save can't make a second task.

**Completion: three-way compare.** Each side is compared with the last agreed state. Notion
changed → close/reopen in Todoist; Todoist changed → tick/untick Done in Notion; both changed →
Notion wins. Todoist's open-task list (all projects) is read once per pass; only a task that
was open and has left that list is fetched, to tell completed from deleted.

**Backlog skipped by default.** The first pass stamps `todoist_since`; rows saved before it
(or before the `created_at` column existed) are marked `skipped`. `inkbridge todoist
--backlog` adds them on request. Rows already done when first seen are not added.

**Deletes don't propagate.** A task deleted in Todoist is marked `gone` and left alone; a row
deleted in Notion leaves its Todoist task alone. Deleting is never automatic.

## Consequences

- One Notion query (paged) and one Todoist list per poll, plus one call per change.
- A checkbox whose text is re-transcribed differently becomes a new task (same as its Tasks
  row today); the old one is left as is.
- Due dates, priorities and labels aren't set; tasks carry only their text and links.

## Addendum (2026-12-23): sorted by notebook

Tasks go to one project (default "InkBridge"; "Inbox" maps to the Inbox) with a section per
notebook, named from the Tasks row's Notebook column when the task is created. Sections are
found by name or created. A task the owner moves in Todoist is not moved back. Chosen over one
project per notebook: fewer projects, and Todoist's free plan caps the number of projects.
