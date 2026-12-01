"""Phase 4: pen marks on sent PDFs -> proposed edits -> applied only after approval."""

from __future__ import annotations

import json

import numpy as np
import pytest
from PIL import Image

from inkbridge.adapters.notion import review as rv
from inkbridge.adapters.supernote.mark import MarkPage, read_mark
from inkbridge.ai.annotations import Proposal, block_list, parse
from inkbridge.storage.state import StateStore
from inkbridge.sync import ink
from inkbridge.sync.annotations import Annotations, DriveFolder, mark_for

W, H = 1404, 1872


# --- geometry -------------------------------------------------------------------------
def _stroke(mask, x0, y0, x1, y1):
    mask[y0:y1, x0:x1] = True
    return mask


def test_new_ink_ignores_old_and_erased_strokes():
    old = _stroke(np.zeros((H, W), bool), 100, 100, 300, 104)
    cur = _stroke(np.zeros((H, W), bool), 100, 500, 300, 504)  # old one erased, new one drawn
    fresh = ink.new_ink(cur, old)
    assert fresh[502, 200] and not fresh[102, 200]
    assert ink.new_ink(cur, None).sum() == cur.sum()


def test_groups_join_near_strokes_and_split_far_ones():
    m = np.zeros((H, W), bool)
    _stroke(m, 100, 300, 400, 304)  # a strike line
    _stroke(m, 150, 270, 260, 290)  # a word written just above it
    _stroke(m, 1150, 900, 1350, 960)  # a margin note far below
    boxes = ink.groups(m)
    assert len(boxes) == 2
    assert boxes[0].y0 <= 270 and boxes[0].y1 >= 304
    assert ink.in_margin(boxes[1], W) and not ink.in_margin(boxes[0], W)


def test_regions_and_near():
    rows = [["a", 100.0], ["b", 200.0]]
    snap = {"a": ("paragraph", "first"), "b": ("to_do", "Milk")}
    regs = ink.regions(rows, snap, W, H)
    f = H / ink.PAGE_H_PT
    assert regs[0].top == int(100 * f) and regs[0].bottom == int(200 * f)
    assert regs[1].text == "Milk" and regs[1].bottom == int(ink.BODY_BOTTOM_PT * f)
    hit = ink.near(ink.Box(10, int(150 * f), 50, int(160 * f)), regs)
    assert [r.block_id for r in hit] == ["a"]


def test_mask_round_trip():
    m = _stroke(np.zeros((40, 60), bool), 5, 5, 20, 9)
    assert (ink.png_mask(ink.mask_png(m)) == m).all()


def test_read_mark_renders_ink_without_background():
    from supernote.testing.notebook_fixtures import build_synthetic_notebook

    data = build_synthetic_notebook(["# Hello\n\nSome text", "Second"]).data
    pages = read_mark(data)
    assert [p.pdf_page for p in pages] == [1, 2]
    assert pages[0].ink.any()
    # Ruled background lines would paint whole rows; ink alone covers a small share.
    assert pages[0].ink.mean() < 0.05


def test_mark_naming():
    files = {"Plan.pdf.mark": {"id": "m1"}, "Old.mark": {"id": "m2"}}
    assert mark_for("Plan.pdf", files)["id"] == "m1"
    assert mark_for("Old.pdf", files)["id"] == "m2"
    assert mark_for("Other.pdf", files) is None


# --- model output -----------------------------------------------------------------------
def test_parse_maps_block_refs_and_demotes_unplaceable_edits():
    regs = [ink.Region("blk-1", "paragraph", "hiking at the lake", 0, 10)]
    _, ids = block_list(regs)
    raw = json.dumps({"edits": [
        {"block": "B1", "action": "replace_text", "text": "hiking at the river",
         "summary": "lake → river", "confidence": "high", "box": [1, 2, 3, 4]},
        {"block": "B9", "action": "delete_block", "text": "", "summary": "x",
         "confidence": "low", "box": []},
        {"block": "", "action": "note", "text": "Call mom", "summary": "note",
         "confidence": "medium", "box": [0, 0, 5, 5]},
    ]})
    out = parse(raw, ids)
    assert out[0].block_id == "blk-1" and out[0].action == "replace_text"
    assert out[1].action == "note" and out[1].block_id is None
    assert out[2].text == "Call mom"


# --- applying ---------------------------------------------------------------------------
def _run(text, **ann):
    return {"type": "text", "plain_text": text, "text": {"content": text, "link": None},
            "annotations": {"bold": False, **ann}}


