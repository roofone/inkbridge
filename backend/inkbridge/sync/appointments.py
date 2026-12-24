"""Appointments written in the notebooks -> Google Calendar (opt-in; ADR 0016).

Runs after each sync, on pages whose transcript changed since it last looked. Claude lists the
page's appointments; each one from today on becomes an event that links back to the page.

- Once each: the event and the page it came from are kept in state, and the event's ID is made
  from the page, day and title, so neither a re-read nor a crash can add it twice.
- An appointment already on the calendar (same start, a word of the title in common) is left
  as it is, whoever put it there.
- A new day or time written on the page moves the event, unless the owner has moved it on the
  calendar since. Nothing else is changed, and nothing is ever deleted: an event the owner
  deletes stays deleted, and one crossed out on the page stays until the owner removes it.
- Unsure readings are added with " [?]" after the title (ADR 0015).
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from inkbridge.adapters.notion.publisher import notion_url
from inkbridge.ai.appointments import Appointment, may_have_appointment
from inkbridge.sync.retry import Backoff, retry

log = logging.getLogger(__name__)

DEFAULT_LENGTH = timedelta(hours=1)


@dataclass
class AppointmentSummary:
    pages: int = 0  # pages Claude read
    added: int = 0
    moved: int = 0
    existing: int = 0  # already on the calendar
    errors: int = 0
    messages: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Slot:
    start: datetime
    end: datetime
    all_day: bool


class AppointmentSync:
    def __init__(self, client, reader, state, retry_delay: float = 2.0, now=None) -> None:
        self.client = client  # CalendarClient (None: preview only)
        self.reader = reader  # ClaudeAppointmentReader
        self.state = state
        self.retry_delay = retry_delay
        self.backoff = Backoff()  # pages that keep failing (each try is a Claude call)
        self._now = now or (lambda zone: datetime.now(zone))

    def _retry(self, fn):
        return retry(fn, 4, self.retry_delay)

    def run(self) -> AppointmentSummary:
        s = AppointmentSummary()
        for page in self.state.unread_for_calendar():
            job = (page["sync_key"], page["markdown"])
            if self.backoff.waiting(job):
                continue
            if may_have_appointment(page["markdown"]):
                # Before asking Claude: a calendar that isn't shared yet fails here, once,
                # instead of paying for every page on every poll.
                zone = self._retry(lambda: self.client.zone)
                try:
                    self._page(page, zone, s)
                except Exception as exc:  # one bad page must not stop the rest
                    s.errors += 1
                    s.messages.append(f"{page['notebook_rel_path'] or page['sync_key']}: {exc}")
                    self.state.event(page["sync_key"], "error", f"calendar: {exc}")
                    log.exception("appointments failed for %s", page["sync_key"])
                    self.backoff.failed(job)
                    if not isinstance(exc, ValueError):
                        continue  # try again next poll
                    # An answer that makes no sense won't get better: wait for the page to change.
            self.backoff.ok(job)
            self.state.read_for_calendar(page["sync_key"], page["markdown"])
        return s

    def preview(self, sync_key: str, markdown: str, known: list[str] | None = None) -> list[dict]:
        """What this page would put on the calendar, read afresh. Writes nothing. Works before a
        calendar is set up too (then in UTC, and without looking for events already there)."""
        zone = self._retry(lambda: self.client.zone) if self.client else ZoneInfo("UTC")
        today = self._now(zone).date()
        out = []
        for a in self._read(sync_key, markdown, today, known or []):
            slot = slot_of(a, zone)
            out.append({
                "title": _title(a), "start": slot.start.isoformat(), "end": slot.end.isoformat(),
                "all_day": slot.all_day, "location": a.location, "line": a.line,
                "known": a.known,
                "would_add": not a.known and slot.start.date() >= today and not (
                    self.client and self._on_calendar(a, slot)),
            })
        return out

    def _read(self, sync_key, markdown, today, known) -> list[Appointment]:
        started = page_started(sync_key) or today
        return self._retry(lambda: self.reader.read(markdown, today, started, known))

    def _page(self, page: dict, zone: ZoneInfo, s: AppointmentSummary) -> None:
        key = page["sync_key"]
        today = self._now(zone).date()
        rows = self.state.calendar_events(key)
        known = [f"{r['title']}, {r['start']}{' (all day)' if r['all_day'] else ''}" for r in rows]
        s.pages += 1
        for a in self._read(key, page["markdown"], today, known):
            slot = slot_of(a, zone)
            row = _match(a, slot, rows)
            if row:
                self._maybe_move(key, row, slot, today, s)
                continue
            if slot.start.date() < today:
                continue
            event_id = _event_id(key, a, slot)
            found = self._on_calendar(a, slot)
            if found and found.id != event_id:  # (its own: added just before a crash)
                s.existing += 1
                self.state.save_calendar_event(found.id, key, a.title, slot, "existing")
                self.state.event(key, "calendar-existing", a.title)
                continue
            event = self._retry(lambda a=a, slot=slot, i=event_id: self.client.add(
                i, _title(a), slot.start, slot.end, all_day=slot.all_day,
                location=a.location or "", description=_description(a, page),
            ))
            self.state.save_calendar_event(
                event_id, key, a.title, slot, "added" if event else "deleted"
            )
            if event:
                s.added += 1
                self.state.event(key, "calendar-added", f"{_title(a)} {slot.start.isoformat()}")

    def _maybe_move(self, key, row: dict, slot: Slot, today: date, s: AppointmentSummary) -> None:
        was = datetime.fromisoformat(row["start"])
        if row["status"] != "added" or (slot.start == was and slot.all_day == bool(row["all_day"])):
            return
        if slot.start.date() < today:
            return
        event = self._retry(lambda: self.client.get(row["event_id"]))
        if event is None:
            self.state.set_calendar_event_status(row["event_id"], "deleted")
            return
        if event.start != was or event.all_day != bool(row["all_day"]):
            self.state.event(key, "calendar-kept", f"{row['title']}: moved on the calendar")
            return
        self._retry(lambda: self.client.move(
            row["event_id"], slot.start, slot.end, slot.all_day))
        self.state.save_calendar_event(row["event_id"], key, row["title"], slot, "added")
        self.state.event(key, "calendar-moved", f"{row['title']} {slot.start.isoformat()}")
        s.moved += 1

    def _on_calendar(self, a: Appointment, slot: Slot):
        """An event already there for this appointment, whoever added it."""
        words = _words(a.title)
        for e in self._retry(lambda: self.client.events(slot.start, slot.end)):
            # A day without a time ("Dentist Jan 5") is also met by a timed event that day.
            same = e.start == slot.start and e.all_day == slot.all_day or (
                slot.all_day and e.start.date() == slot.start.date()
            )
            if same and words & _words(e.title):
                return e
        return None


def page_started(sync_key: str) -> date | None:
    """The day a page was made, which the tablet writes into its PAGEID (P20261221…)."""
    m = re.match(r"P(\d{8})", sync_key.rpartition(":")[2])
    try:
        return date.fromisoformat(m.group(1)) if m else None
    except ValueError:
        return None


def slot_of(a: Appointment, zone: ZoneInfo) -> Slot:
    """Start and end as aware times. ValueError when the reply isn't a real date or time."""
    day = date.fromisoformat(a.date)
    last = max(day, date.fromisoformat(a.end_date)) if a.end_date else day
    if not a.start_time:
        return Slot(datetime.combine(day, time(), zone),
                    datetime.combine(last + timedelta(days=1), time(), zone), True)
    if a.time_zone:
        try:
            zone = ZoneInfo(a.time_zone)
        except (KeyError, ValueError):
            pass  # not a zone name: the calendar's own
    start = datetime.combine(day, time.fromisoformat(a.start_time), zone)
    if not a.end_time:
        return Slot(start, start + DEFAULT_LENGTH, False)
    end = datetime.combine(last, time.fromisoformat(a.end_time), zone)
    if end <= start:  # past midnight
        end += timedelta(days=1)
    return Slot(start, end, False)


def _match(a: Appointment, slot: Slot, rows: list[dict]) -> dict | None:
    if a.known and 0 < a.known <= len(rows):
        return rows[a.known - 1]
    for r in rows:
        if datetime.fromisoformat(r["start"]) == slot.start and _words(r["title"]) & _words(a.title):
            return r
    return None


_COMMON = {"a", "an", "and", "at", "for", "in", "of", "on", "the", "to", "with",
           "call", "meeting", "meet", "appointment", "appt"}


def _words(title: str) -> set[str]:
    words = set(re.findall(r"\w+", title.lower()))
    return words - _COMMON or words


def _event_id(sync_key: str, a: Appointment, slot: Slot) -> str:
    key = f"{sync_key}|{slot.start.isoformat()}|{a.title.lower()}"
    return hashlib.sha256(key.encode()).hexdigest()[:40]


def _title(a: Appointment) -> str:
    return a.title if a.sure or "[?]" in a.title else f"{a.title} [?]"


def _description(a: Appointment, page: dict) -> str:
    out = f"From your notebook: “{a.line.strip()}”"
    if page["notion_page_id"]:
        out += f"\n{notion_url(page['notion_page_id'])}"
    return out + "\nAdded by InkBridge"
