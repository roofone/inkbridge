"""Clean-up (ADR 0013): stroke format, font -> strokes, in-place page rewrite, and the pass.

Everything here is synthetic: generated strokes and a stock font, never real handwriting."""

import hashlib
import io
import math
from datetime import datetime

import numpy as np
import pytest
from PIL import Image
from supernote.notebook import load
from supernote.notebook.author import NotebookAuthor

from inkbridge.adapters.supernote import strokes as S
from inkbridge.adapters.supernote.corner_mark import take_off_mark
from inkbridge.adapters.supernote.loading import load_notebook
from inkbridge.adapters.supernote.notes_ink import ink_codes
from inkbridge.adapters.supernote.rewrite import RewriteError, replace_ink, restore_page
from inkbridge.models import NotebookFile, Transcript, split_clean_mark, split_marks
from inkbridge.rendering import handstrokes as hs
from inkbridge.storage.state import StateStore
from inkbridge.sync.cleanup import CleanupPass
from inkbridge.sync.engine import SyncEngine

with open("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "rb") as _f:
    FONT = _f.read()  # a stock font with uneven strokes: the strokes follow its centre lines


def _line(x0, y, x1, seq):
    pts = [(float(x), float(y)) for x in range(x0, x1, 4)]
    ring = [(x0 - 2.0, y - 2.0), (x1 + 2.0, y - 2.0), (x1 + 2.0, y + 2.0), (x0 - 2.0, y + 2.0)]
    return S.make_stroke(pts, ring, 4, seq)


def _notebook(pages=2) -> bytes:
    """A Manta notebook whose pages each hold one pen stroke, like the tablet writes them."""
    a = NotebookAuthor(equipment="N5", seed=3)
    for i in range(pages):
        st = [_line(200, 300 + 100 * i, 900, 1)]
        a.add_page(background="white", main_image=S.render(st))
        a._notebook.pages[-1].totalpath = S.write_strokes(st)
    return a.to_bytes()


# --- stroke format -----------------------------------------------------------------------
def test_stroke_round_trip():
    s = _line(100, 500, 400, 7)
    back = S.read_strokes(S.write_strokes([s, s]))
    assert len(back) == 2
    b = back[0]
    assert (b.pen, b.colour, b.status, b.drawn) == (16, 0, 0, True)
    assert b.thickness == 400
    assert b.bbox == (98, 498, 403, 503)
    x, y = b.points[0]
    assert abs(x - 100) < 0.2 and abs(y - 500) < 0.2
    assert b.rings[0][0] == (98.0, 498.0)


def test_read_strokes_refuses_a_mangled_block():
    raw = S.write_strokes([_line(100, 500, 400, 1)])
    with pytest.raises(S.StrokeFormatError):
        S.read_strokes(raw + b"x")
    with pytest.raises(S.StrokeFormatError):
        S.read_strokes(raw[:-200])


def test_make_stroke_refuses_points_off_the_page():
    with pytest.raises(ValueError):
        S.make_stroke([(5000.0, 10.0)], [(0, 0), (1, 0), (1, 1)], 4, 1)


def test_render_skips_erased_strokes():
    s = _line(100, 500, 400, 1)
    raw = bytearray(s.raw)
    raw[s._offsets()[0] + 8 : s._offsets()[0] + 12] = (-99).to_bytes(4, "little", signed=True)
    img = np.array(S.render([S.Stroke(bytes(raw))]))
    assert img.min() == 255
    assert np.array(S.render([s])).min() == 0


# --- font -> strokes -----------------------------------------------------------------------
def test_lines_from_markdown_drops_markup():
    lines = hs.lines_from_markdown(
        "# Title\n\n- **Ship** it\n- [ ] call <u>Sam</u>\n- [x] done\n- ◆ keep demo\n"
        "[sketch: a box]\n"
    )
    assert [(ln.text, ln.scale) for ln in lines] == [
        ("Title", 1.3), ("", 1.0), ("- Ship it", 1.0), ("[ ] call Sam", 1.0),
        ("[x] done", 1.0), ("* keep demo", 1.0),
    ]


def test_a_decision_is_drawn_with_the_asterisk_written_in_the_margin():
    lines = hs.lines_from_markdown("- ◆ ship it *today*\n- odd ◆ in text\n")
    assert [ln.text for ln in lines] == ["* ship it today", "- odd <> in text"]


def test_text_becomes_strokes_that_draw_the_text():
    strokes, page = hs.text_to_strokes("# Hello\n\nboats and oxen", FONT)
    assert len(strokes) > 10
    assert all(s.drawn for s in strokes)
    assert all(len(s.rings) == 1 for s in strokes)
    # What the strokes draw covers most of what the font draws (DejaVu's thick parts are wider
    # than one pen), and nothing far from it.
    ink = np.array(hs.layout(hs.lines_from_markdown("# Hello\n\nboats and oxen"), FONT)) > 127
    drawn = np.array(page) < 128
    assert (ink & drawn).sum() / ink.sum() > 0.75
    assert (drawn & ~ink).sum() / drawn.sum() < 0.2
    assert np.array_equal(np.array(S.render(strokes)) < 128, drawn)


def test_too_much_text_is_refused():
    with pytest.raises(hs.TooLong):
        hs.text_to_strokes("\n".join(f"line {i} " * 8 for i in range(200)), FONT)


def test_thin_gives_one_pixel_lines():
    img = np.zeros((40, 80), bool)
    img[15:25, 5:75] = True
    sk = hs.thin(img)
    assert sk.any()
    assert sk[:, 40].sum() == 1


# --- in-place rewrite --------------------------------------------------------------------
def test_replace_ink_changes_only_the_marked_page():
    data = _notebook(3)
    nb = load(io.BytesIO(data))
    target = nb.pages[1].page_id
    new_strokes, image = hs.text_to_strokes("clean", FONT)
    out = replace_ink(data, {target: (new_strokes, image)})
    after = load(io.BytesIO(out))
    assert [p.page_id for p in after.pages] == [p.page_id for p in nb.pages]
    assert after.file_id == nb.file_id
    for i in (0, 2):
        assert after.pages[i].totalpath == nb.pages[i].totalpath
        assert after.pages[i].layers[0].content == nb.pages[i].layers[0].content
    assert len(S.read_strokes(after.pages[1].totalpath)) == len(new_strokes)


def test_keep_original_adds_the_clean_page_after_it():
    a = NotebookAuthor(equipment="N5", seed=3)
    for i in range(3):
        st = [_line(200, 300 + 100 * i, 900, 1)]
        a.add_page(background="ruled", main_image=S.render(st))
        a._notebook.pages[-1].totalpath = S.write_strokes(st)
    a.add_keyword(2, "later")  # on the page after the marked one: must move with it
    data = a.to_bytes()
    nb = load(io.BytesIO(data))
    target = nb.pages[1].page_id
    new_strokes, image = hs.text_to_strokes("clean", FONT)
    after = load(io.BytesIO(replace_ink(data, {target: (new_strokes, image)},
                                        keep_original=True)))
    ids = [p.page_id for p in after.pages]
    assert len(ids) == 4 and len(set(ids)) == 4
    assert ids[:2] == [p.page_id for p in nb.pages[:2]] and ids[3] == nb.pages[2].page_id
    for old, new in ((0, 0), (1, 1), (2, 3)):  # originals untouched, the marked one too
        assert after.pages[new].totalpath == nb.pages[old].totalpath
        assert after.pages[new].layers[0].content == nb.pages[old].layers[0].content
    assert after.pages[2].style == nb.pages[1].style
    assert len(S.read_strokes(after.pages[2].totalpath)) == len(new_strokes)
    assert [after.pages[k.page_number].page_id for k in after.keywords] == [ids[3]]


def test_replace_ink_refuses_unknown_pages_and_other_tablets():
    data = _notebook(1)
    with pytest.raises(RewriteError):
        replace_ink(data, {"P-not-there": ([], Image.new("L", (1920, 2560), 255))})
    other = NotebookAuthor(equipment="N6", seed=1)
    other.add_page()
    nb = load(io.BytesIO(other.to_bytes()))
    with pytest.raises(RewriteError):
        replace_ink(other.to_bytes(), {nb.pages[0].page_id: ([], Image.new("L", (1920, 2560)))})


# --- the circled c -----------------------------------------------------------------------
def test_clean_mark_is_split_off():
    assert split_clean_mark("# Notes\n- a\n\n[clean up]\n") == ("# Notes\n- a", True)
    assert split_clean_mark("# Notes\n- a") == ("# Notes\n- a", False)


def test_prompt_asks_for_the_mark():
    from inkbridge.ai.transcriber import PROMPT

    assert "[clean up]" in PROMPT and "circle" in PROMPT


# --- the pass ----------------------------------------------------------------------------
class DriveNotebooks:
    """One notebook on 'Drive': the engine's source and the clean-up's writer in one."""

    def __init__(self, data: bytes, modified: str = "2026-12-01T10:00:00+00:00"):
        self.data = data
        self.original = data
        self.modified = modified
        self.writes: list[bytes] = []
        self.order: list[str] = []
        self.change_during_clean = False

    @property
    def md5(self):
        return hashlib.md5(self.data).hexdigest()

    def list_notebooks(self):
        return iter([NotebookFile(None, "My Notebook.note", len(self.data), 0, "drive-1", self.md5)])

    def read_bytes(self, nb):
        return self.data

    def file_state(self, file_id):
        self.order.append("check")
        if self.change_during_clean and self.order.count("check") == 2:
            return {"md5Checksum": "changed", "modifiedTime": self.modified}
        return {"md5Checksum": self.md5, "modifiedTime": self.modified}

    def download(self, file_id):
        return self.data

    def overwrite(self, file_id, data):
        self.order.append("overwrite")
        self.writes.append(data)
        self.data = data
        return {}


class MarkingTranscriber:
    def transcribe(self, page, png):
        return Transcript(f"# Page {page.page_index + 1}\n\nclean me", "test",
                          clean_up=page.page_index == 0)


def _setup(publisher, drive):
    state = StateStore(":memory:")
    SyncEngine(drive, publisher, MarkingTranscriber(), state).run()
    archived = []

    def archive(notion_id, name, data, png, untick=None):
        drive.order.append("archive")
        archived.append((notion_id, name, data, png))
        publisher.pages[notion_id]["last_edited"] = publisher._tick()
        return publisher.pages[notion_id]["last_edited"]

    publisher.archive_original = archive
    publisher.clean_requests = list
    publisher.undo_requests = list
    publisher.untick_undo = lambda nid: publisher.pages[nid]["last_edited"]
    publisher.unticked = []

    def untick_clean(nid):
        publisher.unticked.append(nid)
        return publisher.pages[nid]["last_edited"]

    publisher.untick_clean = untick_clean
    return state, archived


def _pass(state, publisher, drive, now="2026-12-01T10:30:00+00:00", full=True):
    return CleanupPass(
        state, publisher, lambda: drive, lambda: full, lambda: FONT,
        quiet_seconds=600, clock=lambda: datetime.fromisoformat(now).timestamp(),
    )


def test_marked_page_is_queued_and_cleaned_in_place(publisher):
    drive = DriveNotebooks(_notebook(2))
    before = load(io.BytesIO(drive.data))
    state, archived = _setup(publisher, drive)
    assert [r["page_index"] for r in state.pending_cleanups()] == [0]

    out = _pass(state, publisher, drive).run()
    assert (out.cleaned, out.failed) == (1, 0), out.messages
    assert drive.order == ["check", "archive", "check", "overwrite"]  # original kept first
    (_, name, zipped, png), = archived
    assert name.startswith("My Notebook p1 ") and name.endswith(".zip") and png
    import zipfile

    kept = load(io.BytesIO(zipfile.ZipFile(io.BytesIO(zipped)).read("My Notebook.note")))
    assert [x.page_id for x in kept.pages] == [before.pages[0].page_id]  # just the page
    assert kept.pages[0].totalpath == before.pages[0].totalpath
    after = load(io.BytesIO(drive.data))
    assert after.pages[1].totalpath == before.pages[1].totalpath
    assert len(S.read_strokes(after.pages[0].totalpath)) > 5
    assert state.pending_cleanups() == []
    # Our own archive write doesn't count as the owner editing the record.
    key = next(k for k, *_ in state.page_files() if k.endswith(before.pages[0].page_id))
    nid = state.get(key).notion_page_id
    assert state.get(key).notion_last_edited == publisher.pages[nid]["last_edited"]


def test_waits_while_the_notebook_is_being_written(publisher):
    drive = DriveNotebooks(_notebook(1))
    state, archived = _setup(publisher, drive)
    out = _pass(state, publisher, drive, now="2026-12-01T10:05:00+00:00").run()
    assert (out.cleaned, out.waiting) == (0, 1)
    assert not drive.writes and not archived
    assert len(state.pending_cleanups()) == 1


def test_no_write_if_the_notebook_changes_mid_clean(publisher):
    drive = DriveNotebooks(_notebook(1))
    state, archived = _setup(publisher, drive)
    drive.change_during_clean = True
    out = _pass(state, publisher, drive).run()
    assert out.cleaned == 0 and not drive.writes
    assert archived  # the original is kept either way
    assert len(state.pending_cleanups()) == 1  # tried again next time


def test_needs_full_drive_access(publisher):
    drive = DriveNotebooks(_notebook(1))
    state, _ = _setup(publisher, drive)
    out = _pass(state, publisher, drive, full=False).run()
    assert not drive.writes and "full access" in out.messages[0]


def test_illegible_text_is_not_written(publisher):
    drive = DriveNotebooks(_notebook(1))
    state, _ = _setup(publisher, drive)
    key = state.pending_cleanups()[0]["sync_key"]
    state.save_page_text(key, state.get(key).content_hash, "half [illegible] page")
    out = _pass(state, publisher, drive).run()
    assert out.failed == 1 and not drive.writes


def test_notion_box_queues_a_page(publisher):
    drive = DriveNotebooks(_notebook(2))
    state, _ = _setup(publisher, drive)
    second = next(pid for pid, p in publisher.pages.items() if p["text"].startswith("# Page 2"))
    publisher.clean_requests = lambda: [second]
    out = _pass(state, publisher, drive).run()
    assert out.requested == 1 and out.cleaned == 2


def test_sync_alone_never_writes_the_notebook(publisher):
    drive = DriveNotebooks(_notebook(1))
    _setup(publisher, drive)
    assert drive.writes == []


class DrawingLabeller:
    """Calls every group of strokes a drawing, so the page keeps its ink."""

    def __init__(self):
        self.seen = 0

    def label(self, png, transcript):
        self.seen += 1
        return [{"ids": [0], "kind": "drawing"}]

    def drawn(self, png):
        return []


def test_layout_reader_keeps_drawings_in_place(publisher):
    drive = DriveNotebooks(_notebook(1))
    before = load(io.BytesIO(drive.data))
    state, _ = _setup(publisher, drive)
    lab = DrawingLabeller()
    p = _pass(state, publisher, drive)
    p.labeller = lab
    out = p.run()
    assert (out.cleaned, out.failed) == (1, 0), out.messages
    assert lab.seen == 1
    after = load(io.BytesIO(drive.data))
    assert [s.raw for s in S.read_strokes(after.pages[0].totalpath)] == \
        [s.raw for s in S.read_strokes(before.pages[0].totalpath)]


class BrokenLabeller(DrawingLabeller):
    def label(self, png, transcript):
        raise ValueError("no JSON in the reply")


def test_unreadable_layout_fails_the_page_without_writing(publisher):
    drive = DriveNotebooks(_notebook(1))
    state, archived = _setup(publisher, drive)
    p = _pass(state, publisher, drive)
    p.labeller = BrokenLabeller()
    out = p.run()
    assert (out.cleaned, out.failed) == (0, 1)
    assert "layout" in out.messages[0]
    assert not drive.writes and not archived


def test_clean_up_only_in_listed_notebooks(publisher):
    drive = DriveNotebooks(_notebook(1))
    state, archived = _setup(publisher, drive)
    p = _pass(state, publisher, drive)
    p.notebooks = {"another notebook"}
    out = p.run()
    assert (out.cleaned, out.failed) == (0, 1)
    assert "clean_notebooks" in out.messages[0]
    assert not drive.writes and not archived and state.pending_cleanups() == []


def test_keep_original_pass_adds_a_page(publisher):
    drive = DriveNotebooks(_notebook(2))
    before = load(io.BytesIO(drive.data))
    state, _ = _setup(publisher, drive)
    p = _pass(state, publisher, drive)
    p.notebooks = {"my notebook"}
    p.keep_original = True
    out = p.run()
    assert (out.cleaned, out.failed) == (1, 0), out.messages
    after = load(io.BytesIO(drive.data))
    assert len(after.pages) == 3
    assert after.pages[0].totalpath == before.pages[0].totalpath
    assert after.pages[2].page_id == before.pages[1].page_id
    assert len(S.read_strokes(after.pages[1].totalpath)) > 5


# --- undo --------------------------------------------------------------------------------
def test_undo_mark_is_split_off():
    assert split_marks("# N\n\n[undo clean up]") == ("# N", {"[undo clean up]"})
    assert split_marks("# N\n[clean up]") == ("# N", {"[clean up]"})
    assert split_marks("# N\n[restructure]") == ("# N", {"[restructure]"})
    from inkbridge.ai.transcriber import PROMPT

    assert "[undo clean up]" in PROMPT


def _resync(publisher, drive, state):
    SyncEngine(drive, publisher, MarkingTranscriber(), state).run()


def test_undo_takes_an_added_clean_page_out_again(publisher):
    drive = DriveNotebooks(_notebook(2))
    before = load(io.BytesIO(drive.data))
    state, archived = _setup(publisher, drive)
    p = _pass(state, publisher, drive)
    p.keep_original = True
    assert p.run().cleaned == 1
    _resync(publisher, drive, state)
    added = load(io.BytesIO(drive.data)).pages[1].page_id
    key = next(k for k, *_ in state.page_files() if k.endswith(added))
    assert state.request_undo(key, "mark")

    out = p.run()
    assert (out.undone, out.failed) == (1, 0), out.messages
    after = load(io.BytesIO(drive.data))
    assert [x.page_id for x in after.pages] == [x.page_id for x in before.pages]
    for a, b in zip(before.pages, after.pages, strict=True):
        assert a.totalpath == b.totalpath
    name = archived[-1][1]
    assert name.endswith(" undo.zip")  # the notebook with the clean page is kept first
    orig_key = next(k for k, *_ in state.page_files() if k.endswith(before.pages[0].page_id))
    assert archived[-1][0] == state.get(orig_key).notion_page_id  # on the record that stays
    assert not p.run().undone  # nothing left to undo


def test_undo_puts_an_in_place_page_back_from_the_archive(publisher):
    drive = DriveNotebooks(_notebook(2))
    before = load(io.BytesIO(drive.data))
    state, archived = _setup(publisher, drive)
    p = _pass(state, publisher, drive)
    assert p.run().cleaned == 1
    assert load(io.BytesIO(drive.data)).pages[0].totalpath != before.pages[0].totalpath
    _resync(publisher, drive, state)
    files = {name: data for _, name, data, _ in archived}
    publisher.original_file = lambda nid, name: files.get(name)
    key = next(k for k, *_ in state.page_files() if k.endswith(before.pages[0].page_id))
    state.request_undo(key, "notion")

    out = p.run()
    assert (out.undone, out.failed) == (1, 0), out.messages
    after = load(io.BytesIO(drive.data))
    assert after.pages[0].totalpath == before.pages[0].totalpath
    assert after.pages[1].totalpath == before.pages[1].totalpath


def _shape(pts, seq, button=False):
    """A closed or open pen line through `pts`; `button` names it like a shape the tablet
    inserts for the plugin."""
    x, y = zip(*pts, strict=True)
    ring = [*((a + 2.0, b) for a, b in pts), *((a - 2.0, b) for a, b in reversed(pts))]
    s = S.make_stroke(list(zip(map(float, x), map(float, y), strict=True)), ring, 4, seq)
    if not button:
        return s
    raw = bytearray(s.raw)
    raw[48:58] = b"GEO_circle"
    return S.Stroke(bytes(raw))


def _circled(x, y, r, seq, button=False):
    def arc(q, a, b):
        return [(x + q * math.cos(math.radians(t)), y + q * math.sin(math.radians(t)))
                for t in range(a, b + 1, 6)]
    return [_shape(arc(r, 0, 360), seq, button), _shape(arc(r / 2, 50, 310), seq + 1, button)]


def _marked_notebook(*marks) -> bytes:
    a = NotebookAuthor(equipment="N5", seed=3)
    st = [_line(200, 300, 900, 1), *(s for m in marks for s in m)]
    a.add_page(background="white", main_image=S.render(st))
    a._notebook.pages[-1].totalpath = S.write_strokes(st)
    return a.to_bytes()


BUTTON_C = _circled(1780, 2430, 56, 10, button=True)
BUTTON_ASK = _circled(1480, 2430, 56, 20, button=True)
HAND_C = _circled(1500, 2300, 80, 30)


def _off(data, by_hand=False):
    out = take_off_mark(data, load(io.BytesIO(data)).pages[0].page_id, by_hand)
    return out and load(io.BytesIO(out)).pages[0]


def test_the_buttons_mark_is_taken_off_however_often_it_was_tapped():
    line = _marked_notebook()
    page = _off(_marked_notebook(BUTTON_C, BUTTON_C))
    assert page.totalpath == load(io.BytesIO(line)).pages[0].totalpath
    assert np.array_equal(ink_codes(page), ink_codes(load(io.BytesIO(line)).pages[0]))
    # the circled ? beside it asks for something else and stays
    assert len(S.read_strokes(_off(_marked_notebook(BUTTON_C, BUTTON_ASK)).totalpath)) == 3
    assert _off(_marked_notebook(BUTTON_ASK), by_hand=False) is None


def test_a_hand_drawn_mark_is_taken_off_only_when_it_is_the_only_circle():
    assert len(S.read_strokes(_off(_marked_notebook(HAND_C), by_hand=True).totalpath)) == 1
    assert _off(_marked_notebook(HAND_C)) is None  # the page wasn't cleaned for its mark
    other = _circled(1300, 2100, 70, 40)
    assert _off(_marked_notebook(HAND_C, other), by_hand=True) is None
    box = [_shape([(1400, 2200), (1500, 2200), (1500, 2300), (1400, 2300), (1400, 2200)], 50),
           _shape([(1430, 2240), (1450, 2270), (1480, 2220)], 51)]
    assert _off(_marked_notebook(box), by_hand=True) is None  # a ticked checkbox
    middle = _circled(900, 1200, 80, 60)
    assert _off(_marked_notebook(middle), by_hand=True) is None


class SeeingTranscriber:
    """Reads the clean-up mark when it is on the page."""

    def transcribe(self, page, png):
        ink = np.array(Image.open(io.BytesIO(png)).convert("L"))[2370:2490, 1720:1840] < 128
        return Transcript("clean me", "test", clean_up=bool(ink.any()))


def test_a_page_can_be_cleaned_again_with_the_button_after_an_undo(publisher):
    drive = DriveNotebooks(_marked_notebook(BUTTON_C))
    original = drive.data
    state, archived = _setup(publisher, drive)

    def sync():
        SyncEngine(drive, publisher, SeeingTranscriber(), state).run()

    state.db.execute("DELETE FROM cleanups")
    state.db.execute("DELETE FROM pages")
    state.db.execute("DELETE FROM files")
    sync()
    p = _pass(state, publisher, drive)
    assert p.run().cleaned == 1
    sync()
    files = {name: data for _, name, data, _ in archived}
    publisher.original_file = lambda nid, name: files.get(name)
    key = next(k for k, *_ in state.page_files())
    state.request_undo(key, "mark")
    assert p.run().undone == 1
    assert len(S.read_strokes(load(io.BytesIO(drive.data)).pages[0].totalpath)) == 1
    sync()
    assert not state.pending_cleanups()

    drive.data = original  # the button draws the same mark in the same place
    sync()
    assert len(state.pending_cleanups()) == 1
    assert p.run().cleaned == 1


def test_a_crash_fails_the_page_once(publisher, monkeypatch):
    drive = DriveNotebooks(_notebook(1))
    state, _ = _setup(publisher, drive)
    p = _pass(state, publisher, drive)

    def crash(*a, **k):
        raise TypeError("boom")

    monkeypatch.setattr(p, "_write", crash)
    out = p.run()
    assert out.failed == 1 and "boom" in out.messages[0]
    assert state.pending_cleanups() == [] and not drive.writes  # not tried at every poll


def test_undo_without_a_clean_up_fails_cleanly(publisher):
    drive = DriveNotebooks(_notebook(1))
    state, _ = _setup(publisher, drive)
    key = state.page_files()[0][0]
    state.request_undo(key, "mark")
    out = _pass(state, publisher, drive).run()
    assert any("no clean-up of this page" in m for m in out.messages)
    assert out.undone == 0


# --- restructured clean-up and unsure words ----------------------------------------------
def test_prompt_asks_for_restructure_mark_and_unsure_words():
    from inkbridge.ai.transcriber import PROMPT

    assert "[restructure]" in PROMPT and "[?]" in PROMPT


class RestructureLabeller(DrawingLabeller):
    def __init__(self, reply="# Notes\n\n## Topic\n- clean me (?)\n\n## Actions\n- [ ] call"):
        super().__init__()
        self.reply = reply
        self.given: list[str] = []

    def restructure(self, markdown, max_lines=30):
        self.given.append(markdown)
        self.max_lines = max_lines
        if not self.reply:
            raise ValueError("empty reply")
        return self.reply


class RestructureTranscriber:
    def transcribe(self, page, png):
        return Transcript("# Page 1\n\nclean me", "test", restructure=True)


def test_circled_r_queues_a_restructured_clean_up(publisher):
    drive = DriveNotebooks(_notebook(1))
    state = StateStore(":memory:")
    SyncEngine(drive, publisher, RestructureTranscriber(), state).run()
    (req,) = state.pending_cleanups()
    assert req["style"] == "restructure"


def test_restructure_box_rewrites_the_notes_top_to_bottom(publisher):
    drive = DriveNotebooks(_notebook(2))
    state, _ = _setup(publisher, drive)
    second = next(pid for pid, p in publisher.pages.items() if p["text"].startswith("# Page 2"))
    publisher.restructure_requests = lambda: [second]
    lab = RestructureLabeller()
    p = _pass(state, publisher, drive)
    p.labeller = lab
    out = p.run()
    assert (out.cleaned, out.failed) == (2, 0), out.messages
    assert lab.given == ["# Page 2\n\nclean me"]  # only page 2 is restructured
    assert lab.seen == 1  # page 1 (circled c) still keeps its layout
    after = load(io.BytesIO(drive.data))
    assert len(S.read_strokes(after.pages[1].totalpath)) > 5


def test_failed_restructure_writes_nothing(publisher):
    drive = DriveNotebooks(_notebook(1))
    state = StateStore(":memory:")
    SyncEngine(drive, publisher, RestructureTranscriber(), state).run()
    publisher.archive_original = lambda *a, **k: publisher._tick()
    publisher.clean_requests = list
    publisher.undo_requests = list
    p = _pass(state, publisher, drive)
    p.labeller = RestructureLabeller(reply="")
    out = p.run()
    assert (out.cleaned, out.failed) == (0, 1)
    assert "reorganise" in out.messages[0] and not drive.writes


def test_circled_numbers_are_drawn_even_without_the_glyph():
    from PIL import Image, ImageDraw, ImageFont

    from inkbridge.rendering.handstrokes import draw_text, text_length

    f = ImageFont.truetype(io.BytesIO(FONT), 60)
    im = Image.new("L", (400, 120), 0)
    draw_text(ImageDraw.Draw(im), (10, 10), "\u2460", f)
    assert im.getbbox() is not None and text_length("\u2460 a", f) > text_length("a", f)


def test_restructured_lines_sit_on_the_ruled_lines():
    from inkbridge.rendering.handstrokes import layout_ruled, lines_from_markdown

    rules = [300 + 100 * i for i in range(20)]
    img = layout_ruled(lines_from_markdown("# Title\n\n- one\n- two"), FONT, rules, 100.0)
    ink = np.array(img) > 127
    rows = np.nonzero(ink.any(axis=1))[0]
    # the text's bottom sits just above a rule, and nothing is written above the first rule
    assert rows.min() > 300 - 100 and any(0 < r - rows.max() < 40 for r in rules)
    assert layout_ruled(lines_from_markdown("\n".join(["- x"] * 30)), FONT, rules, 100.0) is None


def test_restructured_headings_are_bold_spaced_and_lists_hang():
    from PIL import Image as PILImage

    from inkbridge.rendering.handstrokes import layout_ruled, lines_from_markdown

    rules = [300 + 100 * i for i in range(20)]
    bold = PILImage.new("L", (S.PAGE_W, S.PAGE_H), 0)
    md = "# Title\n## Topic\n- " + " ".join(["word"] * 40)
    img = layout_ruled(lines_from_markdown(md), FONT, rules, 100.0, bold=bold)
    heavy = np.array(bold) > 127
    body = np.array(img) > 127
    assert heavy[:300].any() and not body[:300].any()  # the title is on the bold layer
    assert not (heavy | body)[300:400].any()  # a free rule above the "Topic" heading
    rows = [np.nonzero(body[r - 90 : r].any(axis=0))[0] for r in rules[3:5]]
    assert rows[1].min() > rows[0].min() + 10  # the wrapped row hangs past the bullet


def test_boxes_and_hooks_the_font_lacks_are_drawn():
    from PIL import Image as PILImage
    from PIL import ImageDraw, ImageFont

    from inkbridge.rendering.handstrokes import draw_text, text_length

    f = ImageFont.truetype(io.BytesIO(FONT), 80)
    for mark in ("[ ]", "[x]", "\u21b3"):
        im = PILImage.new("L", (300, 160), 0)
        draw_text(ImageDraw.Draw(im), (10, 10), mark, f)
        ink = np.array(im) > 127
        assert ink.any(), mark
        if mark == "[ ]":  # a square, not two brackets: ink across its top edge
            rows = ink.any(axis=1).nonzero()[0]
            assert ink[rows.min()].sum() > 20
    assert text_length("[ ] a", f) > text_length("a", f)


def test_an_undone_page_is_not_cleaned_again_by_its_old_mark(tmp_path):
    from types import SimpleNamespace

    state = StateStore(tmp_path / "s.db")
    state.record_cleaned("f:p2", "f:p1", "added", None)
    state.request_cleanup("f:p1", "h1", "mark")  # queued (page edited) before the undo ran
    state.set_cleaned_status("f:p2", "undone")
    state.drop_mark_request("f:p1")
    assert state.db.execute("SELECT COUNT(*) FROM cleanups").fetchone()[0] == 0

    engine = SyncEngine.__new__(SyncEngine)
    engine.state = state
    state.log = lambda *a: None
    marked = SimpleNamespace(clean_up=True, restructure=False, undo_clean=False)
    engine._clean_request(1, "f:p1", "h2", marked)  # edited again, circled c still there
    assert state.db.execute("SELECT COUNT(*) FROM cleanups").fetchone()[0] == 0
    bare = SimpleNamespace(clean_up=False, restructure=False, undo_clean=False)
    engine._clean_request(1, "f:p1", "h3", bare)  # the c is rubbed out ...
    engine._clean_request(1, "f:p1", "h4", marked)  # ... and drawn again
    assert state.db.execute("SELECT COUNT(*) FROM cleanups").fetchone()[0] == 1


def _titled_notebook() -> bytes:
    """Two pages; page 1 has a tablet title over its stroke and a keyword."""
    a = NotebookAuthor(equipment="N5", seed=3)
    for i in range(2):
        st = [_line(200, 300 + 100 * i, 900, 1)]
        a.add_page(background="white", main_image=S.render(st))
        a._notebook.pages[-1].totalpath = S.write_strokes(st)
    a.add_title(0, rect=(190, 280, 720, 40), level=1, source_image=S.render([_line(200, 300, 900, 1)]))
    a.add_keyword(0, "Budget", rect=(190, 280, 720, 40))
    return a.to_bytes()


def test_new_titles_and_keywords_go_on_the_rewritten_page():
    from inkbridge.adapters.supernote.rewrite import PageMarks, page_marks

    data = _titled_notebook()
    nb = load(io.BytesIO(data))
    pid = nb.pages[0].page_id
    st = [_line(300, 600, 800, 1)]
    marks = PageMarks(titles=[((290, 560, 810, 610), 2)], keywords=[("Budget", None), ("Q3", None)])
    out = load(io.BytesIO(replace_ink(data, {pid: (st, S.render(st))}, marks={pid: marks})))
    got = page_marks(out, 0)
    assert [(b[1], lvl) for b, lvl in got.titles] == [(560, 2)]
    assert sorted(k for k, _ in got.keywords) == ["Budget", "Q3"]
    assert not page_marks(out, 1).titles

    added = load(io.BytesIO(replace_ink(data, {pid: (st, S.render(st))}, keep_original=True,
                                        marks={pid: marks})))
    assert len(page_marks(added, 0).titles) == 1 and page_marks(added, 0).titles[0][0][1] == 280
    assert page_marks(added, 1).titles[0][1] == 2  # the clean copy has the new title


def test_undo_in_place_brings_the_titles_back():
    from inkbridge.adapters.supernote.rewrite import PageMarks, page_marks

    data = _titled_notebook()
    pid = load(io.BytesIO(data)).pages[0].page_id
    st = [_line(300, 600, 800, 1)]
    clean = replace_ink(data, {pid: (st, S.render(st))}, marks={pid: PageMarks()})
    assert not page_marks(load(io.BytesIO(clean)), 0).titles
    back = load(io.BytesIO(restore_page(clean, pid, data)))
    assert page_marks(back, 0).titles[0][0][1] == 280
    assert [k for k, _ in page_marks(back, 0).keywords] == ["Budget"]


def test_restructure_keywords_line_is_split_off():
    from inkbridge.sync.cleanup import split_keywords

    md, kw = split_keywords("# Plan\n- one\n\nKeywords: Budget, Q3 plan\n")
    assert kw == ["Budget", "Q3 plan"] and "Keywords" not in md
    assert split_keywords("# Plan\n- one") == ("# Plan\n- one", [])


def test_cleaning_again_rewrites_the_clean_copy_and_keeps_the_first_original(publisher):
    drive = DriveNotebooks(_notebook(2))
    state, archived = _setup(publisher, drive)
    p = _pass(state, publisher, drive)
    p.keep_original = True
    assert p.run().cleaned == 1
    _resync(publisher, drive, state)
    pages = load(io.BytesIO(drive.data)).pages
    assert len(pages) == 3
    key = next(k for k, *_ in state.page_files() if k.endswith(pages[0].page_id))
    state.request_cleanup(key, state.get(key).content_hash + "x", "notion")
    state.db.execute("UPDATE cleanups SET content_hash=? WHERE sync_key=?",
                     (state.get(key).content_hash, key))
    state.db.commit()
    out = p.run()
    assert (out.cleaned, out.failed) == (1, 0), out.messages
    again = load(io.BytesIO(drive.data)).pages
    assert [x.page_id for x in again] == [x.page_id for x in pages]  # no second copy
    assert len(archived) == 1  # the first original is the one kept
    assert publisher.unticked == [state.get(key).notion_page_id]  # or the box asks again


def test_tiny_dots_become_strokes():
    ink = np.zeros((S.PAGE_H, S.PAGE_W), dtype=bool)
    ink[100:104, 100:104] = True  # a colon's dot, thinned to a pixel or two
    ink[100:103, 300:400] = True  # a line
    strokes, _ = hs.ink_to_strokes(ink)
    assert len(strokes) == 2
    assert any(abs(s.points[0][0] - 101.5) <= 2 for s in strokes)


def test_a_title_date_goes_to_the_right_whatever_its_form():
    for md in ("# Kieth | 12/17/26", "# Kieth - 12/17/26", "# Kieth (12/17/26)", "# Kieth — 12/17/26"):
        line = hs.lines_from_markdown(md)[0]
        assert (line.text, line.date) == ("Kieth", "12/17/26"), md
    assert hs.lines_from_markdown("# Test - Undo #2")[0].date == ""
    assert [ln.text for ln in hs.lines_from_markdown("## Decisions\n\n- Stay")] == ["Decisions", "- Stay"]
    rules = list(range(300, 2400, 100))
    placed = []
    _, img = hs.text_to_strokes("# Kieth | 12/17/26\n- one", FONT, rules=rules, step=100.0,
                                left=200, placed=placed)
    ink = np.array(img) < 128
    assert ink[200:300, 1400:1800].any()  # the date sits at the right end of the title's row


def test_a_tablet_star_moves_onto_the_redrawn_star():
    from inkbridge.adapters.supernote.rewrite import PageMarks

    star = "11644,14620,12601,14319,11996,15123,11996,14116,12601,14922,1"  # as the tablet wrote it
    data = _notebook(1)
    nb = load(io.BytesIO(data))
    author = NotebookAuthor.from_notebook(nb, upgrade_signature=False)
    author._notebook.pages[0].metadata.five_star = [star]
    data = author.to_bytes()
    pid = load(io.BytesIO(data)).pages[0].page_id
    st = [_line(300, 600, 800, 1)]
    out = replace_ink(data, {pid: (st, S.render(st))}, keep_original=True,
                      marks={pid: PageMarks(stars=[(1000, 1000, 1060, 1060)])})
    pages = load(io.BytesIO(out)).pages
    assert pages[0].metadata.five_star == [star]
    nums = [int(v) for v in pages[1].metadata.five_star[0].split(",")]
    ys = [a / S.SCALE for a in nums[0:10:2]]  # pen space back to pixels
    xs = [(S.SPACE_W - b) / S.SCALE for b in nums[1:10:2]]
    assert round(min(xs)) == 1000 and round(max(xs)) == 1060
    assert round(min(ys)) == 1000 and round(max(ys)) == 1060 and nums[10] == 1


def test_a_new_title_has_a_picture_the_size_of_its_box_and_its_level():
    from supernote.notebook.decoder import RattaRleX2Decoder

    from inkbridge.adapters.supernote.rewrite import PageMarks

    data = _notebook(1)
    pid = load(io.BytesIO(data)).pages[0].page_id
    st = [_line(300, 600, 800, 1)]
    marks = PageMarks(titles=[((290, 560, 810, 640), 2)])
    out = load(io.BytesIO(replace_ink(data, {pid: (st, S.render(st))}, marks={pid: marks})))
    (title,) = out.titles
    r = title.metadata.rect
    assert (r.width, r.height) == (520, 80) and title.metadata.heading_level == 2
    raw, _, _ = RattaRleX2Decoder().decode(title.content, r.width, r.height)
    assert len(raw) == r.width * r.height


def test_restructured_stars_are_located():
    stars = []
    hs.text_to_strokes("# T\n- ⭐ big idea", FONT, rules=list(range(300, 2400, 100)), step=100.0,
                       left=200, stars=stars)
    assert len(stars) == 1 and 200 < stars[0][0] < 400


def test_the_archive_keeps_only_the_page_and_its_title():
    from inkbridge.adapters.supernote.rewrite import only_page, page_marks

    data = _titled_notebook()
    nb = load(io.BytesIO(data))
    one = load(io.BytesIO(only_page(data, nb.pages[0].page_id)))
    assert [p.page_id for p in one.pages] == [nb.pages[0].page_id]
    assert len(page_marks(one, 0).titles) == 1
    assert [k for k, _ in page_marks(one, 0).keywords] == ["Budget"]
    two = load(io.BytesIO(only_page(data, nb.pages[1].page_id)))
    assert [p.page_id for p in two.pages] == [nb.pages[1].page_id]
    assert not page_marks(two, 0).titles and not page_marks(two, 0).keywords


def test_a_keyword_the_tablet_kept_without_text_survives_the_rewrite():
    from inkbridge.adapters.supernote.rewrite import PageMarks

    data = _notebook(2)
    a = NotebookAuthor.from_notebook(load(io.BytesIO(data)), upgrade_signature=False)
    a.add_keyword(1, "Abacus", rect=(900, 1100, 300, 80))
    data = a.to_bytes()
    site = load(io.BytesIO(data)).keywords[0].metadata.site_address
    old = f"<KEYWORDSITE:{site}>".encode()
    data = data.replace(old, b"<KEYWORDSITE:" + b"0" * len(str(site)) + b">")  # no text, as the tablet does
    nb = load(io.BytesIO(data))
    assert [(k.page_number, k.content) for k in nb.keywords] == [(1, None)]
    pid = nb.pages[1].page_id
    st = [_line(300, 600, 800, 1)]
    out = load(io.BytesIO(replace_ink(data, {pid: (st, S.render(st))}, keep_original=True,
                                      marks={pid: PageMarks(keywords=[("abacus", None)])})))
    assert sorted((k.page_number, k.keyword) for k in out.keywords) == [(1, ""), (2, "abacus")]


def test_a_keyword_the_tablet_saved_with_page_0_stays_on_its_page():
    from inkbridge.adapters.supernote.loading import load_notebook
    from inkbridge.adapters.supernote.rewrite import PageMarks, page_marks

    data = _notebook(3)
    a = NotebookAuthor.from_notebook(load(io.BytesIO(data)), upgrade_signature=False)
    a.add_keyword(1, "Abacus", rect=(900, 1100, 300, 80))
    data = a.to_bytes().replace(b"<KEYWORDPAGE:2>", b"<KEYWORDPAGE:0>")  # as the tablet writes it
    assert load(io.BytesIO(data)).keywords[0].page_number == -1  # what the library reads
    nb = load_notebook(data)
    assert [k for k, _ in page_marks(nb, 1).keywords] == ["Abacus"]
    pid = nb.pages[1].page_id
    st = [_line(300, 600, 800, 1)]
    out = load_notebook(replace_ink(data, {pid: (st, S.render(st))}, keep_original=True,
                                    marks={pid: PageMarks(keywords=[("Abacus", None)])}))
    assert sorted((k.page_number, k.keyword) for k in out.keywords) == [(1, "Abacus"), (2, "Abacus")]


def test_a_keyword_on_no_page_is_left_alone_by_the_rewrite():
    from inkbridge.adapters.supernote.loading import load_notebook
    from inkbridge.adapters.supernote.rewrite import PageMarks

    data = _notebook(3)
    a = NotebookAuthor.from_notebook(load(io.BytesIO(data)), upgrade_signature=False)
    a.add_keyword(0, "Orphan", rect=(900, 1100, 300, 80))
    data = a.to_bytes().replace(b"<KEYWORDPAGE:1>", b"<KEYWORDPAGE:0>")
    data = data.replace(b"KEYWORD_0001", b"KEYWORD_0000")  # the page is lost from the index too
    nb = load_notebook(data)
    assert nb.keywords[0].page_number == -1
    pid = nb.pages[2].page_id  # the last page: its copy becomes the last page
    st = [_line(300, 600, 800, 1)]
    out = load_notebook(replace_ink(data, {pid: (st, S.render(st))}, keep_original=True,
                                    marks={pid: PageMarks()}))
    assert [(k.page_number, k.keyword) for k in out.keywords] == [(-1, "Orphan")]


def _codes(content: bytes, w: int, h: int) -> np.ndarray:
    """The RLE colour codes of a bitmap, unmapped."""
    from supernote.notebook.decoder import RattaRleX2Decoder

    d = RattaRleX2Decoder()
    base = d._create_colormap
    d._create_colormap = lambda p: {k: k for k in base(p)}
    raw, _, _ = d.decode(content, w, h)
    return np.frombuffer(raw, np.uint8).reshape(h, w)


@pytest.mark.parametrize(("style", "fill", "ink"), [("1157254", 0x9D, 0x65),
                                                    ("1201000", 0xC9, 0x61)])
def test_a_new_title_is_highlighted_in_the_page_like_the_tablet_does(style, fill, ink):
    from inkbridge.adapters.supernote.rewrite import PageMarks

    data = _notebook(1)
    pid = load(io.BytesIO(data)).pages[0].page_id
    st = [_line(300, 600, 800, 1)]
    marks = PageMarks(titles=[((290, 560, 810, 640), 2)], styles=[style])
    out = load(io.BytesIO(replace_ink(data, {pid: (st, S.render(st))}, marks={pid: marks})))
    assert out.titles[0].metadata.style == style
    layer = _codes(out.pages[0].layers[0].content, S.PAGE_W, S.PAGE_H)
    box = layer[560:640, 290:810]
    assert set(np.unique(box)) == {fill, ink}
    assert (box == fill).sum() > (box == ink).sum() > 0
    assert set(np.unique(layer[:500])) == {0x62}  # the rest of the page isn't touched


def test_only_the_marked_headings_become_tablet_titles_after_a_restructure():
    from inkbridge.adapters.supernote.rewrite import PageMarks
    from inkbridge.sync.cleanup import _tablet_headings

    transcript = ("# Test 2 12/18/26\nThis is a test.\nText should be moved up.\n"
                  "This is a heading:\n## Yellwo\nThis is a keyword: Abacus\n")
    own = PageMarks(titles=[((700, 1500, 1000, 1600), 2)], styles=["1157254"])
    heads = [("Test 2", (1,)), ("Yellow", (2,)), ("Decisions", (3,)), ("Actions", (4,))]
    assert _tablet_headings(transcript, own, 2560, heads) == [(0, (2,))]
    # Nothing that reads like the marked heading: no title rather than a wrong one.
    assert _tablet_headings(transcript, own, 2560, heads[2:]) == []
    # A page with no marked heading gets none.
    assert _tablet_headings(transcript, PageMarks(), 2560, heads) == []


def test_a_keyword_is_not_added_again_as_its_singular():
    from inkbridge.sync.cleanup import _stem

    assert _stem("arrows") == _stem("Arrow") and _stem("boxes") == _stem("box")
    assert _stem("policies") == _stem("policy") and _stem("class") != _stem("clas")


def _tall(x, y0, y1, seq):
    pts = [(float(x), float(y)) for y in range(y0, y1, 4)]
    ring = [(x - 2.0, y0 - 2.0), (x + 2.0, y0 - 2.0), (x + 2.0, y1 + 2.0), (x - 2.0, y1 + 2.0)]
    return S.make_stroke(pts, ring, 4, seq)


class SketchLabeller(RestructureLabeller):
    """A page with one written line and a tall drawing with a word beside it."""

    def label(self, png, transcript):
        self.seen += 1
        return [{"ids": [0], "kind": "text", "text": "the plan"},
                {"ids": [1], "kind": "drawing"},
                {"ids": [2], "kind": "text", "text": "Top"}]

    def restructure(self, markdown, max_lines=30, sketched=None):
        self.sketched = sketched
        return super().restructure(markdown, max_lines)


def test_a_restructure_keeps_sketches_drawn_under_the_notes(monkeypatch):
    from inkbridge.adapters.supernote.strokes import read_strokes
    from inkbridge.sync import cleanup
    from inkbridge.sync.cleanup import _add_sketches, _word_box

    monkeypatch.setattr(cleanup, "ruled_lines", lambda scan: list(range(200, 2500, 100)))

    a = NotebookAuthor(equipment="N5", seed=3)
    st = [_line(200, 300, 700, 1), _tall(900, 1200, 1700, 2), _line(1000, 1300, 1200, 3)]
    a.add_page(background="ruled", main_image=S.render(st))
    a._notebook.pages[-1].totalpath = S.write_strokes(st)
    nb = load(io.BytesIO(a.to_bytes()))
    lab = SketchLabeller(reply="# The plan\n- one point")
    p = CleanupPass.__new__(CleanupPass)
    p.labeller, p.line_rules, p.tidy = lab, 1, True
    strokes, image, _ = p._write(nb, 0, "the plan\n[sketch: a line]\nTop", FONT,
                                     style="restructure")
    assert lab.sketched == ["Top"]  # the restructure leaves the sketch's words out
    assert lab.max_lines < 20  # and has fewer lines, the sketch takes the rest
    tall = [s for s in strokes if s.bbox[3] - s.bbox[1] > 400]
    assert len(tall) == 1 and tall[0].bbox[1] < 1200  # moved up under the notes
    assert len({s.seq for s in strokes}) == len(strokes)
    assert read_strokes(S.write_strokes(strokes))
    placed = [(None, "This is a keyword: arrows", (100, 500, 1100, 560))]
    box = _word_box(placed, "Arrows")
    assert 800 < box[0] < 900 and box[2] > 1050
    assert _word_box(placed, "budget") is None
    assert _add_sketches(strokes, image, [], placed, [600, 700], 100.0) == (strokes, image)


def test_only_the_boxed_words_are_the_heading_in_the_prompt():
    from inkbridge.ai.transcriber import build_prompt
    from inkbridge.models import Heading

    page = type("Page", (), {})()
    page.headings, page.stars = [Heading(level=2, rect=(10, 10, 90, 40))], []
    page.split, page.notebook = False, "My Notebook"
    prompt = build_prompt(page)
    assert "Only the words inside the box are the heading" in prompt


def _unreadable():
    import struct

    raw = bytearray(_line(100, 100, 300, 9).raw)
    struct.pack_into("<I", raw, 0xD4, 780)  # a record laid out some other way
    return S.Stroke(bytes(raw))


def test_ink_drawn_with_a_toolbar_open_is_read_like_any_other():
    import struct

    plain = _line(100, 100, 300, 9)
    # the tablet lists the areas closed to the pen before the points
    areas = [(0, 0, 1920, 116, 0, 0), (128, 2444, 371, 116, 0, 0)]
    raw = (plain.raw[:0xD0] + struct.pack("<I", len(areas))
           + b"".join(struct.pack("<6I", *a) for a in areas) + plain.raw[0xD4:])
    s = S.read_strokes(S.write_strokes([S.Stroke(raw)]))[0]
    assert s.drawn and s.seq == plain.seq
    assert s.points == plain.points and s.rings == plain.rings
    assert s.moved(10, 20).points == plain.moved(10, 20).points
    assert s.moved(10, 20).rings == plain.moved(10, 20).rings


def test_a_stroke_record_of_another_kind_is_skipped_by_restructure_and_stops_a_clean_up():
    from inkbridge.rendering.relayout import LayoutError

    odd = _unreadable()
    assert not odd.readable and not odd.drawn
    a = NotebookAuthor(equipment="N5", seed=3)
    st = [_line(200, 300, 700, 1), _tall(900, 1200, 1700, 2)]
    a.add_page(background="white", main_image=S.render(st))
    a._notebook.pages[-1].totalpath = S.write_strokes([*st, odd])
    nb = load(io.BytesIO(a.to_bytes()))
    p = CleanupPass.__new__(CleanupPass)
    p.labeller, p.line_rules, p.tidy = SketchLabeller(reply="# The plan"), 1, True
    strokes, _, _ = p._write(nb, 0, "the plan", FONT, style="restructure")
    assert strokes  # restructured all the same
    with pytest.raises(LayoutError):
        p._write(nb, 0, "the plan", FONT, style="layout")


def test_a_wrapped_title_has_its_date_once():
    lines = hs.lines_from_markdown("# " + "A very long opening line " * 4 + "| 12/18/26")
    rows = hs._wrap(lines, FONT, 70, 1500)
    assert len(rows) > 1
    assert rows[0][0].date == "12/18/26" and not rows[0][0].cont
    assert all(r[0].date == "" and r[0].cont for r in rows[1:])


def test_the_writers_star_is_not_kept_as_a_sketch():
    from inkbridge.adapters.supernote.strokes import SCALE, SPACE_W
    from inkbridge.sync.cleanup import _overlap, _star_pixels

    def pen(x, y):
        return f"{round(y * SCALE)},{round(SPACE_W - x * SCALE)}"

    entry = ",".join([pen(750, 900), pen(920, 1060), pen(800, 980), pen(900, 920),
                      pen(760, 1050)]) + ",1"
    page = type("P", (), {})()
    page.metadata = type("M", (), {"five_star": [entry]})()
    (box,) = _star_pixels(page)
    assert abs(box[0] - 750) < 2 and abs(box[3] - 1060) < 2
    assert _overlap((748, 896, 924, 1064), box) > 0.9


def test_a_ticked_box_on_a_done_page_redoes_it_read_afresh(publisher):
    drive = DriveNotebooks(_notebook(1))
    state, _ = _setup(publisher, drive)
    (req,) = state.pending_cleanups()
    key, h = req["sync_key"], req["content_hash"]
    assert not state.request_cleanup(key, h, "notion", redo=True)  # pending: nothing to redo
    state.finish_cleanup(key, "done")
    assert not state.request_cleanup(key, h, "mark")  # the same circled c doesn't redo it

    class Fresh:
        calls = 0

        def transcribe(self, page, png):
            Fresh.calls += 1
            return Transcript("# Page 1\n\nread again", "test")

    publisher.clean_requests = lambda: [state.get(key).notion_page_id]
    p = _pass(state, publisher, drive)
    p.transcriber = Fresh()
    out = p.run()
    assert (out.requested, out.cleaned, out.failed) == (1, 1, 0), out.messages
    assert Fresh.calls == 1
    assert state.page_text(key, h) == "# Page 1\n\nread again"
    assert state.pending_cleanups() == []


class LinkedSketchLabeller(SketchLabeller):
    """As SketchLabeller, plus a small link stroke inside the sketch that Claude calls a mark."""

    def label(self, png, transcript):
        return [*super().label(png, transcript), {"ids": [3], "kind": "mark"}]


def test_a_sketch_keeps_its_words_and_links_as_drawn(monkeypatch):
    from inkbridge.sync import cleanup

    monkeypatch.setattr(cleanup, "ruled_lines", lambda scan: list(range(200, 2500, 100)))
    written = []
    real = cleanup.text_to_strokes
    monkeypatch.setattr(cleanup, "text_to_strokes",
                        lambda text, *a, **k: written.append(text) or real(text, *a, **k))
    a = NotebookAuthor(equipment="N5", seed=3)
    st = [_line(200, 300, 700, 1), _tall(900, 1200, 1700, 2), _line(1000, 1300, 1200, 3),
          _line(930, 1350, 990, 4)]
    a.add_page(background="ruled", main_image=S.render(st))
    a._notebook.pages[-1].totalpath = S.write_strokes(st)
    nb = load(io.BytesIO(a.to_bytes()))
    p = CleanupPass.__new__(CleanupPass)
    p.labeller = LinkedSketchLabeller(reply="# The plan\n- one point [?]")
    p.line_rules, p.tidy = 1, True
    strokes, _, _ = p._write(nb, 0, "the plan (?)\nTop", FONT, style="restructure")
    shapes = {tuple(round(x - s.points[0][0]) for x, _ in s.points) for s in strokes}
    for kept in st[1:]:  # the drawing, its word and the link, as the writer drew them
        assert tuple(round(x - kept.points[0][0]) for x, _ in kept.points) in shapes
    # the mark goes on the word the reading was unsure of, not the one Claude added it to
    assert written == ["# The plan [?]\n- one point"]


def test_restructured_page_shows_the_unsure_marks(monkeypatch):
    from inkbridge.sync import cleanup

    written = []
    real = cleanup.text_to_strokes
    monkeypatch.setattr(cleanup, "text_to_strokes",
                        lambda text, *a, **k: written.append(text) or real(text, *a, **k))
    nb = load(io.BytesIO(_notebook(1)))
    p = CleanupPass.__new__(CleanupPass)
    p.labeller = RestructureLabeller("# Notes [?]\n- [ ] Rumel: send the deck\nKeywords: Rumel [?]")
    p.line_rules, p.tidy = 1, True
    _, _, marks = p._write(nb, 0, "Notes\nRumel [?] sends the deck", FONT, style="restructure")
    # kept on the word the reading was unsure of (put back when lost), nowhere else
    assert [w.strip() for w in written] == ["# Notes\n- [ ] Rumel [?]: send the deck"]
    assert "Rumel" in [k for k, _ in marks.keywords]


def test_keep_unsure():
    from inkbridge.models import keep_unsure

    assert keep_unsure("met Callum (?)", "met Callum") == "met Callum [?]"
    assert keep_unsure("met Calum [?]", "met **Callum** [?].") == "met **Callum** [?]."
    assert keep_unsure("met Callum", "met Callum [?]") == "met Callum"
    assert keep_unsure("the lkae [?]", "the river") == "the river"  # corrected: no mark
    assert keep_unsure("go on [?] now", "on and on") == "on and on"  # which "on"?
    text = "- [ ] call Pat [?]\n- ? open [?]"
    assert keep_unsure(text, text) == text


def test_an_unsure_mark_never_starts_a_line():
    from inkbridge.rendering.handstrokes import _wrap, lines_from_markdown

    text = "word " * 12 + "Callum [?] " * 12
    for width in range(500, 1500, 90):
        rows = _wrap(lines_from_markdown(text), FONT, 76, width)
        assert len(rows) > 1 and not any(r[1].startswith("[?]") for r in rows)
    (line,) = lines_from_markdown("# Phil [?] | 12/17/26 [?]")
    assert (line.text, line.date) == ("Phil [?]", "12/17/26 [?]")




def test_a_link_between_two_sketches_joins_them():
    from inkbridge.rendering.relayout import Item
    from inkbridge.sync.cleanup import _join_links

    items = [Item("drawing", [0]), Item("text", [1], "New"), Item("drawing", [2]),
             Item("drawing", [3]), Item("mark", [4]), Item("drawing", [5])]
    whole = [(100, 100, 600, 500),     # arrows (one sketch)
             (120, 560, 260, 640),     # a circled word under it, in the first sketch
             (300, 760, 700, 900),     # circles (another sketch)
             (240, 630, 320, 770),     # the line linking the word to the circles
             (1700, 2300, 1800, 2400),  # the corner mark
             (1000, 100, 1100, 150)]    # something far off
    groups = _join_links(items, whole, [{0, 1}, {2}], [], 100.0)
    assert groups == [{0, 1, 2, 3}]
    star = (230, 620, 330, 780)  # the same stroke over the writer's star stays out
    assert _join_links(items, whole, [{0, 1}, {2}], [star], 100.0) == [{0, 1}, {2}]


def _slant(a, b, seq):
    n = 40
    pts = [(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n) for i in range(n + 1)]
    ring = [(x - 2.0, y - 2.0) for x, y in pts] + [(x + 2.0, y + 2.0) for x, y in pts[::-1]]
    return S.make_stroke(pts, ring, 4, seq)


def test_a_small_drawing_the_transcriber_calls_a_sketch_is_kept(monkeypatch):
    from inkbridge.sync import cleanup

    monkeypatch.setattr(cleanup, "ruled_lines", lambda scan: list(range(200, 2500, 100)))
    a = NotebookAuthor(equipment="N5", seed=3)
    st = [_line(200, 300, 700, 1), _slant((900, 1300), (1060, 1180), 2),
          _line(1080, 1180, 1200, 3)]
    a.add_page(background="ruled", main_image=S.render(st))
    a._notebook.pages[-1].totalpath = S.write_strokes(st)
    nb = load(io.BytesIO(a.to_bytes()))

    def run(transcript):
        p = CleanupPass.__new__(CleanupPass)
        p.labeller = SketchLabeller(reply="# The plan")
        p.line_rules, p.tidy = 1, True
        strokes, _, _ = p._write(nb, 0, transcript, FONT, style="restructure")
        return any(len(s.points) == len(st[1].points) for s in strokes)

    assert run("the plan\n[sketch: an arrow up to Top]\nTop")  # kept as drawn
    assert not run("the plan\nTop")  # not a sketch to the transcriber: written as text


class ArrowWordLabeller(SketchLabeller):
    """The small arrow read as part of the word it points to (a text item's drawn stroke)."""

    def label(self, png, transcript):
        return [{"ids": [0], "kind": "text", "text": "the plan"},
                {"ids": [1, 2], "kind": "text", "text": "Top", "mixed": [1]}]

    def drawn(self, png):
        return [0]


def test_a_small_arrow_drawn_beside_a_word_is_kept_when_it_is_a_sketch(monkeypatch):
    from inkbridge.sync import cleanup

    monkeypatch.setattr(cleanup, "ruled_lines", lambda scan: list(range(200, 2500, 100)))
    a = NotebookAuthor(equipment="N5", seed=3)
    st = [_line(200, 300, 700, 1), _slant((900, 1300), (1060, 1180), 2),
          _line(1080, 1180, 1200, 3)]
    a.add_page(background="ruled", main_image=S.render(st))
    a._notebook.pages[-1].totalpath = S.write_strokes(st)
    nb = load(io.BytesIO(a.to_bytes()))
    p = CleanupPass.__new__(CleanupPass)
    p.labeller = ArrowWordLabeller(reply="# The plan")
    p.line_rules, p.tidy = 1, True
    strokes, _, _ = p._write(nb, 0, "the plan\n[sketch: an arrow up to Top]\nTop", FONT,
                             style="restructure")
    assert any(len(s.points) == len(st[1].points) for s in strokes)


def test_two_small_arrows_side_by_side_are_a_sketch(monkeypatch):
    from inkbridge.sync import cleanup

    monkeypatch.setattr(cleanup, "ruled_lines", lambda scan: list(range(200, 2500, 100)))

    class TwoArrows(SketchLabeller):  # two arrows fanning out from a word on their left
        def label(self, png, transcript):
            return [{"ids": [0], "kind": "text", "text": "the plan"},
                    {"ids": [1], "kind": "drawing"}, {"ids": [2], "kind": "text", "text": "Arrows"},
                    {"ids": [3], "kind": "drawing"}]  # ink in order down the page

    a = NotebookAuthor(equipment="N5", seed=3)
    st = [_line(200, 300, 700, 1), _slant((900, 1300), (1060, 1160), 2),
          _slant((900, 1360), (1060, 1460), 3), _line(700, 1330, 880, 4)]
    a.add_page(background="ruled", main_image=S.render(st))
    a._notebook.pages[-1].totalpath = S.write_strokes(st)
    nb = load(io.BytesIO(a.to_bytes()))
    p = CleanupPass.__new__(CleanupPass)
    p.labeller = TwoArrows(reply="# The plan")
    p.line_rules, p.tidy = 1, True
    strokes, _, _ = p._write(nb, 0, "the plan\n[sketch: two arrows]", FONT,
                             style="restructure")
    assert sum(len(s.points) == len(st[1].points) for s in strokes) == 2
    # the transcriber saw no sketch: arrows and hooks beside words are written out instead
    strokes, _, _ = p._write(nb, 0, "the plan\nArrows →", FONT, style="restructure")
    assert sum(len(s.points) == len(st[1].points) for s in strokes) == 0


def test_hooks_that_start_written_lines_are_not_a_sketch(monkeypatch):
    from inkbridge.rendering.png import render_page_png
    from inkbridge.sync import cleanup

    monkeypatch.setattr(cleanup, "ruled_lines", lambda scan: list(range(200, 2500, 100)))

    class Hooks(SketchLabeller):  # two "↳" hooks, one under the other, each before a word
        def label(self, png, transcript):
            return [{"ids": [0], "kind": "text", "text": "the plan"},
                    {"ids": [1], "kind": "drawing"}, {"ids": [2], "kind": "text", "text": "cost"},
                    {"ids": [3], "kind": "drawing"}, {"ids": [4], "kind": "text", "text": "team"}]

    a = NotebookAuthor(equipment="N5", seed=3)
    st = [_line(200, 300, 700, 1), _slant((300, 1300), (410, 1410), 2),
          _line(440, 1360, 800, 3), _slant((300, 1430), (410, 1540), 4),
          _line(440, 1490, 800, 5)]
    a.add_page(background="ruled", main_image=S.render(st))
    a._notebook.pages[-1].totalpath = S.write_strokes(st)
    nb = load(io.BytesIO(a.to_bytes()))
    p = CleanupPass.__new__(CleanupPass)
    p.labeller = Hooks(reply="# The plan\n- cost\n- team")
    p.line_rules, p.tidy = 1, True
    sketches, words = p._sketches(nb, 0, Image.open(io.BytesIO(render_page_png(nb, 0))),
                                  "the plan\n↳ cost\n↳ team", FONT, 100.0, 23)
    assert sketches == [] and words == []


def test_sketches_that_dont_fit_are_dropped_smallest_kept_first(monkeypatch):
    from inkbridge.rendering.png import render_page_png
    from inkbridge.sync import cleanup

    monkeypatch.setattr(cleanup, "ruled_lines", lambda scan: list(range(200, 2500, 100)))

    class Two(SketchLabeller):  # a tall drawing and a short one
        def label(self, png, transcript):
            return [{"ids": [0], "kind": "text", "text": "the plan"},
                    {"ids": [1], "kind": "drawing"}, {"ids": [2], "kind": "drawing"}]

    a = NotebookAuthor(equipment="N5", seed=3)
    st = [_line(200, 300, 700, 1), _slant((300, 500), (500, 1800), 2),
          _slant((1200, 2000), (1500, 2300), 3)]
    a.add_page(background="ruled", main_image=S.render(st))
    a._notebook.pages[-1].totalpath = S.write_strokes(st)
    nb = load(io.BytesIO(a.to_bytes()))
    p = CleanupPass.__new__(CleanupPass)
    p.labeller = Two(reply="# The plan")
    p.line_rules, p.tidy = 1, True
    sketches, _ = p._sketches(nb, 0, Image.open(io.BytesIO(render_page_png(nb, 0))),
                              "the plan\n[sketch: a]\n[sketch: b]", FONT, 100.0, 20)
    assert len(sketches) == 1 and sketches[0][0][1] >= 1900  # only the short one fits


def test_a_heading_word_left_in_its_sentence_keeps_its_tablet_title_there():
    from inkbridge.adapters.supernote.rewrite import PageMarks
    from inkbridge.sync.cleanup import _tablet_headings

    own = PageMarks(titles=[((900, 350, 1370, 490), 2)])
    transcript = "Test 7\n\nThis is a heading:\n## Bottel\n\nKeyword: arrows"
    text = "- This is a heading: Bottle"
    placed = [(None, "Test 7", (100, 100, 400, 180)), (None, text, (100, 300, 100 + 30 * len(text), 380))]
    heads = [("Test 7", (100, 100, 400, 180))]  # the page title reads a bit like it too
    (n, box), = _tablet_headings(transcript, own, 2560, heads, placed)
    assert n == 0
    at = text.index("Bottle")
    assert abs(box[0] - (100 + 30 * at - 6)) <= 1 and box[2] >= 100 + 30 * (at + 6)
    assert box[1] < 300 and box[3] > 380


def test_a_page_of_a_split_notebook_is_cleaned_and_undone_on_its_section(publisher):
    from inkbridge.sync.selection import Selection

    drive = DriveNotebooks(_notebook(2))
    before = load(io.BytesIO(drive.data))
    _, archived = _setup(publisher, drive)  # the fake Notion; state made split below
    state = StateStore(":memory:")
    SyncEngine(drive, publisher, MarkingTranscriber(), state,
               split=Selection.from_strings("My Notebook")).run()
    [req] = state.pending_cleanups()
    section = req["record_key"]
    assert "#" in section and req["page_index"] == 0

    p = _pass(state, publisher, drive)
    out = p.run()
    assert (out.cleaned, out.failed) == (1, 0), out.messages
    assert archived[-1][0] == state.get(section).notion_page_id
    # our own write on the section record isn't taken for the owner's edit
    nid = state.get(section).notion_page_id
    assert state.get(section).notion_last_edited == publisher.pages[nid]["last_edited"]
    assert load(io.BytesIO(drive.data)).pages[0].totalpath != before.pages[0].totalpath

    SyncEngine(drive, publisher, MarkingTranscriber(), state,  # the cleaned page syncs back
               split=Selection.from_strings("My Notebook")).run()
    files = {name: data for _, name, data, _ in archived}
    publisher.original_file = lambda nid, name: files.get(name)
    assert state.request_undo(req["sync_key"], "mark")
    out = p.run()
    assert (out.undone, out.failed) == (1, 0), out.messages
    assert load(io.BytesIO(drive.data)).pages[0].totalpath == before.pages[0].totalpath


def test_a_redo_puts_the_original_back_and_cleans_it_again_from_its_mark(publisher):
    from inkbridge.sync.selection import Selection

    drive = DriveNotebooks(_notebook(2))
    before = load(io.BytesIO(drive.data))
    _, archived = _setup(publisher, drive)
    state = StateStore(":memory:")
    split = Selection.from_strings("My Notebook")
    SyncEngine(drive, publisher, MarkingTranscriber(), state, split=split).run()
    [req] = state.pending_cleanups()
    p = _pass(state, publisher, drive)
    assert p.run().cleaned == 1
    cleaned = load(io.BytesIO(drive.data)).pages[0].totalpath
    SyncEngine(drive, publisher, MarkingTranscriber(), state, split=split).run()
    state.finish_cleanup(req["sync_key"], "done")  # the fake reads a mark on every page

    record = state.get(req["record_key"]).notion_page_id
    assert state.page_on_record(record, 1) == req["sync_key"]
    assert state.page_on_record(record, 9) is None
    files = {name: data for _, name, data, _ in archived}
    publisher.original_file = lambda nid, name: files.get(name)
    assert state.request_undo(req["sync_key"], "redo")
    out = p.run()
    assert (out.undone, out.failed) == (1, 0), out.messages
    assert load(io.BytesIO(drive.data)).pages[0].totalpath == before.pages[0].totalpath

    # the page as written comes back with its mark, which asks for the clean-up again
    SyncEngine(drive, publisher, MarkingTranscriber(), state, split=split).run()
    [again] = state.pending_cleanups()
    assert again["sync_key"] == req["sync_key"]
    out = p.run()
    assert (out.cleaned, out.failed) == (1, 0), out.messages
    assert load(io.BytesIO(drive.data)).pages[0].totalpath == cleaned


def test_a_failed_clean_up_is_tried_again_with_a_fresh_reading(publisher):
    drive = DriveNotebooks(_notebook(2))
    state, _ = _setup(publisher, drive)
    [req] = state.pending_cleanups()
    key = req["sync_key"]
    state.save_page_text(key, req["content_hash"], "# Notes\n- expo R[illegible]")
    p = _pass(state, publisher, drive)
    assert (p.run().failed, state.pending_cleanups()) == (1, [])
    assert not state.retry_cleanup("nope")
    assert state.retry_cleanup(key)
    [again] = state.pending_cleanups()
    assert again["retranscribe"] == 1
def test_ticking_a_split_section_record_asks_for_a_page_mark_instead(publisher):
    from inkbridge.sync.selection import Selection

    drive = DriveNotebooks(_notebook(1))
    _, _ = _setup(publisher, drive)
    state = StateStore(":memory:")
    SyncEngine(drive, publisher, MarkingTranscriber(), state,
               split=Selection.from_strings("My Notebook")).run()
    state.db.execute("DELETE FROM cleanups")
    section = next(k for k, *_ in state.page_files() if "#" in k)
    publisher.restructure_requests = lambda: [state.get(section).notion_page_id]
    out = _pass(state, publisher, drive).run()
    assert out.requested == 0 and state.pending_cleanups() == []


class BigArrowWordLabeller(RestructureLabeller):
    """A written line, then a word with a big curved arrow drawn as part of it."""

    def label(self, png, transcript):
        self.seen += 1
        return [{"ids": [0], "kind": "text", "text": "the plan"},
                {"ids": [1, 2], "kind": "text", "text": "Collab", "mixed": [1]}]

    def drawn(self, png):
        return [0]

    def restructure(self, markdown, max_lines=30, sketched=None):
        return super().restructure(markdown, max_lines)


def test_a_word_with_a_big_arrow_is_rewritten_when_the_transcriber_saw_no_sketch(monkeypatch):
    from inkbridge.sync import cleanup

    monkeypatch.setattr(cleanup, "ruled_lines", lambda scan: list(range(200, 2500, 100)))
    a = NotebookAuthor(equipment="N5", seed=3)
    st = [_line(200, 300, 700, 1), _tall(900, 1200, 1700, 2), _line(1000, 1300, 1200, 3)]
    a.add_page(background="ruled", main_image=S.render(st))
    a._notebook.pages[-1].totalpath = S.write_strokes(st)
    nb = load(io.BytesIO(a.to_bytes()))
    lab = BigArrowWordLabeller(reply="# The plan\n- Rode -> Collab ->")
    p = CleanupPass.__new__(CleanupPass)
    p.labeller, p.line_rules, p.tidy = lab, 1, True
    strokes, _, _ = p._write(nb, 0, "the plan\nRode → Collab →", FONT, style="restructure")
    assert not any(s.bbox[3] - s.bbox[1] > 400 for s in strokes)  # no ink kept as drawn
    # with a sketch the transcriber saw, the same word and arrow are kept as drawn
    strokes, _, _ = p._write(nb, 0, "the plan\n[sketch: an arrow to Collab]\nCollab", FONT,
                             style="restructure")
    assert any(s.bbox[3] - s.bbox[1] > 400 for s in strokes)


def test_restructure_leaves_out_crossed_out_lines_and_no_marks_are_drawn():
    seen = []

    class Labeller:
        def restructure(self, markdown, max_lines=30, **kw):
            seen.append(markdown)
            return markdown

    p = CleanupPass(None, None, lambda: None, lambda: False, lambda: FONT, labeller=Labeller())
    p._sketches = lambda *a: ([], [])
    p._write(load_notebook(_notebook(1)), 0, "# T\n\n- keep\n- ~~gone~~", FONT, "restructure")
    assert seen == ["# T\n\n- keep"]
