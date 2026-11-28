"""Minimal HTTP surface: health, status, trigger a sync, run history.

`inkbridge watch` serves this on INKBRIDGE_HTTP_PORT. There is no auth: keep the port on
your LAN (the Home Assistant app and docker-compose bind it that way).
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from inkbridge.config import Settings
from inkbridge.storage.state import StateStore

app = FastAPI(title="InkBridge", version="0.1.0")


def _state() -> StateStore:
    return StateStore(Settings.from_env().db_path)


def _age(ts: str | None) -> float | None:
    if not ts:
        return None
    return (datetime.now(UTC) - datetime.fromisoformat(ts)).total_seconds()


@app.get("/health")
def health():
    """503 when the watcher hasn't completed a poll in 3 intervals (or 10 minutes)."""
    meta = _state().get_meta()
    if "last_poll_at" not in meta:
        return {"ok": True}  # not running as a watcher
    limit = max(600, 3 * int(meta.get("poll_seconds") or 1800))
    age = _age(meta.get("last_ok_at"))
    if age is None or age > limit:
        return JSONResponse(
            {"ok": False, "last_ok_at": meta.get("last_ok_at"), "error": meta.get("last_poll_error")},
            status_code=503,
        )
    return {"ok": True, "last_ok_at": meta.get("last_ok_at")}


@app.get("/status")
def status() -> dict:
    st = _state()
    meta = st.get_meta()
    return {
        "last_poll_at": meta.get("last_poll_at"),
        "last_ok_at": meta.get("last_ok_at"),
        "last_poll_error": meta.get("last_poll_error"),
        "pages_synced": st.count_pages(),
        "failing_files": st.failing_files(),
        "recent_errors": st.recent_errors(10),
        "recent_runs": [
            r for r in st.recent_runs(50) if r["created"] or r["updated"] or r["errors"]
        ][:10],
    }


@app.get("/runs")
def runs() -> list[dict]:
    return _state().recent_runs()


@app.post("/sync")
def sync() -> dict:
    from inkbridge.runtime import build_engine

    s = Settings.from_env()
    if problems := s.problems():
        raise HTTPException(400, "; ".join(problems))
    return asdict(build_engine(s).run())