def test_splice_keeps_formatting_of_untouched_runs():
    rich = [_run("Saturday "), _run("we go hiking at the lake", bold=True), _run(".")]
    out = rv.splice(rich, "Saturday we go hiking at the lake.", "Saturday we go hiking at the river.")
    assert [r["text"]["content"] for r in out] == ["Saturday ", "we go hiking at the river", "."]
    assert out[1]["annotations"]["bold"] is True


def test_splice_across_runs_falls_back_to_plain_text():
    rich = [_run("one "), _run("two", bold=True)]
    out = rv.splice(rich, "one two", "three")
    assert [r["text"]["content"] for r in out] == ["three"]


class FakeBlocks:
    def __init__(self, blocks):
        self.blocks = blocks
        self.updates, self.deleted, self.appended = [], [], []
        self.children = self

    def retrieve(self, block_id):
        return self.blocks[block_id]

    def update(self, block_id, **kw):
        self.updates.append((block_id, kw))

    def delete(self, block_id):
        self.deleted.append(block_id)

    def append(self, block_id, children, after=None):
        self.appended.append((block_id, children, after))


class FakeClient:
    def __init__(self, blocks):
        self.blocks = FakeBlocks(blocks)


def _todo(text, checked=False):
    return {"type": "to_do", "parent": {"page_id": "pg"},
            "to_do": {"rich_text": [_run(text)], "checked": checked}}


def test_apply_ticks_a_todo_and_refuses_when_text_changed():
    board = rv.ReviewBoard(FakeClient({"t1": _todo("Milk"), "t2": _todo("Bread rolls")}))
    assert board.apply("check", "pg", "t1", "Milk", "") == "Ticked."
    assert board.client.blocks.updates == [("t1", {"to_do": {"checked": True}})]
    with pytest.raises(rv.ConflictError):
        board.apply("check", "pg", "t2", "Bread", "")


def test_apply_add_text_goes_after_the_block():
    board = rv.ReviewBoard(FakeClient({"t1": _todo("Milk")}))
    board.apply("note", "pg", "t1", "Milk", "book a table")
    parent, children, after = board.client.blocks.appended[0]
    assert (parent, after) == ("pg", "t1")
    assert children[0]["paragraph"]["rich_text"][0]["text"]["content"] == "book a table"
    board.apply("note", "pg", None, "", "Call mom on Sunday")
    assert board.client.blocks.appended[1][2] is None


# --- the whole pass ---------------------------------------------------------------------
class FakeSession:
    def __init__(self, listing, blobs):
        self.listing, self.blobs, self.calls = listing, blobs, []

    def get(self, url, params=None, timeout=None):
        self.calls.append(("GET", url))

        class R:
            status_code = 200

        r = R()
        if url.endswith("/files"):
            r.json = lambda: {"files": self.listing}
        else:
            r.content = self.blobs[url.rsplit("/", 1)[1]]
        return r


class FakeBoard:
    def __init__(self):
        self.rows, self.statuses, self.applied, self.decisions = [], {}, [], []
        self.conflict_on: set[str] = set()

    def ensure(self, known, pages_ds):
        return known or "review-ds"

    def add(self, **kw):
        self.rows.append(kw)
        return f"row{len(self.rows)}"

    def decided(self):
        return self.decisions

    def set_status(self, row_id, status, result=None):
        self.statuses[row_id] = (status, result)

    def apply(self, action, page_id, block_id, printed, text):
        if block_id in self.conflict_on:
            raise rv.ConflictError("edited in Notion")
        self.applied.append((action, block_id, text))
        return "done"


class FakeReader:
    def __init__(self):
        self.calls = 0

    def read(self, image, regs):
        self.calls += 1
        assert image.size[0] == 1200
        return [Proposal(regs[0].block_id, "replace_text", "hiking at the river",
                         "lake → river", "high", [100, 200, 300, 260])]


