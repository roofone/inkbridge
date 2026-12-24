import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from inkbridge.adapters.gcalendar import CalendarClient, CalendarError, CalendarEvent
from inkbridge.ai.appointments import Appointment, ClaudeAppointmentReader, may_have_appointment
from inkbridge.storage.state import StateStore
from inkbridge.sync.appointments import AppointmentSync, page_started, slot_of

ZONE = ZoneInfo("America/Los_Angeles")
NOW = datetime(2026, 12, 23, 12, tzinfo=ZONE)
KEY = "F1:P20261223090000000001abc"


class FakeCalendar:
    zone = ZONE

    def __init__(self):
        self.items: dict[str, CalendarEvent] = {}
        self.deleted: set[str] = set()
        self.descriptions: dict[str, str] = {}

    def events(self, start, end):
        return [e for e in self.items.values() if e.start < end and e.end > start]

    def get(self, event_id):
        return self.items.get(event_id)

    def add(self, event_id, title, start, end, *, all_day=False, location="", description=""):
        if event_id in self.deleted:
            return None
        self.items[event_id] = CalendarEvent(event_id, title, start, end, all_day, location)
        self.descriptions[event_id] = description
        return self.items[event_id]

    def move(self, event_id, start, end, all_day=False):
        e = self.items[event_id]
        self.items[event_id] = CalendarEvent(e.id, e.title, start, end, all_day)

    def delete(self, event_id):
        del self.items[event_id]
        self.deleted.add(event_id)


class FakeReader:
    def __init__(self, *found):
        self.found = list(found)
        self.calls = []

    def read(self, text, today, started, known):
        self.calls.append((text, today, started, known))
        if isinstance(self.found, Exception):
            raise self.found
        return self.found


def page(key, **kw):
    file_id, _, page_id = key.partition(":")
    return SimpleNamespace(**{
        "sync_key": key, "notebook_file_id": file_id, "page_id": page_id, "page_index": 0,
        "notebook_rel_path": "My Notebook.note", "content_hash": "h", "meta_hash": "m", **kw})


@pytest.fixture
def state(tmp_path):
    st = StateStore(tmp_path / "s.db")
    st.upsert(page(KEY), "aaaa-1", None, "claude")
    st.save_page_text(KEY, "h", "Dentist Jan 5, 2pm")
    return st


def sync(state, reader, calendar=None):
    return AppointmentSync(calendar or FakeCalendar(), reader, state, retry_delay=0,
                           now=lambda zone: NOW)


DENTIST = Appointment("Dentist", "2027-01-05", start_time="14:00", line="Dentist Jan 5, 2pm")


def test_adds_once_with_link_and_skips_unchanged_pages(state):
    cal, reader = FakeCalendar(), FakeReader(DENTIST)
    s = sync(state, reader, cal)
    assert s.run().added == 1
    (e,) = cal.items.values()
    assert (e.title, e.start, e.end - e.start) == (
        "Dentist", datetime(2027, 1, 5, 14, tzinfo=ZONE), timedelta(hours=1))
    assert "Dentist Jan 5, 2pm" in cal.descriptions[e.id]
    assert "https://www.notion.so/aaaa1" in cal.descriptions[e.id]
    assert reader.calls[0][2] == date(2026, 12, 23)  # the page's own day
    s.run()
    assert len(reader.calls) == 1
    # the page changes, the appointment doesn't
    state.save_page_text(KEY, "h2", "Dentist Jan 5, 2pm\nmore notes")
    assert s.run().added == 0
    assert len(cal.items) == 1
    assert reader.calls[1][3] == ["Dentist, 2027-01-05T14:00:00-08:00"]


def test_moves_with_the_page_unless_moved_or_deleted_on_the_calendar(state):
    cal, reader = FakeCalendar(), FakeReader(DENTIST)
    s = sync(state, reader, cal)
    s.run()
    (eid,) = cal.items

    def rewrite(n, time):
        reader.found = [Appointment("Dentist visit", "2027-01-05", start_time=time, known=1)]
        state.save_page_text(KEY, f"h{n}", f"Dentist Jan 5, {time}")
        return s.run()

    assert rewrite(1, "15:00").moved == 1
    assert cal.items[eid].start.hour == 15
    cal.move(eid, NOW + timedelta(days=3), NOW + timedelta(days=3, hours=1))
    assert rewrite(2, "16:00").moved == 0  # the owner's change stays
    assert cal.items[eid].start == NOW + timedelta(days=3)
    cal.delete(eid)
    out = rewrite(3, "17:00")
    assert (out.moved, out.added, cal.items) == (0, 0, {})


