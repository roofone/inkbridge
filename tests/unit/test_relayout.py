"""Clean-up keeping the layout (ADR 0013): grouping, reading Claude's labels safely, and
writing each line where it was. Synthetic strokes and a stock font only."""

import io

import numpy as np
import pytest
from PIL import Image

from inkbridge.adapters.supernote import strokes as S
from inkbridge.rendering import relayout as R

with open("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "rb") as _f:
    FONT = _f.read()


def _box(x0, y0, x1, y1, seq, w=4):
    """A rectangle drawn as one stroke: an outer ring and an inner ring."""
    pts = [(float(x0), float(y0)), (float(x1), float(y0)), (float(x1), float(y1)), (float(x0), float(y1))]
    outer = [(x0 - w, y0 - w), (x1 + w, y0 - w), (x1 + w, y1 + w), (x0 - w, y1 + w)]
    inner = [(x0 + w, y0 + w), (x1 - w, y0 + w), (x1 - w, y1 - w), (x0 + w, y1 - w)]
    s = S.make_stroke(pts, [tuple(map(float, p)) for p in outer], 2 * w, seq)
    # add the inner ring: rebuild the ring block with two rings
    raw = bytearray(s.raw)
    _, q = s._offsets()
    import struct

    tail = raw[q + 4 + 4 + 8 * len(outer):]
    block = struct.pack("<I", 2)
    for ring in (outer, inner):
        block += struct.pack("<I", len(ring)) + b"".join(struct.pack("<2f", x, y) for x, y in ring)
    return S.Stroke(bytes(raw[:q]) + block + bytes(tail))


def _word_strokes(text, x, y, size, seq0=1, angle=0.0):
    """Strokes writing `text` at (x, y), as a stand-in for handwriting."""
    from PIL import ImageDraw, ImageFont

    from inkbridge.rendering.handstrokes import ink_to_strokes

    f = ImageFont.truetype(io.BytesIO(FONT), size)
    img = Image.new("L", (S.PAGE_W, S.PAGE_H), 0)
    tmp = Image.new("L", (round(f.getlength(text)) + 40, size * 2), 0)
    ImageDraw.Draw(tmp).text((20, 0), text, font=f, fill=255)
    tmp = tmp.rotate(-angle, expand=True, resample=Image.BICUBIC)
    img.paste(255, (x, y), tmp.point(lambda v: 255 if v > 127 else 0))
    strokes, _ = ink_to_strokes(np.array(img) > 127, first_seq=seq0)
    return strokes


def test_render_leaves_the_inside_of_a_box_white():
    page = np.array(S.render([_box(400, 400, 600, 600, 1)]))
    assert page[500, 500] == 255 and page[400, 500] == 0


def test_group_keeps_words_apart_and_lines_apart():
    a = _word_strokes("ab", 300, 400, 80)
    b = _word_strokes("cd", 900, 400, 80, seq0=50)
    c = _word_strokes("ef", 300, 700, 80, seq0=90)
    groups = R.group(a + b + c)
    assert len(groups) == 3
    assert sorted(len(g) for g in groups) == sorted([len(a), len(b), len(c)])


class FakeLabeller:
    def __init__(self, items, drawn=()):
        self.items, self._drawn, self.calls = items, list(drawn), []

    def label(self, png, transcript):
        self.calls.append(("label", Image.open(io.BytesIO(png)).size))
        return self.items

    def drawn(self, png):
        self.calls.append(("drawn", None))
        return self._drawn


def _scan(strokes):
    """A ruled page with the strokes on it."""
    img = S.render(strokes).convert("L")
    d = np.array(img)
    for y in range(300, S.PAGE_H - 100, 95):
        d[y, 200:S.PAGE_W - 60] = np.minimum(d[y, 200:S.PAGE_W - 60], 150)
    return Image.fromarray(d)


def test_unlabelled_ink_is_kept_and_a_mark_outside_the_corner_is_not_removed():
    words = _word_strokes("hello", 300, 400, 80)
    arrow = [S.make_stroke([(300.0, 900.0), (800.0, 900.0)],
                           [(298.0, 896.0), (802.0, 896.0), (802.0, 904.0), (298.0, 904.0)], 4, 99)]
    strokes = words + arrow
    lab = FakeLabeller([{"ids": [0], "kind": "text", "text": "hello"},
                        {"ids": [1], "kind": "mark"}, {"ids": [7, "x"], "kind": "text"}])
    items = R.read_layout(strokes, _scan(strokes), "hello", lab)
    kinds = {it.kind for it in items}
    assert "mark" not in kinds  # the arrow isn't in the corner, so it stays
    assert sum(len(it.strokes) for it in items) == len(strokes)  # every stroke accounted for
    assert lab.calls[0] == ("label", (960, 1280))


def test_a_text_item_over_two_lines_is_split():
    a = _word_strokes("one two", 300, 400, 80)
    b = _word_strokes("three", 300, 600, 80, seq0=80)
    lab = FakeLabeller([{"ids": [0, 1, 2], "kind": "text", "text": "one two three"}])
    strokes = a + b
    items = R.read_layout(strokes, _scan(strokes), "one two three", lab)
    texts = [it.text for it in items if it.kind == "text"]
    assert len(texts) == 2 and " ".join(texts) == "one two three"


def test_relayout_writes_lines_in_place_keeps_drawings_and_drops_the_mark():
    words = _word_strokes("hello", 300, 380, 90)
    box = [_box(150, 395, 220, 465, 500)]
    mark = _word_strokes("c", 1600, 2250, 90, seq0=600)
    strokes = words + box + mark
    scan = _scan(strokes)
    lab = FakeLabeller([])
    groups = R.group(strokes)
    kinds = [{"ids": [k for k, g in enumerate(groups) if g[0] < len(words)], "kind": "text",
              "text": "hello"}]
    for g in groups:
        if g[0] < len(words):
            continue
        elif g[0] < len(words) + 1:
            kinds.append({"ids": [groups.index(g)], "kind": "drawing"})
        else:
            kinds.append({"ids": [groups.index(g)], "kind": "mark"})
    lab.items = kinds
    items = R.read_layout(strokes, scan, "hello", lab)
    new, page = R.relayout(strokes, items, FONT, scan)
    raws = {s.raw for s in new}
    assert box[0].raw in raws  # drawing kept byte for byte
    assert not any(m.raw in raws for m in mark)  # mark gone
    ink = np.array(page) < 128
    ink[380:480, 140:240] = False  # leave out the box
    ys, xs = np.nonzero(ink)
    assert abs(xs.min() - 300) < 40  # same left edge
    assert 330 < ys.mean() < 480  # same line
    assert not ink[2000:, 1400:].any()  # nothing left in the corner
    seqs = [s.seq for s in new]
    assert len(set(seqs)) == len(seqs)  # new strokes don't reuse kept strokes' numbers


def test_turned_writing_stays_turned():
    words = _word_strokes("slanted words here", 300, 600, 80, angle=20)
    scan = _scan(words)
    ids = list(range(len(R.group(words))))
    lab = FakeLabeller([{"ids": ids, "kind": "text", "text": "slanted words here",
                         "angle": 20}])
    items = R.read_layout(words, scan, "slanted words here", lab)
    assert len(items) >= 1
    _, page = R.relayout(words, [i for i in items if i.kind == "text"], FONT, scan)
    angle = R._slope(np.array(page) < 128)
    assert abs(angle - 20) < 6, angle
    # read as level writing that drifted: tidy writes it level
    lab = FakeLabeller([{"ids": ids, "kind": "text", "text": "slanted words here"}])
    items = R.read_layout(words, scan, "slanted words here", lab)
    _, page = R.relayout(words, [i for i in items if i.kind == "text"], FONT, scan)
    assert abs(R._slope(np.array(page) < 128)) < 3


def test_ruled_lines_are_found():
    rows = R.ruled_lines(_scan([]))
    assert rows[:2] == [300, 395]


def _label_all_text(strokes, texts):
    """Labels each group (top to bottom) as a text line with the next of `texts`."""
    groups = R.group(strokes)
    return FakeLabeller([{"ids": [k], "kind": "text", "text": t} for k, t in enumerate(texts)][: len(groups)])


def test_tidy_closes_big_gaps_by_whole_ruled_lines():
    a = _word_strokes("top", 300, 330, 70)
    b = _word_strokes("far", 300, 1500, 70, seq0=60)
    strokes = a + b
    scan = _scan(strokes)
    items = R.read_layout(strokes, scan, "top far", _label_all_text(strokes, ["top", "far"]))
    _, page = R.relayout(strokes, items, FONT, scan)
    ink = np.array(page) < 128
    rows = np.nonzero(ink.any(axis=1))[0]
    assert rows.max() < 800  # "far" moved up next to "top"
    _, kept = R.relayout(strokes, items, FONT, scan, tidy=False)
    assert np.nonzero((np.array(kept) < 128).any(axis=1))[0].max() > 1400


def test_tidy_gathers_checkbox_lines_under_actions_at_the_foot():
    words = _word_strokes("note", 300, 330, 70)
    todo = _word_strokes("call", 300, 520, 70, seq0=60)
    box = [_box(200, 540, 250, 590, 200)]
    strokes = words + todo + box
    scan = _scan(strokes)
    groups = R.group(strokes)
    gid = {g[0]: k for k, g in enumerate(groups)}
    lab = FakeLabeller([
        {"ids": [gid[0]], "kind": "text", "text": "note"},
        {"ids": [gid[len(words)]], "kind": "text", "text": "call", "checkbox": gid[len(words) + len(todo)]},
    ])
    items = R.read_layout(strokes, scan, "note\n- [ ] call", lab)
    assert any(it.box for it in items)
    new, page = R.relayout(strokes, items, FONT, scan)
    assert not [s for s in new if s.seq == 200]  # the written box is redrawn as a square
    ink = np.array(page) < 128
    assert ink[1700:, 250:].any() and not ink[480:620, 150:].any()
    # the square sits left of its line, down at the foot with it
    sq = ink[1700:, 150:260]
    ys, xs = np.nonzero(sq)
    assert len(xs) and abs((xs.max() - xs.min()) - (ys.max() - ys.min())) <= 4


def test_checkboxes_come_out_the_same_size_and_lined_up():
    a = _word_strokes("one", 300, 330, 70)
    b = _word_strokes("two", 300, 425, 70, seq0=60)
    boxes = [_box(190, 345, 260, 410, 200), _box(215, 455, 250, 490, 201)]
    strokes = a + b + boxes
    scan = _scan(strokes)
    groups = R.group(strokes)
    gid = {g[0]: k for k, g in enumerate(groups)}
    lab = FakeLabeller([
        {"ids": [gid[0]], "kind": "text", "text": "one", "checkbox": gid[len(a) + len(b)]},
        {"ids": [gid[len(a)]], "kind": "text", "text": "two",
         "checkbox": gid[len(a) + len(b) + 1]},
    ])
    items = R.read_layout(strokes, scan, "- [ ] one\n- [ ] two", lab)
    _, page = R.relayout(strokes, items, FONT, scan, tidy=False)
    ink = (np.array(page) < 128)[:, 150:285]
    found = []
    for lo, hi in ((300, 420), (420, 520)):
        ys, xs = np.nonzero(ink[lo:hi])
        found.append((xs.min(), xs.max(), ys.max() - ys.min()))
    assert found[0] == found[1] or (abs(found[0][0] - found[1][0]) <= 2
                                    and abs(found[0][2] - found[1][2]) <= 2)


def test_actions_heading_is_bold():
    todo = _word_strokes("call", 300, 520, 70)
    box = [_box(200, 540, 250, 590, 200)]
    strokes = todo + box
    scan = _scan(strokes)
    groups = R.group(strokes)
    lab = FakeLabeller([{"ids": [0], "kind": "text", "text": "call", "checkbox": len(groups) - 1}])
    items = R.read_layout(strokes, scan, "- [ ] call", lab)
    new, _ = R.relayout(strokes, items, FONT, scan)
    widths = sorted({s.thickness for s in new})
    assert len(widths) == 2 and widths[1] >= 1.5 * widths[0]


def test_split_rows_never_drops_ink():
    cboxes = [(300, 557, 400, 596), (320, 587, 480, 660), (300, 800, 600, 860)]
    parts = R._split_rows([0, 1, 2], "Test", cboxes)
    assert sorted(c for p, _ in parts for c in p) == [0, 1, 2]
    assert all(t for _, t in parts)


def test_lines_near_the_margin_line_start_just_right_of_it():
    plan = [{"left": 300.0, "right": 900.0}, {"left": 700.0, "right": 900.0}]
    R._to_margin(plan, 230)
    assert plan[0]["left"] == 258 and plan[0]["right"] == 858
    assert plan[1]["left"] == 700  # an indented line stays put


def test_sideways_writing_keeps_its_turn_with_claudes_hint():
    words = _word_strokes("down the side", 1500, 300, 70, angle=90)
    scan = _scan(words)
    n = len(R.group(words, rules=R.ruled_lines(scan)))
    lab = FakeLabeller([{"ids": list(range(n)), "kind": "text", "text": "down the side", "angle": 90}])
    items = R.read_layout(words, scan, "down the side", lab)
    text = [i for i in items if i.kind == "text"]
    assert len(text) == 1 and text[0].angle == 90  # not split into rows
    _, page = R.relayout(words, text, FONT, scan)
    ys, xs = np.nonzero(np.array(page) < 128)
    assert ys.max() - ys.min() > 3 * (xs.max() - xs.min())  # still runs down the page


def test_proofread_fixes_text_lines_when_offered():
    words = _word_strokes("teh cat", 300, 400, 80)
    scan = _scan(words)
    n = len(R.group(words, rules=R.ruled_lines(scan)))
    lab = FakeLabeller([{"ids": list(range(n)), "kind": "text", "text": "teh cat"}])
    lab.proofread = lambda lines: [ln.replace("teh", "the") for ln in lines]
    items = R.read_layout(words, scan, "teh cat", lab)
    assert [i.text for i in items if i.kind == "text"] == ["the cat"]


def _flat(x0, x1, y, seq):
    pts = [(float(x), float(y)) for x in range(x0, x1, 6)]
    ring = [(x0 - 2.0, y - 2.0), (x1 + 2.0, y - 2.0), (x1 + 2.0, y + 2.0), (x0 - 2.0, y + 2.0)]
    return S.make_stroke(pts, ring, 4, seq)


@pytest.mark.parametrize("tidy", [False, True])
def test_an_underline_is_redrawn_under_the_new_words(tidy):
    words = _word_strokes("Title", 300, 300, 120)
    line = [_flat(290, 1000, 430, 300)]  # far wider than the redrawn word will be
    strokes = words + line
    scan = _scan(strokes)
    groups = R.group(strokes)
    under = next(k for k, g in enumerate(groups) if len(words) in g)
    lab = FakeLabeller([
        {"ids": [k for k in range(len(groups)) if k != under], "kind": "text", "text": "Title"},
        {"ids": [under], "kind": "drawing"},
    ])
    items = R.read_layout(strokes, scan, "Title", lab)
    new, page = R.relayout(strokes, items, FONT, scan, tidy=tidy)
    assert line[0].raw not in {s.raw for s in new}  # the hand-drawn line is replaced
    ink = np.array(page) < 128
    cols = np.nonzero(ink.any(axis=0))[0]
    assert cols.max() < 850  # the new underline is only as long as the new word


def test_turned_writing_stays_on_the_page():
    words = _word_strokes("down the side", 1800, 2200, 80, angle=90)
    scan = _scan(words)
    lab = FakeLabeller([{"ids": list(range(len(R.group(words)))), "kind": "text",
                         "text": "down the side of the page and further", "angle": 90}])
    items = R.read_layout(words, scan, "", lab)
    new, _ = R.relayout(words, items, FONT, scan)
    for s in new:
        b = R.stroke_box(s)
        assert b[0] >= 0 and b[2] <= S.PAGE_W and b[3] <= S.PAGE_H


def test_capital_only_proofreading_is_ignored():
    words = _word_strokes("biz plan", 300, 400, 80)
    groups = R.group(words)

    class Proof(FakeLabeller):
        def proofread(self, lines):
            return [ln.title() for ln in lines]

    items = R.read_layout(words, _scan(words), "", Proof(
        [{"ids": list(range(len(groups))), "kind": "text", "text": "biz plan"}]))
    assert [it.text for it in items if it.kind == "text"] == ["biz plan"]


def test_a_dot_never_makes_a_line_of_its_own():
    # "This is": the i's dot sits above the word, on no row of its own
    cboxes = [(150, 276, 391, 478), (408, 297, 430, 312), (457, 319, 512, 415),
              (610, 330, 622, 384), (647, 300, 704, 416)]
    assert R._split_rows([0, 1, 2, 3, 4], "This is", cboxes) == [([0, 1, 2, 3, 4], "This is")]


def test_a_line_written_downhill_stays_one_line():
    # each word a little lower and further right: one line, not one line per word
    cboxes = [(100, 300, 300, 380), (330, 400, 500, 480), (530, 500, 700, 580)]
    assert len(R._split_rows([0, 1, 2], "the test page", cboxes)) == 1
    # two real lines (the second starts back at the left) are still split
    cboxes = [(100, 300, 700, 380), (100, 420, 500, 500)]
    assert len(R._split_rows([0, 1], "one two three", cboxes)) == 2


def test_a_sentence_carried_down_the_page_starts_each_line_together():
    class It:
        def __init__(self, text):
            self.text = text

    plan = [
        {"it": It("This is"), "left": 150.0, "right": 700.0, "lo": 340, "hi": 410, "extra": []},
        {"it": It("the test"), "left": 360.0, "right": 920.0, "lo": 550, "hi": 640, "extra": []},
        {"it": It("page for"), "left": 420.0, "right": 910.0, "lo": 770, "hi": 870, "extra": []},
        {"it": It("Next item"), "left": 300.0, "right": 800.0, "lo": 990, "hi": 1060,
         "extra": []},
    ]
    R._sentence_lefts(plan)
    assert [p["left"] for p in plan] == [150.0, 150.0, 150.0, 300.0]  # a capital starts anew


def test_a_descender_does_not_join_the_next_line():
    # "3. Orig page" with a long g/p tail touching "removed." on the line below
    cboxes = [(176, 890, 238, 959), (359, 901, 460, 965), (444, 930, 494, 1006),
              (558, 916, 742, 1021), (389, 1001, 763, 1071)]
    parts = R._split_rows([0, 1, 2, 3, 4], "3. Orig page removed.", cboxes)
    assert [t for _, t in parts] == ["3. Orig page", "removed."]


def _line(text, left, lo):
    return {"it": R.Item("text", [], text), "left": left, "right": left + 600, "lo": lo,
            "hi": lo + 60, "extra": []}


def test_a_carried_on_line_hangs_under_the_list_text():
    a, b = _line("3. Orig page returned & cleaned", 180, 900), _line("removed.", 390, 1000)
    R._sentence_lefts([a, b])
    R._to_margin([a, b], 100)
    R._hang_lefts([a, b], lambda mark: 50.0)
    assert a["left"] == 128 and b["left"] == 178
    c, d = _line("This page should be cleaned", 180, 300), _line("and then undone", 400, 400)
    R._sentence_lefts([c, d])
    R._hang_lefts([c, d], lambda mark: 50.0)
    assert d["left"] == c["left"] == 180


def test_proofreading_never_drops_a_list_number():
    words = _word_strokes("1. Clean", 300, 400, 80)
    groups = R.group(words)

    class Proof(FakeLabeller):
        def proofread(self, lines):
            return ["Clean" for _ in lines]

    items = R.read_layout(words, _scan(words), "", Proof(
        [{"ids": list(range(len(groups))), "kind": "text", "text": "1. Clean"}]))
    assert [it.text for it in items if it.kind == "text"] == ["1. Clean"]


def test_a_reading_that_left_words_out_stays_as_written():
    def p(text, inked):
        return {"it": R.Item("text", [], text), "inked": inked, "angle": 0.0}

    good = [p("Undo on cleaned version", 21 * 30), p("This page should", 14 * 30),
            p("returned as-is", 12 * 30)]
    short = p("Clean", 8 * 30)  # "1. Clean" written, "Clean" read
    assert R._short_readings([*good, short]) == [short]
    assert R._short_readings(good) == []


def test_the_transcript_gives_a_dropped_list_number_back():
    texts = [R.Item("text", [], "Clean"), R.Item("text", [], "Undo on cleaned version"),
             R.Item("text", [], "Other")]
    R._numbers_back(texts, "# T\n1. Clean\n2. Undo on cleaned version\n")
    assert [t.text for t in texts] == ["1. Clean", "2. Undo on cleaned version", "Other"]


def test_every_other_rule():
    assert R.every_other([100, 150, 200, 250], 50.0, 2) == ([100, 200], 100.0)
    assert R.every_other([100, 150], 50.0, 1) == ([100, 150], 50.0)


def test_restructure_asks_again_when_it_leaves_a_point_out():
    from types import SimpleNamespace

    from inkbridge.ai.layout import ClaudeLayout, missing_points

    notes = "# Interview\n- Professional\n- smart, consulting\n- No team mgmt\n[sketch: a box]"
    short = "# Interview\n- Professional"
    full = "# Interview\n- Professional\n- Smart, consulting\n- No team management"
    assert missing_points(notes, short) == ["smart, consulting", "No team mgmt"]
    assert missing_points(notes, full) == []

    prompts = []

    class Messages:
        def create(self, model, max_tokens, messages):
            prompts.append(messages[0]["content"])
            reply = short if len(prompts) == 1 else full
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=reply)])

    layout = ClaudeLayout(client=SimpleNamespace(messages=Messages()))
    assert layout.restructure(notes) == full
    assert len(prompts) == 2 and "- smart, consulting" in prompts[1]
