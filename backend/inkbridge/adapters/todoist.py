"""Todoist REST client (API v1, https://developer.todoist.com/api/v1/). Only what InkBridge uses."""

from __future__ import annotations

import httpx

API = "https://api.todoist.com/api/v1"


def task_url(task_id: str) -> str:
    return f"https://app.todoist.com/app/task/{task_id}"


class TodoistError(RuntimeError):
    pass


class TodoistClient:
    def __init__(self, token: str, transport: httpx.BaseTransport | None = None) -> None:
        self.http = httpx.Client(
            base_url=API,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
            transport=transport,
        )

    def _call(self, method: str, path: str, **kwargs) -> httpx.Response:
        r = self.http.request(method, path, **kwargs)
        if r.status_code in (401, 403):
            raise TodoistError("Todoist refused the token: check todoist_token")
        if r.status_code >= 400 and r.status_code != 404:
            raise TodoistError(f"Todoist {method} {path}: HTTP {r.status_code} {r.text[:200]}")
        return r

    def _pages(self, path: str, params: dict | None = None) -> list[dict]:
        out, cursor = [], None
        while True:
            q = {"limit": 200, **(params or {})}
            if cursor:
                q["cursor"] = cursor
            body = self._call("GET", path, params=q).json()
            out += body.get("results", [])
            cursor = body.get("next_cursor")
            if not cursor:
                return out

    def project_id(self, name: str) -> str:
        """ID of the project with this name (created if missing). "Inbox" is the Inbox."""
        projects = self._pages("/projects")
        if name.strip().lower() == "inbox":
            inbox = next((p for p in projects if p.get("inbox_project")), None)
            if inbox:
                return inbox["id"]
        for p in projects:
            if p["name"].strip().lower() == name.strip().lower():
                return p["id"]
        return self._call("POST", "/projects", json={"name": name}).json()["id"]

    def section_id(self, project_id: str, name: str) -> str:
        """ID of the section with this name in the project (created if missing)."""
        for s in self._pages("/sections", {"project_id": project_id}):
            if s["name"].strip().lower() == name.strip().lower():
                return s["id"]
        body = {"name": name, "project_id": project_id}
        return self._call("POST", "/sections", json=body).json()["id"]

    def open_tasks(self) -> dict[str, dict]:
        """Every open task, in all projects (so a task moved elsewhere isn't seen as done)."""
        return {t["id"]: t for t in self._pages("/tasks")}

    def get(self, task_id: str) -> dict | None:
        """The task, completed ones included; None if it was deleted."""
        r = self._call("GET", f"/tasks/{task_id}")
        if r.status_code == 404:
            return None
        task = r.json()
        return None if task.get("is_deleted") else task

    def create(
        self, content: str, description: str, project_id: str, section_id: str | None = None
    ) -> dict:
        body = {"content": content, "description": description, "project_id": project_id}
        if section_id:
            body["section_id"] = section_id
        return self._call("POST", "/tasks", json=body).json()

    def set_done(self, task_id: str, done: bool) -> bool:
        """Close or reopen. False if the task no longer exists."""
        r = self._call("POST", f"/tasks/{task_id}/{'close' if done else 'reopen'}")
        return r.status_code != 404
