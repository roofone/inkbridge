"""Google Calendar client: one calendar, shared by its owner with the service account (ADR 0016).

The same service account that reads the Supernote folder on Drive. The owner turns on the
Calendar API in that Google project and shares the calendar with the account's address ("Make
changes to events", or "See all event details" to only read), so InkBridge reaches that calendar
and no other, with no second sign-in.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

API = "https://www.googleapis.com/calendar/v3"
SCOPES = ["https://www.googleapis.com/auth/calendar.events"]


class CalendarError(RuntimeError):
    status: int | None = None  # read by sync.retry


@dataclass(frozen=True)
class CalendarEvent:
    id: str
    title: str
    start: datetime  # in the calendar's time zone; midnight for an all-day event
    end: datetime  # exclusive: an all-day event on the 5th ends at midnight on the 6th
    all_day: bool = False
    location: str = ""
    link: str = ""


class CalendarClient:
    def __init__(self, session, calendar_id: str, account: str | None = None) -> None:
        """`session` is a requests-compatible session that adds auth (AuthorizedSession)."""
        self.session = session
        self.account = account or "InkBridge's service account"
        self.url = f"{API}/calendars/{quote(calendar_id.strip(), safe='')}/events"
        self._zone: ZoneInfo | None = None

    @classmethod
    def from_service_account(
        cls, calendar_id: str, credentials_file: str | None = None,
        credentials_json: str | None = None,
    ) -> CalendarClient:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        from inkbridge.adapters.gdrive.source import parse_key

        if credentials_json:
            creds = service_account.Credentials.from_service_account_info(
                parse_key(credentials_json), scopes=SCOPES
            )
        else:
            creds = service_account.Credentials.from_service_account_file(
                credentials_file, scopes=SCOPES
            )
        return cls(AuthorizedSession(creds), calendar_id, creds.service_account_email)

    def _call(self, method: str, path: str = "", ok: tuple[int, ...] = (), **kwargs):
        resp = self.session.request(method, self.url + path, timeout=30, **kwargs)
        code = resp.status_code
        if code < 400 or code in ok:
            return resp
        if code == 403 and ("accessNotConfigured" in resp.text or "SERVICE_DISABLED" in resp.text):
            why = "the Google Calendar API is off: enable it in the service account's project"
        elif code == 403 and "rateLimit" not in resp.text:
            why = f"the calendar must be shared with {self.account} as “Make changes to events”"
        elif code == 404:
            why = f"calendar not found: check calendar_id, and share it with {self.account}"
        else:
            why = f"HTTP {code} {resp.text[:200]}"
        err = CalendarError(f"Google Calendar: {why}")
        err.status = 429 if code == 403 and "rateLimit" in resp.text else code
        raise err

    @property
    def zone(self) -> ZoneInfo:
        """The calendar's own time zone: what a handwritten "3pm" means."""
        if self._zone is None:
            body = self._call("GET", params={"maxResults": 1, "fields": "timeZone"}).json()
            self._zone = ZoneInfo(body.get("timeZone") or "UTC")
        return self._zone

    def events(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        """Events that overlap [start, end), in order, each occurrence of a repeating event on
        its own. Cancelled events and invitations the owner declined are left out."""
        out: list[CalendarEvent] = []
        token = None
        while True:
            params = {
                "timeMin": start.isoformat(), "timeMax": end.isoformat(),
                "singleEvents": "true", "orderBy": "startTime", "maxResults": 250,
            }
            if token:
                params["pageToken"] = token
            body = self._call("GET", params=params).json()
            if self._zone is None:
                self._zone = ZoneInfo(body.get("timeZone") or "UTC")
            out += [self._event(e) for e in body.get("items", []) if not _hidden(e)]
            token = body.get("nextPageToken")
            if not token:
                return sorted(out, key=lambda e: (e.start, not e.all_day))

    def get(self, event_id: str) -> CalendarEvent | None:
        """The event, or None if it was deleted."""
        resp = self._call("GET", f"/{event_id}", ok=(404, 410))
        if resp.status_code >= 400 or resp.json().get("status") == "cancelled":
            return None
        return self._event(resp.json())

    def add(self, event_id: str, title: str, start: datetime, end: datetime, *,
            all_day: bool = False, location: str = "", description: str = "",
            ) -> CalendarEvent | None:
        """Create an event under an ID the caller chose (0-9, a-v), so a repeated call can't
        make a second one. None when that event was added before and since deleted."""
        times = {side: {k: v for k, v in t.items() if v is not None}
                 for side, t in _times(start, end, all_day).items()}
        body = {"id": event_id, "summary": title, "description": description,
                "location": location, **times}
        resp = self._call("POST", json=body, params={"sendUpdates": "none"}, ok=(409,))
        return self.get(event_id) if resp.status_code == 409 else self._event(resp.json())

    def move(self, event_id: str, start: datetime, end: datetime, all_day: bool = False) -> None:
        self._call("PATCH", f"/{event_id}", json=_times(start, end, all_day),
                   params={"sendUpdates": "none"})

    def _event(self, e: dict) -> CalendarEvent:
        all_day = "date" in e["start"]
        return CalendarEvent(
            id=e["id"],
            title=e.get("summary") or "(no title)",
            start=self._when(e["start"]),
            end=self._when(e.get("end") or e["start"]),
            all_day=all_day,
            location=e.get("location") or "",
            link=e.get("htmlLink") or "",
        )

    def _when(self, value: dict) -> datetime:
        if "date" in value:
            return datetime.combine(date.fromisoformat(value["date"]), time(), self.zone)
        return datetime.fromisoformat(value["dateTime"]).astimezone(self.zone)


def _times(start: datetime, end: datetime, all_day: bool) -> dict:
    if all_day:
        last = max(end.date(), start.date() + timedelta(days=1))
        # null clears the other form when an event changes between timed and all-day.
        return {"start": {"date": start.date().isoformat(), "dateTime": None, "timeZone": None},
                "end": {"date": last.isoformat(), "dateTime": None, "timeZone": None}}
    return {"start": {"dateTime": start.isoformat(), "timeZone": str(start.tzinfo), "date": None},
            "end": {"dateTime": end.isoformat(), "timeZone": str(end.tzinfo), "date": None}}


def _hidden(e: dict) -> bool:
    if e.get("status") == "cancelled" or "start" not in e:
        return True
    return any(a.get("self") and a.get("responseStatus") == "declined"
               for a in e.get("attendees") or [])
