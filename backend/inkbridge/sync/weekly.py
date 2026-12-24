"""Weekly review page: everything still open, on one page for the tablet (ADR 0017).

Once a week (option `weekly_day`) InkBridge writes a Notion page with the week's calendar,
the open actions, questions and follow-ups of every notebook, and the decisions of the last
seven days. The outbox puts it in the Note folder as a notebook of its own (a PDF when
`send_to_notebooks` is off), and pen marks on it come back like on any sent page
(sync/annotations.py). `collect` then carries what changed on the weekly page to where each
item was written:

- a tick, or a line crossed out by pen, closes it: Done on the Tasks row, or "✓ " in front of
  the line in the record's Open questions / Follow-ups column. Unticking or Undo reopens it.
- corrected wording renames it.
- writing on the blank lines under "New actions" makes a new Tasks row.

Only changes made on the weekly page are carried over, by comparing it with how it last read,
so an action closed elsewhere in the meantime isn't reopened. A page or line deleted by hand
in Notion closes nothing.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from inkbridge.adapters.notion.reader import Candidate
from inkbridge.adapters.notion.review import FLAG, TABLET_LINE
from inkbridge.adapters.notion.weekly import CLOSED
from inkbridge.config import DAYS

log = logging.getLogger(__name__)

MAX_ITEMS = 60  # per section; more than this can't be reviewed on paper
BLANK_LINES = 6
KEEP_READING = 5  # weekly pages whose marks are still carried back
NEW_ACTIONS = "New actions"
NEW_NOTEBOOK = "Weekly review"  # the Notebook of actions first written on a weekly page
HINT = ("Tick what’s done. Cross out what you’re dropping. Correct wording in place. "
        "Write new actions on the blank lines.")


@dataclass
class Item:
    """One line of the page that stands for something written elsewhere."""

    kind: str  # action | questions | follow_ups | decisions | new
    text: str
    notebook: str = ""
    sources: list[str] = field(default_factory=list)  # Tasks rows or synced pages


@dataclass
class WeeklySummary:
    created: int = 0
    closed: int = 0
    reopened: int = 0
    renamed: int = 0
    added: int = 0  # new actions written on the page
    errors: int = 0
    messages: list[str] = field(default_factory=list)


def tidy(text: str) -> str:
    return " ".join(text.split())[:2000]


def same(text: str) -> str:
    """What makes two lines the same item, however the page was read this time."""
    return " ".join(re.findall(r"\w+", re.sub(r"\[\?\]|\(\?\)", " ", text.lower())))


def last_due(now: datetime, day: str, hour: int) -> datetime:
    """The latest time a page was due, at or before `now`."""
    back = (now.weekday() - DAYS.index(day)) % 7
    due = (now - timedelta(days=back)).replace(hour=hour, minute=0, second=0, microsecond=0)
    return due if due <= now else due - timedelta(days=7)


def _block(kind: str, text: str, **extra) -> dict:
    runs = [{"type": "text", "text": {"content": text}}] if text else []
    return {"object": "block", "type": kind, kind: {"rich_text": runs, **extra}}


def _clock(t: datetime) -> str:
    return t.strftime("%I:%M %p").lstrip("0").replace(":00 ", " ")


def _day(d) -> date:
    return d.date() if isinstance(d, datetime) else d


def event_line(e) -> str:
    when = _day(e.start).strftime("%a %b ") + str(_day(e.start).day)
    if e.all_day:
        last = _day(e.end) - timedelta(days=1)  # the end is exclusive
        if last > _day(e.start):
            when += f" to {last:%a %b} {last.day}"
    else:
        when += f", {_clock(e.start)} to {_clock(e.end)}"
    where = f" ({tidy(e.location)})" if e.location and "://" not in e.location else ""
    return f"{when}: {tidy(e.title)}{where}"


class Weekly:
    def __init__(self, board, state, day: str, hour: int = 5, calendar=None,
                 now: Callable[[], datetime] | None = None, notebooks: bool = False) -> None:
        self.board = board
        self.state = state
        self.day = day
        self.hour = hour
        self.calendar = calendar
        self.notebooks = notebooks  # send as a notebook, not a PDF
        self._now = now or (lambda: datetime.now().astimezone())

    # --- making the page ----------------------------------------------------------------
    def gather(self) -> dict[str, list[Item]]:
        """Open items by kind, grouped by notebook."""
        skip_ids, skip_names = self.board.left_out()
        found: dict[str, dict[tuple, Item]] = {
            k: {} for k in ("action", "questions", "follow_ups", "decisions")
        }

        def add(kind, text, notebook, source):
            text = tidy(text)
            if not text:
                return
            item = found[kind].setdefault((notebook, same(text) or text),
                                          Item(kind, text, notebook))
            item.sources.append(source)

        for a in self.board.open_actions():
            if a["notebook"] not in skip_names:
                add("action", a["text"], a["notebook"], a["id"])
        closed = {k: self.state.weekly_seen(k, done=True) for k in ("questions", "follow_ups")}
        closed["decisions"] = self.state.weekly_seen("decisions")
        week_ago = self._now() - timedelta(days=7)
        for r in self.board.margin_records():
            if r["notebook_id"] in skip_ids or r["notebook"] in skip_names:
                continue
            for kind, gone in closed.items():
                if kind == "decisions" and not _since(r["synced_at"], week_ago):
                    continue
                for line in r[kind]:
                    if line.startswith(CLOSED.strip()) or (r["id"], same(line)) in gone:
                        continue
                    add(kind, line, r["notebook"], r["id"])
        return {k: sorted(v.values(), key=lambda i: i.notebook.lower()) for k, v in found.items()}

    def _events(self, s: WeeklySummary) -> list[dict]:
        if self.calendar is None:
            return []
        start = self._now().replace(hour=0, minute=0, second=0, microsecond=0)
        out = [_block("heading_2", "This week")]
        try:
            events = self.calendar.events(start, start + timedelta(days=7))
        except Exception as exc:
            log.exception("reading the calendar failed")
            s.errors += 1
            s.messages.append(f"calendar: {exc}")
            return [*out, _block("paragraph", "The calendar couldn’t be read this time.")]
        lines = [_block("bulleted_list_item", event_line(e)) for e in events]
        return out + (lines or [_block("paragraph", "Nothing on the calendar.")])

    def compose(self, s: WeeklySummary) -> list[tuple[dict, Item | None]]:
        """The page's blocks, each with the item it stands for."""
        items = self.gather()
        out: list[tuple[dict, Item | None]] = [(_block("paragraph", HINT), None)]
        out += [(b, None) for b in self._events(s)]

        def section(title: str, found: list[Item], block: Callable[[str], dict]) -> None:
            out.append((_block("heading_2", title), None))
            if not found:
                out.append((_block("paragraph", "None."), None))
            notebook = None
            for it in found[:MAX_ITEMS]:
                if it.notebook != notebook:
                    notebook = it.notebook
                    out.append((_block("heading_3", notebook or "No notebook"), None))
                out.append((block(it.text), it))
            if len(found) > MAX_ITEMS:
                out.append((_block("paragraph", f"{len(found) - MAX_ITEMS} more in Notion."), None))

        def box(text: str) -> dict:
            return _block("to_do", text, checked=False)

        section("Open actions", items["action"], box)
        out.append((_block("heading_2", NEW_ACTIONS), None))
        out += [(box(""), Item("new", "")) for _ in range(BLANK_LINES)]
        section("Open questions", items["questions"], box)
        section("Follow-ups", items["follow_ups"], box)
        section("Decisions this week", items["decisions"],
                lambda text: _block("bulleted_list_item", text))
        return out

    def create(self, force: bool = False) -> WeeklySummary:
        """Write this week's page if it's due (or now, with `force`)."""
        s = WeeklySummary()
        now = self._now()
        meta = self.state.get_meta()
        made = meta.get("weekly_made_at")
        if not force and made and _since(made, last_due(now, self.day, self.hour)):
            return s
        content = self.compose(s)
        parent = self.board.parent(meta.get("weekly_parent_id"))
        title = f"Weekly review {now:%Y-%m-%d}"
        page_id, ids = self.board.create_page(parent, title, [b for b, _ in content])
        self.state.save_weekly_page(
            page_id, title,
            [(bid, it.kind, it.sources, it.text)
             for bid, (_, it) in zip(ids, content, strict=True) if it],
        )
        self.state.set_meta(weekly_parent_id=parent, weekly_made_at=now.isoformat())
        s.created = 1
        log.info("made %s", title)
        return s

    def to_send(self) -> list[Candidate]:
        """The latest page until it is on the tablet; it isn't sent again after that."""
        pages = self.state.weekly_pages(1)
        if not pages:
            return []
        sent = self.state.get_sent(pages[0]["page_id"])
        if sent and sent.drive_file_id:
            # A page that went out as a PDF before notebooks were on moves over, once.
            as_pdf = not sent.drive_file_id.startswith("filed:")
            if not (self.notebooks and as_pdf and not sent.target) or sent.status == "removed":
                return []
        return [Candidate(pages[0]["page_id"], pages[0]["title"], "", "weekly")]

    # --- carrying changes back ------------------------------------------------------------
    def collect(self) -> WeeklySummary:
        s = WeeklySummary()
        for page in self.state.weekly_pages(KEEP_READING):
            try:
                blocks = self.board.read_page(page["page_id"])
            except Exception as exc:
                log.exception("reading %s failed", page["title"])
                s.errors += 1
                s.messages.append(f"{page['title']}: {exc}")
                continue
            if blocks is not None:
                self._collect_page(page, blocks, s)
        return s

    def _collect_page(self, page: dict, blocks: list[dict], s: WeeklySummary) -> None:
        items = {i["block_id"]: i for i in self.state.weekly_items(page["page_id"])}
        crossed = self.state.pen_deleted(page["page_id"])
        now = {b["id"]: b for b in blocks}
        for bid, it in items.items():
            if it["kind"] in ("new", "decisions") or (bid not in now and bid not in crossed):
                continue
            self._try(s, it["text"], lambda bid=bid, it=it: self._carry(
                it, now.get(bid), bid in crossed, s))
        section = None
        for b in blocks:
            if b["type"].startswith("heading_"):
                section = b["text"]
            elif section == NEW_ACTIONS and b["type"] in ("to_do", "paragraph", "bulleted_list_item"):
                known = items.get(b["id"])
                text = tidy(b["text"])
                if (known and known["kind"] != "new") or not text or b["id"] in crossed \
                        or text.startswith(TABLET_LINE.strip()):
                    continue
                self._try(s, text, lambda b=b, text=text: self._add(page, b, text, s))

    def _try(self, s: WeeklySummary, what: str, do: Callable[[], None]) -> None:
        try:
            do()
        except Exception as exc:
            log.exception("carrying a weekly review change failed")
            s.errors += 1
            s.messages.append(f"{what[:60]}: {exc}")

    def _carry(self, it: dict, block: dict | None, crossed: bool, s: WeeklySummary) -> None:
        text = it["text"]
        if block and not crossed:
            read = tidy(block["text"])
            # An unsure tick only adds " [?]" to the line: that isn't new wording.
            if read and read not in (text, text + FLAG):
                text = read
        done = crossed or block["checked"] or not tidy(block["text"])
        renamed, turned = text != it["text"], done != bool(it["done"])
        if not (renamed or turned):
            return
        for source in it["sources"]:
            if it["kind"] == "action":
                self.board.set_action(source, done=done if turned else None,
                                      text=text if renamed else None)
            else:
                self._margin(source, it["kind"], (CLOSED if it["done"] else "") + it["text"],
                             (CLOSED if done else "") + text)
        self.state.save_weekly_item(it["block_id"], text=text, done=done)
        s.renamed += renamed
        s.closed += turned and done
        s.reopened += turned and not done

    def _margin(self, record_id: str, kind: str, old: str, new: str) -> None:
        times = self.board.set_margin_line(record_id, kind, old, new)
        key = self.state.sync_key_for(record_id)
        known = self.state.get(key) if key else None
        # Our own edit isn't a conflict; one the owner made before it still is.
        if times and known and known.notion_last_edited == times[0]:
            self.state.set_last_edited(key, times[1])

    def _add(self, page: dict, block: dict, text: str, s: WeeklySummary) -> None:
        task_id = f"weekly:{block['id']}"
        row = self.board.publisher.create_task(task_id, text, block["checked"], None, NEW_NOTEBOOK)
        if not row:
            raise RuntimeError("no Tasks database for new actions")
        self.state.save_task(task_id, "weekly", row, block["checked"])
        self.state.add_weekly_item(block["id"], page["page_id"], "action", [row], text,
                                   block["checked"])
        s.added += 1


def _since(when: str | None, start: datetime) -> bool:
    if not when:
        return False
    t = datetime.fromisoformat(when)
    if t.tzinfo is None:
        t = t.astimezone()
    return t >= start
