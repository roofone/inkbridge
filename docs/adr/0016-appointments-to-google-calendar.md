# ADR 0016: Handwritten appointments to Google Calendar

Status: accepted (2026-12-23). Off until `calendar_id` is set.

## Context

The owner wants dates written in the notebooks on their calendar. Most handwritten dates are
not appointments: nearly every page carries the date it was written, and action items carry due
dates that belong in the task list.

## Decisions

**Way in.** The service account that already reads Drive, with the calendar shared to it by its
owner. No second OAuth scope or sign-in, no token to expire, and it reaches that one calendar
only. `adapters/gcalendar.py` is the only calendar client; other features read through
`runtime.build_calendar` (None when `calendar_id` is empty).

**What counts.** Only clear appointments: something attended, on a stated day. Page dates, due
dates, to-dos, repeating events and past days are left out, and so is anything doubtful. Claude
decides from the transcript already made (no second look at the image). A page with no date
beyond a bare page date isn't sent to Claude at all.

**Relative dates** ("tomorrow", "Friday") are read from the date written on the page, else from
the day the page was started, which the tablet puts in the PAGEID.

**Review by exception** (as ADR 0015). Events go straight on the calendar; a reading that may
be wrong gets " [?]" after its title. The event quotes the line and links to the Notion page.

**Once each.** `calendar_events` keeps each event with its page. The event ID is a hash of page,
start and title, so a crash between adding and saving can't add a second. An event already at
that time with a title word in common counts as the same appointment, whoever added it.

**Changes.** A new day or time on the page moves the event only if it is still where InkBridge
put it. Nothing is deleted, by a crossed-out line or otherwise: a misread page must not take an
appointment off the calendar.

## Consequences

- One Claude text call per changed page that mentions a day.
- Sharing "Make changes to events" lets the service account's key change that calendar.
- The date check that saves Claude calls knows English day and month names and numeric dates.
- A changed title or place on the page does not change the event.