def _setup(tmp_path, ink_mask):
    state = StateStore(tmp_path / "s.db")
    state.set_meta(send_folder_id="folder")
    state.record_file("pdf1", "page1", "Plan.pdf", 1, "h", "t", 1,
                      {1: [["blk-1", 80.0], ["blk-2", 140.0]]},
                      [["blk-1", "paragraph", "hiking at the lake"], ["blk-2", "to_do", "Milk"]])
    pages = {"v": [MarkPage(1, ink_mask)]}
    listing = [{"id": "pdf1", "name": "Plan.pdf", "md5Checksum": "p"},
               {"id": "mark1", "name": "Plan.pdf.mark", "md5Checksum": "m1"}]
    session = FakeSession(listing, {"mark1": b"mark", "pdf1": b"pdf"})
    board, reader = FakeBoard(), FakeReader()
    ann = Annotations(
        DriveFolder(session), board, reader, state, "pages-ds",
        render_page=lambda pdf, n, size: Image.new("RGB", size, "white"),
        read_mark=lambda data: pages["v"],
    )
    return state, session, board, reader, ann, pages, listing


def test_pass_proposes_once_and_only_for_new_ink(tmp_path):
    m = _stroke(np.zeros((H, W), bool), 100, 300, 400, 306)
    state, session, board, reader, ann, pages, listing = _setup(tmp_path, m)

    s = ann.run()
    assert (s.files, s.pages, s.proposed) == (1, 1, 1)
    row = board.rows[0]
    assert row["printed"] == "hiking at the lake" and row["proposed"] == "hiking at the river"
    assert row["crop"]  # handwriting image for the review row
    assert state.get_meta()["review_data_source_id"] == "review-ds"

    # Same .mark again: nothing read, nothing proposed.
    assert ann.run().files == 0 and reader.calls == 1

    # The tablet saved the file again but with no new ink: read, no model call.
    listing[1]["md5Checksum"] = "m2"
    assert ann.run().proposed == 0 and reader.calls == 1

    # New strokes: only those go to the model.
    pages["v"] = [MarkPage(1, _stroke(m.copy(), 100, 700, 400, 760))]
    listing[1]["md5Checksum"] = "m3"
    assert ann.run().proposed == 1 and reader.calls == 2
    # Sources are only ever downloaded.
    assert {c[0] for c in session.calls} == {"GET"}


def test_dry_run_writes_nothing(tmp_path):
    m = _stroke(np.zeros((H, W), bool), 100, 300, 400, 306)
    state, _, board, _, ann, _, _ = _setup(tmp_path, m)
    s = ann.run(dry_run=True)
    assert s.proposed == 1 and not board.rows
    assert state.mark_fingerprint("pdf1") is None and state.mark_ink("pdf1", 1) is None


def test_decisions_apply_dismiss_and_conflict(tmp_path):
    m = _stroke(np.zeros((H, W), bool), 100, 300, 400, 306)
    state, _, board, _, ann, _, _ = _setup(tmp_path, m)
    ann.run()
    state.add_proposal("row2", "pdf1", 1, "page1", "blk-2", "check", "Milk")
    state.add_proposal("row3", "pdf1", 1, "page1", "blk-3", "replace_text", "x")
    board.conflict_on = {"blk-3"}
    board.decisions = [
        {"row_id": "row1", "status": rv.APPLY, "proposed": "hiking at the big river",
         "change": "Replace text"},
        {"row_id": "row2", "status": rv.DISMISS, "proposed": "", "change": "Tick"},
        {"row_id": "row3", "status": rv.APPLY, "proposed": "y", "change": "Replace text"},
    ]
    s = ann.run()
    assert (s.applied, s.dismissed, s.conflicts) == (1, 1, 1)
    # The user's edit of the proposed text is what gets applied.
    assert board.applied == [("replace_text", "blk-1", "hiking at the big river")]
    assert board.statuses["row1"][0] == rv.APPLIED
    assert board.statuses["row3"][0] == rv.CONFLICT
    assert state.get_proposal("row2")["status"] == "Dismissed"
    events = state.db.execute("SELECT action FROM events").fetchall()
    assert [e["action"] for e in events] == ["conflict"]

    # Next poll: nothing is applied twice.
    board.applied.clear()
    ann.run()
    assert board.applied == []


def test_decision_reads_status_or_a_typed_word_in_result():
    assert rv.decision(rv.APPLY, "") == rv.APPLY
    assert rv.decision(rv.DISMISS, "") == rv.DISMISS
    assert rv.decision(rv.NEW, " Apply ") == rv.APPLY
    assert rv.decision(rv.NEW, "dismiss.") == rv.DISMISS
    # InkBridge's own notes in Result never count as a decision.
    assert rv.decision(rv.NEW, "Not applied: the block was edited") is None
    assert rv.decision(rv.CONFLICT, "Apply") is None
    assert rv.decision(rv.NEW, "") is None