def test_leaves_events_already_there_and_past_days(state):
    cal = FakeCalendar()
    at = datetime(2027, 1, 5, 14, tzinfo=ZONE)
    cal.items["theirs"] = CalendarEvent("theirs", "Dentist: cleaning", at, at + timedelta(hours=1))
    trip = Appointment("Dentist", "2027-01-05")  # the same visit, no time written
    past = Appointment("Lunch", "2026-12-20", start_time="12:00")
    out = sync(state, FakeReader(DENTIST, trip, past), cal).run()
    assert (out.added, out.existing) == (0, 2)
    assert list(cal.items) == ["theirs"]


def test_same_time_different_title_is_added(state):
    cal = FakeCalendar()
    at = datetime(2027, 1, 5, 14, tzinfo=ZONE)
    cal.items["x"] = CalendarEvent("x", "Call with Sam", at, at + timedelta(hours=1))
    call = Appointment("Call with Pat", "2027-01-05", start_time="14:00", sure=False)
    assert sync(state, FakeReader(call), cal).run().added == 1
    assert {e.title for e in cal.items.values()} == {"Call with Sam", "Call with Pat [?]"}


def test_crash_after_adding_does_not_add_twice(state):
    cal, reader = FakeCalendar(), FakeReader(DENTIST)
    save = state.save_calendar_event
    state.save_calendar_event = lambda *a: (_ for _ in ()).throw(RuntimeError("crash"))
    assert sync(state, reader, cal).run().errors == 1
    state.save_calendar_event = save
    sync(state, reader, cal).run()
    assert len(cal.items) == 1
    assert state.calendar_counts() == {"added": 1}


def test_failures_retry_but_a_nonsense_reply_does_not(state):
    reader = FakeReader()
    reader.found = RuntimeError("down")
    s = sync(state, reader)
    assert s.run().errors == 1
    s.run()
    assert len(reader.calls) == 2
    s.run()
    assert len(reader.calls) == 2  # failing still: tried less and less often
    s.backoff.clock = lambda: float("inf")
    reader.found = [Appointment("X", "not a date")]
    assert s.run().errors == 1
    assert s.run().errors == 0
    assert len(reader.calls) == 3


def test_bare_page_dates_are_not_sent_to_claude(state):
    state.save_page_text(KEY, "h", "# 12/23/26\nJust notes about the 3 options")
    reader = FakeReader(DENTIST)
    sync(state, reader).run()
    assert not reader.calls
    assert may_have_appointment("lunch Tues")
    assert may_have_appointment("review on 1/7")
    assert not may_have_appointment("12/21/26\n**12/21**")


def test_unshared_calendar_stops_before_claude_is_paid(state):
    class Unshared(FakeCalendar):
        @property
        def zone(self):
            raise CalendarError("share it")

    reader = FakeReader(DENTIST)
    with pytest.raises(CalendarError):
        sync(state, reader, Unshared()).run()
    assert not reader.calls


def test_split_notebook_pages_link_to_their_section(tmp_path):
    st = StateStore(tmp_path / "s.db")
    st.save_notebook("F1", "row-1", "x")
    st.upsert(page(KEY + "#0"), "sec-1", None, "sections")
    other = "F1:P20261224000000000001abc"
    st.save_transcript(KEY, "h", "# A\nDentist Jan 5", "claude")
    st.save_transcript(other, "h", "Dentist Jan 6", "claude")
    links = {r["sync_key"]: r["notion_page_id"] for r in st.unread_for_calendar()}
    assert links == {KEY: "sec-1", other: "row-1"}


def test_moved_page_keeps_its_events(state):
    sync(state, FakeReader(DENTIST)).run()
    new = page("F2:" + KEY.partition(":")[2])
    state.rekey(KEY, new)
    assert not state.unread_for_calendar()
    assert len(state.calendar_events(new.sync_key)) == 1


