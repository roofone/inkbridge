"""Claude's notes written on the tablet page (ADR 0018). Everything here is synthetic."""

import io
import json
import struct
from datetime import datetime

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from inkbridge.adapters.supernote.loading import load_notebook
from inkbridge.adapters.supernote.notes_ink import (
    add_notes,
    hide_notes,
    ink_codes,
    is_note,
    page_ink,
)
from inkbridge.adapters.supernote.parser import parse_notebook
from inkbridge.adapters.supernote.rewrite import RewriteError, replace_ink
from inkbridge.adapters.supernote.strokes import (
    PAGE_H,
    PAGE_W,
    SCALE,
    SPACE_W,
    read_strokes,
    render,
    write_strokes,
)
from inkbridge.ai.notes import Note
from inkbridge.models import Transcript
from inkbridge.rendering.notestrokes import FONT_PATH, _typed, note_lines, notes_to_strokes
from inkbridge.rendering.png import render_page_png
from inkbridge.storage.state import StateStore
from inkbridge.sync.engine import SyncEngine
from inkbridge.sync.tablet_notes import TabletNotes
from tests.unit.test_cleanup import DriveNotebooks, _line, _notebook

NOTE = Note("- When is the **launch**?", "March 3, says the kick-off page.", "related",
            (("Kick-off", "https://x.test/a"),))


def _scan(nb, index=0):
    return Image.open(io.BytesIO(render_page_png(nb, index)))


def _with_notes(data, notes=(NOTE,)):
    nb = load_notebook(data)
    strokes, count = notes_to_strokes(list(notes), _scan(nb), page_ink(nb, 0))
    assert count == len(notes)
    return add_notes(data, nb.pages[0].page_id, strokes)


# --- the ink ------------------------------------------------------------------------------
def test_notes_are_added_and_can_be_left_out_again():
    data = _notebook()
    new = _with_notes(data)
    nb, was = load_notebook(new), load_notebook(data)
    before = read_strokes(was.pages[0].totalpath)
    after = read_strokes(nb.pages[0].totalpath)
    assert after[:len(before)] == before
    assert all(is_note(s) for s in after[len(before):]) and not any(map(is_note, before))
    assert (ink_codes(nb.pages[0]) != ink_codes(was.pages[0])).any()
    assert nb.pages[1].totalpath == was.pages[1].totalpath
    assert list(hide_notes(nb)) == [0]
    assert np.array_equal(ink_codes(nb.pages[0]), ink_codes(was.pages[0]))
    assert read_strokes(nb.pages[0].totalpath) == before


def test_the_page_hash_follows_only_the_owners_ink():
    new = _with_notes(_notebook())
    page = parse_notebook(new, "x.note").pages[0]

    def saved_by_tablet(change):  # the strokes changed, and the bitmap drawn again from them
        nb = load_notebook(new)
        strokes = change(read_strokes(nb.pages[0].totalpath))
        nb.pages[0].totalpath = write_strokes(strokes)
        return replace_ink(new, {page.page_id: (strokes, render(strokes))})

    fewer = parse_notebook(saved_by_tablet(lambda s: s[:-3]), "x.note")  # some notes rubbed out
    assert fewer.pages[0].content_hash == page.content_hash and fewer.noted == {page.page_id}
    more = parse_notebook(saved_by_tablet(lambda s: [*s, _line(200, 2300, 700, 9999)]), "x.note")
    assert more.pages[0].content_hash != page.content_hash
    gone = parse_notebook(
        saved_by_tablet(lambda s: [x for x in s if not is_note(x)]), "x.note")
    assert not gone.noted


def test_notes_keep_clear_of_the_owners_ink():
    nb = load_notebook(_notebook())
    ink = np.full((2560, 1920), 255, np.uint8)
    ink[100:1200, 150:1700] = 0  # writing down to 1200
    ink[2000:2200, 1500:1700] = 0  # a circled ? bottom right
    strokes, count = notes_to_strokes([NOTE] * 3, _scan(nb), Image.fromarray(ink))
    assert count == 3
    drawn = np.array(render(strokes)) < 128
    assert not (drawn & (ink == 0)).any()
    assert np.nonzero(drawn.any(axis=1))[0][0] > 1200


