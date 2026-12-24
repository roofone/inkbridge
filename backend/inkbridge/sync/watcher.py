"""Long-running loop: poll the source, sync what changed, report health and errors.

Each poll lists the source (one Drive API listing), downloads only files whose checksum
changed, and transcribes only pages whose content hash changed. A failed file is retried
with backoff (see StateStore.file_failed). Errors go to the log, the status endpoint, and
optionally a webhook (Home Assistant, ntfy, Slack-compatible receivers).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

from inkbridge.sync.lock import PASS

log = logging.getLogger(__name__)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Notifier:
    """POSTs JSON {title, message, errors} to a webhook. Quiet when nothing changed."""

    def __init__(self, url: str | None, post: Callable | None = None, repeat_seconds=6 * 3600):
        self.url = url
        self._post = post
        self.repeat_seconds = repeat_seconds
        self._last_sig: str | None = None
        self._last_at = 0.0
        self.failing = False

    def send(self, title: str, message: str, errors: list[str]) -> None:
        if not self.url:
            return
        try:
            post = self._post
            if post is None:
                import httpx

                post = httpx.post
            post(self.url, json={"title": title, "message": message, "errors": errors}, timeout=15)
        except Exception:  # alerting must never break syncing
            log.exception("notification failed")

    def report(self, errors: list[str], now: float | None = None) -> None:
        now = time.time() if now is None else now
        if not errors:
            if self.failing:
                self.send("InkBridge recovered", "Sync is working again.", [])
            self.failing = False
            self._last_sig = None
            return
        sig = "\n".join(sorted(errors))
        if sig != self._last_sig or now - self._last_at >= self.repeat_seconds:
            n = len(errors)
            self.send(
                "InkBridge sync error",
                f"{n} problem{'s' if n != 1 else ''}: {errors[0][:300]}",
                errors[:10],
            )
            self._last_sig, self._last_at = sig, now
        self.failing = True


class Watcher:
    def __init__(
        self, engine, state, poll_seconds: int, notifier: Notifier, outbox_factory=None,
        annotations_factory=None, todoist_factory=None, cleanup_factory=None,
        appointments_factory=None,
        weekly_factory=None, notes_factory=None,
    ) -> None:
        """`outbox_factory()` builds the Notion → Supernote sender (None: sending is off).
        It is rebuilt after a failure, so connecting Drive later needs no restart."""
        self.engine = engine
        self.state = state
        self.poll_seconds = poll_seconds
        self.notifier = notifier
        self.outbox_factory = outbox_factory
        self._outbox = None
        self.annotations_factory = annotations_factory
        self._annotations = None
        self.todoist_factory = todoist_factory
        self._todoist = None
        self.cleanup_factory = cleanup_factory
        self._cleanup = None
        self.appointments_factory = appointments_factory
        self._appointments = None
        self.weekly_factory = weekly_factory
        self._weekly = None
        self.notes_factory = notes_factory
        self._notes = None
        self.stop = threading.Event()

    def poll_once(self) -> None:
        with PASS:
            self._poll()

    def _poll(self) -> None:
        errors = self._poll_notebooks()
        if self.appointments_factory:  # before clean-up, which may reword a page
            errors += self._poll_appointments()
        if self.cleanup_factory:
            errors += self._poll_cleanup()
        if self.notes_factory:  # after clean-up, whose pages are read again first
            errors += self._poll_notes()
        if self.weekly_factory:
            errors += self._poll_weekly("create")  # before sending, so it goes out now
        if self.outbox_factory:
            errors += self._poll_send()
        if self.annotations_factory:
            errors += self._poll_annotations()
        if self.weekly_factory:
            errors += self._poll_weekly("collect")  # after the pen marks are on the page
        if self.todoist_factory:
            errors += self._poll_todoist()
        self.notifier.report(errors)

    def _poll_notebooks(self) -> list[str]:
        started = _now()
        self.state.set_meta(last_poll_at=started, poll_seconds=str(self.poll_seconds))
        try:
            summary = self.engine.run()
        except Exception as exc:
            log.exception("poll failed")
            self.state.set_meta(last_poll_error=f"{started} {exc}"[:1000])
            return [f"Could not read the source: {exc}"]
        self.state.set_meta(last_ok_at=_now(), last_poll_error=None)
        if (
            summary.created or summary.updated or summary.retagged
            or summary.errors or summary.conflicts
        ):
            log.info(
                "poll: created=%d updated=%d retagged=%d skipped=%d conflicts=%d errors=%d",
                summary.created, summary.updated, summary.retagged, summary.skipped,
                summary.conflicts, summary.errors,
            )
        return [f"{f['rel_path']}: {f['last_error']}" for f in self.state.failing_files()]

    def _poll_send(self) -> list[str]:
        from inkbridge.adapters.gdrive.writer import DriveAuthError

        try:
            if self._outbox is None:
                self._outbox = self.outbox_factory()
            s = self._outbox.run()
        except DriveAuthError as exc:
            self._outbox = None
            self.state.set_meta(send_auth=str(exc)[:500], send_last_at=_now())
            return [f"Send to Supernote: {exc}"]
        except Exception as exc:
            log.exception("send pass failed")
            self._outbox = None
            self.state.set_meta(send_last_errors=str(exc)[:1000], send_last_at=_now())
            return [f"Send to Supernote: {exc}"]
        self.state.set_meta(send_auth=None)
        if s.sent or s.updated or s.versioned or s.removed or s.errors or s.filed or s.waiting or s.trashed:
            log.info(
                "send: sent=%d updated=%d new-version=%d filed=%d waiting=%d trashed=%d "
                "unchanged=%d removed=%d errors=%d",
                s.sent, s.updated, s.versioned, s.filed, s.waiting, s.trashed, s.unchanged,
                s.removed, s.errors,
            )
        return [f"Send to Supernote: {m}" for m in s.messages]

    def _poll_annotations(self) -> list[str]:
        try:
            if self._annotations is None:
                self._annotations = self.annotations_factory()
            a = self._annotations.run()
        except Exception as exc:
            log.exception("annotation pass failed")
            self._annotations = None
            self.state.set_meta(marks_last_errors=str(exc)[:1000], marks_last_at=_now())
            return [f"Annotations: {exc}"]
        self.state.set_meta(marks_last_at=_now(), marks_last_errors="\n".join(a.messages[:10]) or None)
        if a.files or a.applied or a.dismissed or a.undone or a.conflicts or a.errors:
            log.info(
                "annotations: files=%d pages=%d proposed=%d auto_applied=%d flagged=%d "
                "applied=%d undone=%d dismissed=%d conflicts=%d errors=%d",
                a.files, a.pages, a.proposed, a.auto_applied, a.flagged, a.applied, a.undone,
                a.dismissed, a.conflicts, a.errors,
            )
        return [f"Annotations: {m}" for m in a.messages]

    def _poll_cleanup(self) -> list[str]:
        try:
            if self._cleanup is None:
                self._cleanup = self.cleanup_factory()
            c = self._cleanup.run()
        except Exception as exc:
            log.exception("clean-up pass failed")
            self._cleanup = None
            self.state.set_meta(clean_last_errors=str(exc)[:1000], clean_last_at=_now())
            return [f"Clean-up: {exc}"]
        self.state.set_meta(
            clean_last_at=_now(), clean_last_errors="\n".join(c.messages[:10]) or None
        )
        if c.cleaned or c.failed or c.requested:
            log.info(
                "clean-up: requested=%d cleaned=%d waiting=%d failed=%d",
                c.requested, c.cleaned, c.waiting, c.failed,
            )
        return [f"Clean-up: {m}" for m in c.messages]

    def _poll_appointments(self) -> list[str]:
        try:
            if self._appointments is None:
                self._appointments = self.appointments_factory()
            a = self._appointments.run()
        except Exception as exc:
            log.exception("appointments pass failed")
            self._appointments = None
            self.state.set_meta(calendar_last_errors=str(exc)[:1000], calendar_last_at=_now())
            return [f"Calendar: {exc}"]
        self.state.set_meta(
            calendar_last_at=_now(), calendar_last_errors="\n".join(a.messages[:10]) or None
        )
        if a.pages or a.errors:
            log.info(
                "calendar: pages=%d added=%d moved=%d existing=%d errors=%d",
                a.pages, a.added, a.moved, a.existing, a.errors,
            )
        return [f"Calendar: {m}" for m in a.messages]

    def _poll_notes(self) -> list[str]:
        try:
            if self._notes is None:
                self._notes = self.notes_factory()
            n = self._notes.run()
        except Exception as exc:
            log.exception("notes pass failed")
            self._notes = None
            self.state.set_meta(notes_last_errors=str(exc)[:1000], notes_last_at=_now())
            return [f"Claude's notes: {exc}"]
        self.state.set_meta(
            notes_last_at=_now(), notes_last_errors="\n".join(n.messages[:10]) or None
        )
        if n.read or n.notes or n.errors:
            log.info("notes: read=%d pages=%d notes=%d waiting=%d errors=%d",
                     n.read, n.pages, n.notes, n.waiting, n.errors)
        return [f"Claude's notes: {m}" for m in n.messages]

    def _poll_weekly(self, step: str) -> list[str]:
        try:
            if self._weekly is None:
                self._weekly = self.weekly_factory()
            w = getattr(self._weekly, step)()
        except Exception as exc:
            log.exception("weekly review pass failed")
            self._weekly = None
            self.state.set_meta(**{f"weekly_{step}_errors": str(exc)[:1000]})
            return [f"Weekly review: {exc}"]
        # A calendar problem on the day the page is made stays visible until the next page.
        if step == "collect" or w.created:
            self.state.set_meta(**{f"weekly_{step}_errors": "\n".join(w.messages[:10]) or None})
        if w.created or w.closed or w.reopened or w.renamed or w.added or w.errors:
            log.info("weekly review: created=%d closed=%d reopened=%d renamed=%d added=%d errors=%d",
                     w.created, w.closed, w.reopened, w.renamed, w.added, w.errors)
        return [f"Weekly review: {m}" for m in w.messages]

    def _poll_todoist(self) -> list[str]:
        try:
            if self._todoist is None:
                self._todoist = self.todoist_factory()
            t = self._todoist.run()
        except Exception as exc:
            log.exception("todoist pass failed")
            self._todoist = None
            self.state.set_meta(todoist_last_errors=str(exc)[:1000], todoist_last_at=_now())
            return [f"Todoist: {exc}"]
        self.state.set_meta(
            todoist_last_at=_now(), todoist_last_errors="\n".join(t.messages[:10]) or None
        )
        if t.pushed or t.closed or t.reopened or t.ticked or t.unticked or t.gone or t.errors:
            log.info(
                "todoist: added=%d closed=%d reopened=%d ticked=%d unticked=%d deleted=%d "
                "errors=%d",
                t.pushed, t.closed, t.reopened, t.ticked, t.unticked, t.gone, t.errors,
            )
        return [f"Todoist: {m}" for m in t.messages] if t.errors else []

    def run_forever(self) -> None:
        log.info(
            "watching every %ds (%s)", self.poll_seconds, self.engine.selection.describe()
        )
        while not self.stop.is_set():
            t0 = time.monotonic()
            try:
                self.poll_once()
            except Exception:  # a full disk, a locked database: keep watching
                log.exception("check failed")
            self.stop.wait(max(1.0, self.poll_seconds - (time.monotonic() - t0)))
