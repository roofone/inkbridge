"""Checkbox tasks -> Todoist, and completion both ways (opt-in; ADR 0009).

The Notion Tasks database stays the hub: the sync engine writes tablet ticks there, and this
pass mirrors each row to one Todoist task.

- Tasks go to one project (`todoist_project`, default "InkBridge"), each in a section named
  after the notebook it was written in (`todoist_sections`, on by default). Sections and the
  project are created when missing; a task you move elsewhere stays where it was put.
- A Tasks row first seen after the option was turned on, and not done, becomes a Todoist task
  whose description links back to the row and to the page it was written on. Its Todoist ID is
  stored, so re-syncs never duplicate it. Rows from before (the backlog) are skipped unless
  `backlog` is set (`inkbridge todoist --backlog`).
- Completion: each side is compared with the last state both agreed on. Done changed in Notion
  (or on the tablet) closes or reopens the Todoist task; completed or reopened in Todoist ticks
  or unticks Done in Notion. If both changed, Notion wins.
- A task deleted in Todoist is left deleted and stops syncing. A row deleted in Notion leaves
  its Todoist task alone.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime

from inkbridge.adapters.notion.publisher import notion_url
from inkbridge.adapters.todoist import TodoistError, task_url

log = logging.getLogger(__name__)

DEFAULT_PROJECT = "InkBridge"


@dataclass
class TodoistSummary:
    pushed: int = 0  # new Todoist tasks
    closed: int = 0  # completed in Todoist because Done was ticked in Notion or on the tablet
    reopened: int = 0
    ticked: int = 0  # Done ticked in Notion because the Todoist task was completed
    unticked: int = 0
    skipped: int = 0  # backlog rows left out
    gone: int = 0  # deleted in Todoist, no longer synced
    errors: int = 0
    messages: list[str] = field(default_factory=list)


class TodoistSync:
    def __init__(
        self, client, publisher, state, project: str | None = None, limit: int = 50,
        sections: bool = True,
    ):
        self.client = client
        self.publisher = publisher  # NotionPublisher with ensure_schema() done
        self.state = state
        self.project = project or DEFAULT_PROJECT
        self.limit = limit
        self.sections = sections
        self._project_id: str | None = None
        self._sections: dict[str, str] = {}

    def run(self, backlog: bool = False, dry_run: bool = False) -> TodoistSummary:
        s = TodoistSummary()
        if not self.publisher.tasks_data_source_id:
            s.messages.append("no Tasks database in Notion yet")
            return s
        since = self.state.get_meta().get("todoist_since")
        if not since:
            since = datetime.now(UTC).isoformat()
            if not dry_run:
                self.state.set_meta(todoist_since=since)
        rows = self.publisher.list_tasks()
        open_tasks = self.client.open_tasks()
        if self._project_id is None:
            self._project_id = self.client.project_id(self.project)
        # Tasks InkBridge already made, found by the Notion row link in their description,
        # so a crash between creating one and saving its ID can't make a second.
        by_row = {}
        for t in open_tasks.values():
            for row_id in rows:
                if row_id.replace("-", "") in (t.get("description") or ""):
                    by_row[row_id] = t["id"]

        for r in self.state.todoist_tasks():
            row = rows.get(r["notion_page_id"])
            if row is None:
                continue
            try:
                self._one(r, row, open_tasks, by_row, since, backlog, dry_run, s)
            except TodoistError as exc:
                if "token" in str(exc):
                    raise
                s.errors += 1
                s.messages.append(f"{row['title'][:60]}: {exc}")
                log.warning("todoist: %s: %s", r["task_id"], exc)
        return s

    def _one(self, r, row, open_tasks, by_row, since, backlog, dry_run, s: TodoistSummary):
        status, tid = r["todoist_status"], r["todoist_id"]
        if status in (None, "skipped"):
            is_backlog = status == "skipped" or not r["created_at"] or r["created_at"] < since
            if row["done"]:
                return  # nothing to do; pushed later if it's unticked
            if is_backlog and not backlog:
                if status is None:
                    s.skipped += 1
                    if not dry_run:
                        self.state.set_todoist(r["task_id"], None, "skipped")
                return
            if s.pushed >= self.limit:
                return
            s.pushed += 1
            if dry_run:
                s.messages.append(f"would add: {row['title'][:80]}")
                return
            tid = by_row.get(r["notion_page_id"])
            if not tid:
                tid = self.client.create(
                    row["title"] or "(task)", _description(row, r["notion_page_id"]),
                    self._project_id, self._section(row.get("notebook") or ""),
                )["id"]
            self.state.set_todoist(r["task_id"], tid, "open")
            self.publisher.set_task_link(r["notion_page_id"], task_url(tid))
            return
        if status not in ("open", "done"):
            return  # gone

        synced = status == "done"
        if tid in open_tasks:
            td_done = False
        elif synced:
            td_done = True  # still completed (or moved away): nothing new
        else:
            task = self.client.get(tid)
            if task is None:
                s.gone += 1
                if not dry_run:
                    self.state.set_todoist(r["task_id"], tid, "gone")
                return
            td_done = bool(task.get("checked") or task.get("completed_at"))

        if row["done"] != synced:
            if td_done != row["done"]:
                if not dry_run and not self.client.set_done(tid, row["done"]):
                    s.gone += 1
                    self.state.set_todoist(r["task_id"], tid, "gone")
                    return
                if row["done"]:
                    s.closed += 1
                else:
                    s.reopened += 1
            new = row["done"]
        elif td_done != synced:
            if not dry_run:
                self.publisher.set_task_done(r["notion_page_id"], td_done)
            if td_done:
                s.ticked += 1
            else:
                s.unticked += 1
            new = td_done
        else:
            return
        if not dry_run:
            self.state.set_todoist(r["task_id"], tid, "done" if new else "open")


    def _section(self, notebook: str) -> str | None:
        if not self.sections or not notebook.strip():
            return None
        key = notebook.strip().lower()
        if key not in self._sections:
            self._sections[key] = self.client.section_id(self._project_id, notebook.strip())
        return self._sections[key]


def _description(row: dict, row_id: str) -> str:
    parts = [f"[Notion task]({notion_url(row_id)})"]
    if row.get("source"):
        name = row.get("notebook") or "page"
        parts.append(f"written in [{name}]({notion_url(row['source'])})")
    return " · ".join(parts)