def test_a_full_page_takes_no_notes_and_a_tight_one_says_there_are_more():
    nb = load_notebook(_notebook())
    ink = np.zeros((2560, 1920), np.uint8)
    assert notes_to_strokes([NOTE], _scan(nb), Image.fromarray(ink)) == ([], 0)
    ink[2100:] = 255
    _, count = notes_to_strokes([NOTE] * 60, _scan(nb), Image.fromarray(ink))
    assert 0 < count < 60


def _redrawn(strokes):
    """The page as the tablet draws strokes that were moved: from the points and thickness,
    without the outline."""
    page = Image.new("L", (PAGE_W, PAGE_H), 255)
    draw = ImageDraw.Draw(page)
    for s in strokes:
        n = struct.unpack_from("<I", s.raw, s._points_at)[0]
        at = struct.unpack_from(f"<{2 * n}i", s.raw, s._points_at + 4)
        width = struct.unpack_from("<I", s.raw, 8)[0] / 100
        draw.line([((SPACE_W - x) / SCALE, y / SCALE) for y, x in zip(at[::2], at[1::2], strict=True)],
                  fill=0, width=round(width))
    return np.array(page) < 128


def _near(ink):
    return np.array(Image.fromarray(np.where(ink, 255, 0).astype(np.uint8))
                    .filter(ImageFilter.MaxFilter(5))) > 0


@pytest.mark.parametrize("size", [38, 32])
def test_the_letters_are_whole_also_when_the_tablet_draws_them_again(size):
    font = ImageFont.truetype(FONT_PATH, size)
    text = "Rentokil describes peak Qe8 @g%: ijB ftAx?"
    strokes = _typed(text, 100, 200, font, 1)
    page = Image.new("L", (PAGE_W, PAGE_H), 0)
    ImageDraw.Draw(page).text((100, 200), text, font=font, fill=255, anchor="ls")
    real = np.array(page) > 127
    for drawn in (np.array(render(strokes)) < 128, _redrawn(strokes)):
        assert (real & ~_near(drawn)).sum() < 0.005 * real.sum()  # nothing missing
        assert (drawn & ~_near(real)).sum() < 0.005 * drawn.sum()  # nothing added


def test_what_is_written_for_a_note():
    assert note_lines([NOTE]) == [
        '- "When is the launch?" March 3, says the kick-off page. (Kick-off)']


# --- the pass -----------------------------------------------------------------------------
class Asking:
    def __init__(self):
        self.pngs = []

    def transcribe(self, page, png):
        self.pngs.append(png)
        return Transcript(f"# Page {page.page_index + 1}\n\nWhen is the launch?", "test",
                          ask_notes=page.page_index == 0)


@pytest.fixture
def env(publisher):
    class Env:
        drive = DriveNotebooks(_notebook())
        state = StateStore(":memory:")
        reader = Asking()
        full = True

        def sync(self):
            return SyncEngine(self.drive, publisher, self.reader, self.state).run()

        def write(self, now="2026-12-01T10:30:00+00:00"):
            return TabletNotes(
                self.state, lambda: self.drive, lambda: self.full, 600,
                lambda: datetime.fromisoformat(now).timestamp()).run()

        def noted(self):  # what the notes pass leaves behind
            for r in self.state.db.execute("SELECT sync_key, content_hash FROM pages").fetchall():
                self.state.save_notes(r[0], "t", json.dumps([NOTE.to_dict()]))
                self.state.notes_seen(r[0], r[1])

    e = Env()
    e.drive.keep_revision = lambda fid, md5: e.kept.append(md5)
    e.kept = []
    e.sync()
    e.noted()
    return e