def test_slots():
    def slot(**kw):
        return slot_of(Appointment("X", "2027-02-03", **kw), ZONE)

    trip = slot(end_date="2027-02-05")
    assert trip.all_day and trip.end == datetime(2027, 2, 6, tzinfo=ZONE)
    party = slot(start_time="20:00", end_time="01:00")
    assert party.end - party.start == timedelta(hours=5)
    et = slot(start_time="09:00", time_zone="America/New_York")
    assert et.start == datetime(2027, 2, 3, 6, tzinfo=ZONE)
    assert slot(start_time="09:00", time_zone="nowhere").start.tzinfo == ZONE
    assert page_started("F1:index-3") is None


class Session:
    """Scripted responses; records the requests."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def request(self, method, url, **kw):
        self.requests.append((method, url, kw))
        code, body = self.replies.pop(0)
        return SimpleNamespace(status_code=code, text=json.dumps(body), json=lambda: body)


def _item(i, start, **kw):
    return {"id": i, "summary": i, "start": start, "end": start, **kw}


def test_client_reads_events_in_the_calendars_zone():
    session = Session(
        (200, {"timeZone": "America/Los_Angeles", "nextPageToken": "n", "items": [
            _item("late", {"dateTime": "2027-01-05T23:00:00Z"}),
            _item("no", {"date": "2027-01-05"},
                  attendees=[{"self": True, "responseStatus": "declined"}])]}),
        (200, {"timeZone": "America/Los_Angeles", "items": [_item("day", {"date": "2027-01-05"})]}),
    )
    c = CalendarClient(session, "me@example.com")
    day, late = c.events(NOW, NOW + timedelta(days=20))
    assert (day.id, day.all_day, day.start) == ("day", True, datetime(2027, 1, 5, tzinfo=ZONE))
    assert (late.id, late.start.hour, str(late.start.tzinfo)) == ("late", 15, str(ZONE))
    assert "me%40example.com" in session.requests[0][1]
    assert session.requests[1][2]["params"]["pageToken"] == "n"


def test_client_add_is_repeatable_and_errors_say_what_to_do():
    gone = {"status": "cancelled", "id": "e"}
    start = datetime(2027, 1, 5, tzinfo=ZONE)
    session = Session((409, {}), (200, gone),
                      (403, {"error": {"errors": [{"reason": "accessNotConfigured"}]}}),
                      (404, {}))
    c = CalendarClient(session, "me@example.com", "robot@example.com")
    assert c.add("e", "Trip", start, start + timedelta(days=2), all_day=True) is None
    sent = session.requests[0][2]["json"]
    assert (sent["start"], sent["end"]) == ({"date": "2027-01-05"}, {"date": "2027-01-07"})
    with pytest.raises(CalendarError, match="API is off"):
        c.get("e2")
    with pytest.raises(CalendarError, match="robot@example.com"):
        c.events(start, start)


def test_reader_fills_the_prompt_and_parses_the_reply():
    seen = {}

    def create(**kw):
        seen.update(kw)
        reply = {"appointments": [{
            "title": "Dentist", "date": "2027-01-05", "end_date": None, "start_time": "14:00",
            "end_time": None, "time_zone": None, "location": None, "line": "x", "sure": True,
            "known": None}]}
        return SimpleNamespace(stop_reason="end_turn", content=[
            SimpleNamespace(type="text", text=json.dumps(reply))])

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    reader = ClaudeAppointmentReader(client=client, preferences=lambda: "I write 7 with a bar")
    (a,) = reader.read("Dentist {Jan 5}", date(2026, 12, 23), date(2026, 12, 20), ["Lunch, noon"])
    assert a.title == "Dentist" and a.start_time == "14:00"
    prompt = seen["messages"][0]["content"]
    for part in ("Wednesday 2026-12-23", "Sunday 2026-12-20", "1. Lunch, noon", "{Jan 5}",
                 "I write 7 with a bar"):
        assert part in prompt


def test_preview_works_without_a_calendar_and_writes_nothing(state):
    out = AppointmentSync(None, FakeReader(DENTIST), state).preview(KEY, "x")
    assert out[0]["title"] == "Dentist"
    assert state.calendar_counts() == {}