def test_only_the_page_that_asks_gets_them_and_it_is_not_read_again(env):
    was = env.drive.md5
    assert env.write().written == 1
    assert env.kept == [was]  # the notebook as it was is pinned first
    assert parse_notebook(env.drive.data, "x.note").noted == {
        load_notebook(env.drive.data).pages[0].page_id}
    done = env.sync()
    assert (done.updated, done.skipped, len(env.reader.pngs)) == (0, 2, 2)
    assert env.write().written == 0 and len(env.drive.writes) == 1
    assert env.state.note_counts()["on_the_tablet"] == 1


def test_waits_for_a_quiet_synced_notebook_and_full_access(env):
    assert env.write(now="2026-12-01T10:05:00+00:00").waiting == 1
    env.full = False
    assert env.write().messages
    env.full = True
    env.drive.change_during_clean = True
    assert env.write().waiting == 1
    env.drive.change_during_clean = False
    env.drive.data = _notebook(3)  # synced again first
    assert env.write().waiting == 1
    assert env.drive.writes == []


def test_the_owners_next_writing_is_read_without_the_notes(env):
    env.write()
    nb = load_notebook(env.drive.data)
    strokes = [*read_strokes(nb.pages[0].totalpath), _line(200, 2300, 700, 9999)]
    env.drive.data = replace_ink(
        env.drive.data, {nb.pages[0].page_id: (strokes, render(strokes))})
    assert env.sync().updated == 1
    seen = np.array(Image.open(io.BytesIO(env.reader.pngs[-1])).convert("L")) < 128
    own = np.array(render([s for s in strokes if not is_note(s)])) < 128
    notes = np.array(render([s for s in strokes if is_note(s)])) < 128
    assert not (seen & notes & ~own).any()
    assert (seen & own).sum() > 0.9 * own.sum()


def test_a_clean_up_does_not_take_a_page_with_notes_for_a_changed_one(env):
    from inkbridge.sync.cleanup import CleanupPass

    pass_ = CleanupPass.__new__(CleanupPass)
    pass_.state = env.state
    page_id = load_notebook(env.drive.data).pages[0].page_id
    saved = next(p.content_hash for p in parse_notebook(env.drive.data, "x.note").pages
                 if p.page_id == page_id)
    req = {"page_id": page_id, "content_hash": saved}

    def older():
        nb = load_notebook(env.drive.data)
        return pass_._is_older(nb, req, hide_notes(nb))

    assert not older()
    assert env.write().written == 1
    assert not older()  # only the notes were added
    nb = load_notebook(env.drive.data)
    strokes = [*read_strokes(nb.pages[0].totalpath), _line(200, 2300, 700, 9999)]
    env.drive.data = replace_ink(env.drive.data, {page_id: (strokes, render(strokes))})
    assert older()


def test_notes_lost_to_an_older_copy_are_written_again(env):
    env.write()
    env.drive.data = env.drive.original  # the tablet's own version won the sync
    env.sync()
    assert env.write().written == 1


def test_a_page_with_no_room_keeps_them_in_notion(env, monkeypatch):
    monkeypatch.setattr("inkbridge.sync.tablet_notes.notes_to_strokes", lambda *a: ([], 0))
    out = env.write()
    assert (out.written, out.messages, env.drive.writes) == (0, [], [])
    assert env.state.note_counts()["not_on_the_tablet"] == ["failed: no room on the page"]
    assert env.state.tablet_notes_pending() == []


def test_taking_the_mark_off_ends_it(env):
    key = env.state.tablet_notes_pending()[0]["sync_key"]
    env.state.ask_notes(key, False)
    assert env.state.tablet_notes_pending() == []


def test_other_tablets_are_refused():
    data = _notebook()
    nb = load_notebook(data)
    with pytest.raises(RewriteError):
        add_notes(data, "nope", [_line(100, 100, PAGE_W - 100, 1)])
    assert nb.pages[0].page_id != "nope"


def test_notes_stay_right_of_a_margin_column():
    nb = load_notebook(_notebook())
    scan = _scan(nb).convert("L")
    scan.paste(0, (228, 0, 231, scan.height))
    blank = Image.new("L", scan.size, 255)
    strokes, _ = notes_to_strokes([NOTE], scan, blank)
    assert min(s.bbox[0] for s in strokes) > 231
