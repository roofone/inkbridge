"""Rewrite marked pages in the owner's handwriting font, in place (ADR 0013).

A page asks for a clean-up when the owner draws a circled "c" in its bottom-right corner (the
transcriber spots it) or ticks "Clean up" on its Notion record. The pass then, per notebook:

1. waits until the notebook on Drive has been quiet for `quiet_seconds` and is the exact
   version InkBridge last synced (so the transcript describes what is on the page);
2. keeps the page as it was (a one-page copy of the notebook, zipped) and the page scan in the record's "Original" column;
3. replaces each marked page's ink with the transcript written in the font, as real strokes:
   each line where it was written, drawings kept (`rendering/relayout.py`), or top to bottom
   without a layout reader; every other page stays byte-for-byte the same (checked before
   anything is written);
4. checks Drive once more and uploads only if the notebook still hasn't changed.

Options: `notebooks` limits clean-up to the named notebooks (marks elsewhere fail with a note);
`keep_original` leaves the marked page as it is and adds the clean page right after it.

The next sync sees the new page and updates its record as usual.
"""

from __future__ import annotations

import difflib
import hashlib
import io
import logging
import re
import time
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from PIL import Image

from inkbridge.adapters.supernote.corner_mark import take_off_mark
from inkbridge.adapters.supernote.loading import load_notebook
from inkbridge.adapters.supernote.notes_ink import hide_notes
from inkbridge.adapters.supernote.parser import page_hash
from inkbridge.adapters.supernote.rewrite import (
    PageMarks,
    RewriteError,
    check_page,
    only_page,
    page_marks,
    remove_page,
    replace_ink,
    restore_page,
)
from inkbridge.adapters.supernote.strokes import (
    PAGE_H,
    SCALE,
    SPACE_W,
    Stroke,
    StrokeFormatError,
    read_strokes,
)
from inkbridge.adapters.supernote.strokes import render as render_strokes
from inkbridge.models import drop_crossed, drop_unsure, keep_unsure
from inkbridge.rendering.handstrokes import TooLong, text_to_strokes
from inkbridge.rendering.png import render_page_png
from inkbridge.rendering.relayout import (
    LayoutError,
    box_of,
    every_other,
    group,
    margin_line,
    read_layout,
    relayout,
    ruled_lines,
    stroke_box,
    writing_rules,
)
from inkbridge.sync.engine import untouched
from inkbridge.sync.retry import Backoff, is_transient

log = logging.getLogger(__name__)


@dataclass
class CleanupSummary:
    requested: int = 0  # new requests from ticked Notion boxes
    cleaned: int = 0
    waiting: int = 0  # notebooks not quiet yet, or not synced yet
    failed: int = 0
    undone: int = 0
    messages: list[str] = field(default_factory=list)


def _ts(value: str) -> float:
    return datetime.fromisoformat(value).timestamp()


class CleanupPass:
    def __init__(
        self,
        state,
        publisher,
        writer_factory: Callable[[], object],
        has_full_access: Callable[[], bool],
        font: Callable[[], bytes | None],
        quiet_seconds: int = 600,
        clock: Callable[[], float] = time.time,
        labeller=None,
        tidy: bool = True,
        notebooks: tuple[str, ...] = (),
        keep_original: bool = False,
        line_rules: int = 1,
        transcriber=None,
    ) -> None:
        self.state = state
        self.publisher = publisher
        self.writer_factory = writer_factory
        self.has_full_access = has_full_access
        self.font = font
        self.quiet_seconds = quiet_seconds
        self.clock = clock
        self.labeller = labeller  # Claude reading the layout; None writes top to bottom
        self.tidy = tidy
        self.notebooks = {n.lower().removesuffix(".note") for n in notebooks}
        self.keep_original = keep_original
        self.line_rules = line_rules  # ruled lines each written line takes (tidy, restructure)
        self.backoff = Backoff(clock)  # notebooks whose clean-up keeps failing
        self.transcriber = transcriber  # reads a page again when a done clean-up is redone

    def run(self) -> CleanupSummary:
        out = CleanupSummary()
        self._notion_requests(out)
        if getattr(self.state, "pending_undos", None):
            self._undo(out)
        pending = [r for r in self.state.pending_cleanups() if self._allowed(r, out)]
        if not pending:
            return out
        font = self.font()
        if not font:
            out.messages.append(
                f"{len(pending)} page(s) wait for clean-up: the handwriting font isn't set or "
                "can't be read (handwriting_font)"
            )
            return out
        if not self.has_full_access():
            out.messages.append(
                f"{len(pending)} page(s) wait for clean-up: connect Google Drive again with full "
                "access (status page, /drive)"
            )
            return out
        writer = self.writer_factory()
        by_file: dict[str, list[dict]] = {}
        for req in pending:
            by_file.setdefault(req["notebook_file_id"], []).append(req)
        for reqs in by_file.values():
            job = ("clean", reqs[0]["notebook_file_id"], reqs[0]["fingerprint"],
                   tuple((r["sync_key"], r["requested_at"]) for r in reqs))
            if self.backoff.waiting(job):
                out.waiting += len(reqs)
                continue
            try:
                self._clean_file(writer, font, reqs, out)
                self.backoff.ok(job)
            except Exception as exc:
                self.backoff.failed(job)
                log.exception("clean-up failed for %s", reqs[0]["notebook_rel_path"])
                out.messages.append(f"{reqs[0]['notebook_rel_path']}: {exc}")
        return out

    def _allowed(self, req: dict, out: CleanupSummary) -> bool:
        if not self.notebooks:
            return True
        name = req["notebook_rel_path"].rsplit("/", 1)[-1].lower().removesuffix(".note")
        if name in self.notebooks:
            return True
        self._fail(req, "clean-up is limited to other notebooks (clean_notebooks)", out)
        return False

    def _transcribe(self, data: bytes, req: dict) -> str | None:
        """The page read again from the notebook as it is now (a redone clean-up)."""
        from inkbridge.adapters.supernote.parser import parse_notebook

        parsed = parse_notebook(data, req["notebook_rel_path"])
        page = next(p for p in parsed.pages if p.page_id == req["page_id"])
        t = self.transcriber.transcribe(page, render_page_png(parsed.notebook, page.page_index))
        if t is None:
            return None
        if not _on_section(req) and untouched(self.state, self.publisher, req["sync_key"],
                                              req["notion_page_id"], page):
            # only a box was ticked: said now, as the text it is compared with changes below
            self.state.set_last_edited(
                req["sync_key"], self.publisher.last_edited(req["notion_page_id"]))
        self.state.save_page_text(req["sync_key"], req["content_hash"], t.markdown)
        check = getattr(self.publisher, "set_check_words", None)
        if check is not None and not _on_section(req):
            # the record lists the words this reading was unsure of (a section record of a
            # split notebook holds other pages' words too: leave it)
            before = self.state.get(req["sync_key"])
            current = self.publisher.last_edited(req["notion_page_id"])
            edited = check(req["notion_page_id"], t.markdown)
            if before and before.notion_last_edited == current:
                self.state.set_last_edited(req["sync_key"], edited)
        return t.markdown

    def _notion_requests(self, out: CleanupSummary) -> None:
        for method, style in (("restructure_requests", "restructure"),
                              ("clean_requests", "layout")):
            fetch = getattr(self.publisher, method, None)
            if fetch is None:
                continue
            for notion_id in fetch():
                key = self.state.sync_key_for(notion_id)
                page = self.state.get(key) if key else None
                if not page:
                    continue  # not InkBridge's record
                if "#" in key or key.endswith(":start"):
                    # a heading's record in a split notebook can span pages: which one?
                    self.state.event(key, "clean-skipped", "this record holds a heading's "
                                     "section, not a page: circle c or r on the page instead")
                    continue
                # Boxes are unticked once a clean-up is done, so a ticked box on a done page
                # asks for it again (read afresh, in case the transcriber has improved).
                if self.state.request_cleanup(key, page.content_hash, "notion", style=style,
                                              redo=True):
                    out.requested += 1
                    box = "Restructure" if style == "restructure" else "Clean up"
                    self.state.event(key, "clean-requested", f"{box} ticked in Notion")

    def _untick(self, record: str, notion_id: str, untick: Callable[[str], str]) -> None:
        """Take a tick off a record's box, without that counting as an edit by the owner."""
        before = self.state.get(record)
        current = self.publisher.last_edited(notion_id)
        edited = untick(notion_id)
        if before and before.notion_last_edited == current:
            self.state.set_last_edited(record, edited)

    def _untick_failed(self, req: dict, method: str) -> None:
        """A box that asked for something that can't be done is unticked, or it would ask again
        (and pay Claude again) at every check."""
        untick = getattr(self.publisher, method, None)
        if req.get("via") != "notion" or untick is None:
            return
        try:
            self._untick(_record(req), req["notion_page_id"], untick)
        except Exception as exc:  # noqa: BLE001 - the failure itself is already recorded
            log.warning("couldn't untick the box of %s: %s", req["sync_key"], exc)

    def _fail(self, req: dict, why: str, out: CleanupSummary) -> None:
        log.warning("clean-up of %s p%d failed: %s", req["notebook_rel_path"],
                    req["page_index"] + 1, why)
        self.state.finish_cleanup(req["sync_key"], "failed", why)
        self.state.event(req["sync_key"], "clean-failed", why)
        self._untick_failed(req, "untick_clean")
        out.failed += 1
        out.messages.append(f"{req['notebook_rel_path']} p{req['page_index'] + 1}: {why}")

    def _write(self, nb, index: int, text: str, font: bytes, style: str = "layout"):
        """The page's new strokes, the page as they draw it, and its titles and keywords
        (PageMarks, or None to leave them be): in place, keeping the layout, when Claude can
        read it; else the transcript top to bottom. `restructure`: the notes reorganised by
        Claude, written top to bottom, its headings made the tablet's titles and the keywords
        Claude picks added."""
        own = page_marks(nb, index)
        kept = drop_crossed(text)  # rewritten notes leave out what was crossed out
        text = text.replace("~~", "")  # redrawn in place, it keeps the line drawn through it
        original = text
        if style == "restructure":
            scan = Image.open(io.BytesIO(render_page_png(nb, index)))
            rules, step = every_other(*writing_rules(ruled_lines(scan)), self.line_rules)
            margin = margin_line(scan)
            keywords: list[str] = []
            sketches, sketched = self._sketches(nb, index, scan, text, font, step, len(rules))
            room = len(rules) - sum(_rows(b, step) for b, _ in sketches)
            text = kept
            reorganise = getattr(self.labeller, "restructure", None)
            if reorganise is not None:
                extra = {"sketched": sketched} if sketches else {}
                try:
                    text = reorganise(text, max_lines=room or 30, **extra)
                except (ValueError, KeyError, TypeError) as exc:
                    raise LayoutError(f"couldn't reorganise the notes: {exc}") from exc
                text, keywords = split_keywords(text)
                keywords = [drop_unsure(k) for k in keywords]
            text = keep_unsure(kept, text)  # " [?]" on the words the reading was unsure of
            placed: list = []
            stars: list = []
            strokes, image = text_to_strokes(text, font, size=round(76 * self.line_rules),
                                             rules=rules, step=step,
                                             left=None if margin is None else margin + 28,
                                             placed=placed, stars=stars)
            if sketches:
                strokes, image = _add_sketches(strokes, image, sketches, placed, rules, step)
            heads = [(line.text, box) for line, _, box in placed
                     if line.scale > 1 and not line.cont]
            marks = PageMarks(stars=stars)
            for n, box in _tablet_headings(original, own, scan.height, heads, placed, font):
                marks.titles.append((box, own.titles[n][1]))
                marks.styles.append(own.styles[n] if n < len(own.styles) else None)
            seen: set[str] = set()
            for word in [k for k, _ in own.keywords] + keywords:
                if _stem(word) not in seen:  # "arrow" isn't added beside "arrows"
                    seen.add(_stem(word))
                    marks.keywords.append((word, _word_box(placed, word, font)))
            return strokes, image, marks
        if self.labeller is None:
            return (*text_to_strokes(keep_unsure(kept, kept), font), None)
        every = read_strokes(nb.pages[index].totalpath, strict=False)
        if not all(s.readable for s in every):
            # its ink would be lost from the page: leave the page as it is
            raise LayoutError("part of the page's ink is in a form InkBridge can't read yet")
        ink = [s for s in every if s.drawn]
        if not ink:
            return (*text_to_strokes(keep_unsure(kept, kept), font), None)
        scan = Image.open(io.BytesIO(render_page_png(nb, index)))
        try:
            items = read_layout(ink, scan, text, self.labeller)
        except (ValueError, KeyError, TypeError) as exc:
            raise LayoutError(f"couldn't read the page's layout: {exc}") from exc
        lines = [it for it in items if it.kind == "text"]
        marked = keep_unsure(text, "\n".join(" ".join(it.text.split()) for it in lines))
        for it, line in zip(lines, marked.split("\n") if lines else (), strict=True):
            it.text = line
        placed = []
        strokes, image = relayout(ink, items, font, scan, tidy=self.tidy,
                                  line_rules=self.line_rules if self.tidy else 1, placed=placed)
        return strokes, image, _follow(own, ink, placed)

    def _sketches(self, nb, index: int, scan, text: str, font: bytes, step: float,
                  rules: int) -> tuple[list[tuple[tuple, list[Stroke]]], list[str]]:
        """For a restructure: the page's sketches (arrows, shapes, circled and linked words),
        each as drawn ((box, strokes), its words in the writer's hand), and the words that
        belong to them, which the restructured text leaves out. Small marks beside a line
        (a star, an underline, a tick) aren't sketches: the text has them already. None when
        Claude can't read the layout, or they'd leave too little room for the notes."""
        if self.labeller is None or not step:
            return [], []
        try:
            ink = [s for s in read_strokes(nb.pages[index].totalpath, strict=False) if s.drawn]
        except StrokeFormatError as exc:
            log.warning("restructure keeps no sketches: %s", exc)
            return [], []
        if not ink:
            return [], []
        boxes = [stroke_box(s) for s in ink]
        clusters = [box_of(boxes, c) for c in group(ink, rules=ruled_lines(scan))]
        drawn_sketches = len(_SKETCH_LINE.findall(text))  # sketches the transcriber saw
        if not drawn_sketches and not any(c[3] - c[1] > 1.2 * step for c in clusters):
            return [], []  # nothing taller than a written line: no need to ask Claude
        try:
            items = read_layout(ink, scan, text, self.labeller)
        except (LayoutError, ValueError, KeyError, TypeError) as exc:
            log.warning("restructure keeps no sketches: %s", exc)
            return [], []

        def box(idx):
            return box_of(boxes, idx) if idx else None

        stars = _star_pixels(nb.pages[index])

        def big(b):  # two ruled lines tall, and not the writer's star (the text has it)
            if any(_overlap(b, s) > 0.5 for s in stars):
                return False
            return b[3] - b[1] > 2 * step

        def near(a, b):  # beside it on the page (arrows reach across), barely above or below
            return (a[0] - 1.8 * step < b[2] and b[0] - 1.8 * step < a[2]
                    and a[1] - 0.5 * step < b[3] and b[1] - 0.5 * step < a[3])

        # A sketch starts from a big drawing, or a word circled by a big shape; it takes in the
        # small strokes and the words around it (the links between circles, an arrow's labels).
        whole = [box(it.strokes + it.drawn + it.box) for it in items]
        # Words with big arrows or a slanted underline, when the transcriber saw no sketch,
        # are notes it has written out ("Rode -> Collab ->"): they're rewritten, not kept.
        seeds = {n for n, it in enumerate(items) if it.kind != "mark" and (
            (it.kind == "drawing" and it.strokes and big(whole[n]))
            or (drawn_sketches and it.kind == "text" and it.drawn and big(box(it.drawn))))}
        # The transcriber saw more sketches than that (two small arrows, say): the biggest
        # other drawings start them, each away from the sketches already found.
        def drawing(n):  # the drawn part: a drawing, or the arrow beside a written word
            it = items[n]
            return whole[n] if it.kind == "drawing" and it.strokes else (
                box(it.drawn) if it.kind == "text" else None)

        def size(n):
            b = drawing(n)
            return max(b[2] - b[0], b[3] - b[1])

        smaller = sorted((n for n in range(len(items)) if n not in seeds
                          and drawing(n) is not None and size(n) > step
                          and not any(_overlap(drawing(n), st) > 0.5 for st in stars)),
                         key=size, reverse=True)
        log.info("restructure sketches: %d seen, %d big; items %s", drawn_sketches, len(seeds),
                 [(it.kind, it.text[:12], [round(v) for v in whole[n]] if whole[n] else None,
                   len(it.drawn)) for n, it in enumerate(items)])
        for n in smaller:
            if len(seeds) >= drawn_sketches:
                break
            if not any(near(whole[m], whole[n]) for m in seeds):
                seeds.add(n)

        # Two drawings side by side that fan out from a written word on their left (a pair of
        # arrows, say) make a sketch whatever their size; flat strokes (underlines), the star
        # and list marks down the left of the page (hooks, circled numbers) don't count.
        def fan(a, b):
            u = (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))
            return any(it.kind == "text" and w is not None
                       and w[2] <= u[0] + 0.2 * step and u[0] - w[2] < 1.2 * step
                       and min(u[3], w[3]) > max(u[1], w[1])
                       for it, w in zip(items, whole))

        def solid(n):
            b = drawing(n)
            return b is not None and min(b[2] - b[0], b[3] - b[1]) > 0.4 * step \
                and not any(_overlap(b, st) > 0.5 for st in stars)

        for n in smaller if drawn_sketches else ():  # none seen: hooks and dashes, not arrows
            if n not in seeds and solid(n) and any(
                    m != n and solid(m) and items[m].kind == "drawing"
                    and _close(drawing(n), drawing(m), step) and fan(drawing(n), drawing(m))
                    for m in range(len(items))):
                seeds.add(n)
        if not seeds:
            return [], []
        groups = [{n} for n in sorted(seeds)]
        changed = True
        while changed:
            changed = False
            for g in groups:
                # measured from its drawn parts: words join a sketch but don't stretch it, so
                # it can't creep up the page from line to line
                gb = box_of(whole, sorted(n for n in g if items[n].kind == "drawing"
                                          or n in seeds))
                for n, it in enumerate(items):
                    if n in g or it.kind == "mark" or whole[n] is None or not near(gb, whole[n]):
                        continue
                    other = next((h for h in groups if n in h), None)
                    if other is not None:
                        g |= other
                        groups.remove(other)
                    else:
                        g.add(n)
                    changed = True
                    break
                if changed:
                    break
        groups = _join_links(items, whole, groups, stars, step)
        found = []
        for g in sorted(groups, key=lambda g: box_of(whole, sorted(g))[1]):
            members = [items[n] for n in sorted(g)]
            # kept as drawn, words too: redrawing them in the font lost strokes around them
            keep = sorted({i for it in members for i in it.strokes + it.drawn + it.box})
            strokes = [ink[i] for i in keep]
            if strokes:
                sb = [stroke_box(s) for s in strokes]
                found.append((box_of(sb, range(len(sb))), strokes,
                              [drop_unsure(it.text).strip() for it in members
                               if it.kind == "text"]))
        # As many as leave the notes five ruled lines, the smallest first; a sketch that
        # doesn't fit is left to the text (its words and the transcriber's description).
        fits, used = set(), 0
        for k in sorted(range(len(found)), key=lambda k: _rows(found[k][0], step)):
            rows = _rows(found[k][0], step)
            if rules - used - rows >= 5:
                fits.add(k)
                used += rows
        if len(fits) < len(found):
            log.warning("restructure keeps %d of %d sketches: the rest would leave too "
                        "little room", len(fits), len(found))
        out = [(b, st) for k, (b, st, _) in enumerate(found) if k in fits]
        words = [w for k, (_, _, ws) in enumerate(found) if k in fits for w in ws]
        return out, [w for w in words if w]

    def _clean_file(self, writer, font: bytes, reqs: list[dict], out: CleanupSummary) -> None:
        first = reqs[0]
        drive_id = first["source_id"]
        if not drive_id or not first["complete"]:
            out.waiting += 1
            return  # not fully synced yet
        meta = writer.file_state(drive_id)
        if meta.get("trashed"):
            for r in reqs:
                self._fail(r, "notebook is no longer on Drive", out)
            return
        if meta.get("md5Checksum") != first["fingerprint"]:
            out.waiting += 1
            return  # changed since the last sync: transcribe the new version first
        if self.clock() - _ts(meta["modifiedTime"]) < self.quiet_seconds:
            out.waiting += 1
            return  # maybe still being written or synced from the tablet

        data = writer.download(drive_id)
        if hashlib.md5(data).hexdigest() != meta.get("md5Checksum"):
            out.waiting += 1
            return
        nb = load_notebook(data)
        noted = hide_notes(nb)  # Claude's notes aren't the owner's writing: not redrawn

        pages: dict[str, tuple] = {}
        marks: dict[str, PageMarks] = {}
        in_place: set[str] = set()
        todo: list[dict] = []
        for r in reqs:
            if r["content_hash"] != r["wanted_hash"]:
                self._fail(r, "the page changed after it was marked; mark it again", out)
                continue
            text = self.state.page_text(r["sync_key"], r["content_hash"])
            # The saved text can be older than the page: a record edited in Notion isn't
            # updated from the tablet. Writing it back would lose the newer handwriting.
            older = self._is_older(nb, r, noted)
            if older and self.transcriber is None:
                self._fail(r, "the page changed since InkBridge last read it", out)
                continue
            if (older or r.get("retranscribe")) and self.transcriber is not None:
                try:
                    text = self._transcribe(data, r)
                except Exception as exc:
                    if _service_down(exc):
                        raise  # the notebook is tried again later
                    self._fail(r, f"couldn't read the page again: {exc}", out)
                    continue
            if not text or not text.strip():
                self._fail(r, "no transcript to write", out)
                continue
            if "[illegible]" in text:
                self._fail(r, "part of the page couldn't be read ([illegible]); fix it in "
                              "Notion or rewrite it, then mark again", out)
                continue
            try:
                index = check_page(nb, r["page_id"])
                strokes, image, page_marks_ = self._write(nb, index, text, font,
                                                          r.get("style") or "layout")
            except (RewriteError, TooLong, LayoutError) as exc:
                self._fail(r, str(exc), out)
                continue
            except Exception as exc:
                if _service_down(exc):
                    raise  # Claude is busy or unreachable: not this page's fault
                # a bug: fail this page, or every poll would pay again
                log.exception("clean-up of %s p%d crashed", r["notebook_rel_path"],
                              r["page_index"] + 1)
                self._fail(r, f"unexpected error: {exc}", out)
                continue
            # cleaned again while its clean copy is still there: that copy is rewritten
            live = self.state.cleaned_for(r["sync_key"]) if hasattr(self.state, "cleaned_for") \
                else None
            r["live"] = live
            target = r["page_id"]
            if live and live["mode"] == "added" and live["original_key"] == r["sync_key"]:
                copy = live["out_key"].split(":", 1)[1]
                if any(p.page_id == copy for p in nb.pages):
                    target = copy
                    in_place.add(copy)
            pages[target] = (strokes, image)
            if page_marks_ is not None:
                marks[target] = page_marks_
            todo.append(r)
        if not todo:
            return

        try:
            new = replace_ink(data, pages, keep_original=self.keep_original, marks=marks,
                              in_place=in_place)
        except RewriteError as exc:
            for r in todo:
                self._fail(r, f"not rewritten: {exc}", out)
            return

        # Keep the original first: nothing is rewritten unless it is safe in Notion.
        name = first["notebook_rel_path"].rsplit("/", 1)[-1]
        stamp = time.strftime("%Y%m%d-%H%M", time.gmtime(self.clock()))
        archived: dict[str, str] = {}
        for r in todo:
            if r["live"] and r["live"].get("archive"):  # the first original is already kept
                archived[r["sync_key"]] = r["live"]["archive"]
                if r["via"] == "notion":  # untick here too, or the box would ask again
                    self._untick(_record(r), r["notion_page_id"], self.publisher.untick_clean)
                continue
            index = check_page(nb, r["page_id"])
            scan = render_page_png(nb, index)
            before = self.state.get(_record(r))
            current = self.publisher.last_edited(r["notion_page_id"])
            archived[r["sync_key"]] = f"{name.removesuffix('.note')} p{index + 1} {stamp}.zip"
            edited = self.publisher.archive_original(
                r["notion_page_id"], archived[r["sync_key"]],
                _zipped(name, only_page(data, r["page_id"])), scan,
            )
            if before and before.notion_last_edited == current:
                # Our own write; keep the conflict check meaningful for the owner's edits.
                self.state.set_last_edited(_record(r), edited)

        latest = writer.file_state(drive_id)
        if latest.get("md5Checksum") != meta.get("md5Checksum"):
            out.waiting += 1
            out.messages.append(f"{first['notebook_rel_path']}: changed while cleaning; "
                                "will try again")
            return
        writer.overwrite(drive_id, new)
        written = load_notebook(new)
        ids = [p.page_id for p in written.pages]
        for r in todo:
            out_key, mode = r["sync_key"], "replaced"
            if r["live"] and r["live"]["mode"] == "added" \
                    and r["live"]["original_key"] == r["sync_key"]:
                out_key, mode = r["live"]["out_key"], "added"
            elif self.keep_original:
                after = ids[ids.index(r["page_id"]) + 1]
                out_key, mode = f"{r['notebook_file_id']}:{after}", "added"
            if hasattr(self.state, "record_cleaned"):
                self.state.record_cleaned(out_key, r["sync_key"], mode, archived.get(r["sync_key"]))
        for r in todo:
            self.state.finish_cleanup(r["sync_key"], "done")
            done = "clean copy added after it" if self.keep_original else "rewritten"
            self.state.event(r["sync_key"], "cleaned", f"page {r['page_index'] + 1} {done}")
            out.cleaned += 1

    def _is_older(self, nb, req: dict, noted: dict[int, str]) -> bool:
        """Whether the page in the notebook has changed since it was read into state."""
        index = next((i for i, p in enumerate(nb.pages) if p.page_id == req["page_id"]), None)
        if index is None:
            return False
        # A page with Claude's notes on it goes by the hash it had without them.
        found = page_hash(nb, index, noted.get(index))
        alias = getattr(self.state, "page_alias", None)
        return (alias(found) if alias else found) != req["content_hash"]

    def _record_key(self, sync_key: str) -> str:
        """The record a page is kept on (its section's in a split notebook)."""
        find = getattr(self.state, "record_key", None)
        return find(sync_key) if find else sync_key

    # --- undo -----------------------------------------------------------------------------
    def _undo(self, out: CleanupSummary) -> None:
        """Undo asked for (circled u, or the record's "Undo clean-up" box): an added clean page
        is taken out again; a page cleaned in place gets its archived ink back. The notebook as
        it is now is archived in Notion first, so ink written since the clean-up isn't lost."""
        fetch = getattr(self.publisher, "undo_requests", None)
        for notion_id in fetch() if fetch else []:
            key = self.state.sync_key_for(notion_id)
            if key and self.state.request_undo(key, "notion"):
                self.state.event(key, "undo-requested", "Undo clean-up ticked in Notion")
        pending = [r for r in self.state.pending_undos() if self._allowed_undo(r)]
        if not pending:
            return
        if not self.has_full_access():
            out.messages.append(f"{len(pending)} undo(s) wait: connect Google Drive again with "
                                "full access (status page, /drive)")
            return
        writer = self.writer_factory()
        by_file: dict[str, list[dict]] = {}
        for req in pending:
            by_file.setdefault(req["notebook_file_id"], []).append(req)
        for reqs in by_file.values():
            job = ("undo", reqs[0]["notebook_file_id"], reqs[0]["fingerprint"],
                   tuple(r["sync_key"] for r in reqs))
            if self.backoff.waiting(job):
                out.waiting += len(reqs)
                continue
            try:
                self._undo_file(writer, reqs, out)
                self.backoff.ok(job)
            except Exception as exc:
                self.backoff.failed(job)
                log.exception("undo failed for %s", reqs[0]["notebook_rel_path"])
                out.messages.append(f"{reqs[0]['notebook_rel_path']}: undo: {exc}")

    def _allowed_undo(self, req: dict) -> bool:
        if not self.notebooks:
            return True
        name = req["notebook_rel_path"].rsplit("/", 1)[-1].lower().removesuffix(".note")
        if name in self.notebooks:
            return True
        self._fail_undo(req, "clean-up is limited to other notebooks (clean_notebooks)", None)
        return False

    def _fail_undo(self, req: dict, why: str, out: CleanupSummary | None) -> None:
        self.state.finish_undo(req["sync_key"], "failed", why)
        self.state.event(req["sync_key"], "undo-failed", why)
        self._untick_failed(req, "untick_undo")
        if out is not None:
            out.failed += 1
            out.messages.append(f"{req['notebook_rel_path']} p{req['page_index'] + 1}: {why}")

    def _undo_file(self, writer, reqs: list[dict], out: CleanupSummary) -> None:
        first = reqs[0]
        drive_id = first["source_id"]
        if not drive_id or not first["complete"]:
            out.waiting += 1
            return
        meta = writer.file_state(drive_id)
        if meta.get("trashed"):
            for r in reqs:
                self._fail_undo(r, "notebook is no longer on Drive", out)
            return
        if meta.get("md5Checksum") != first["fingerprint"]:
            out.waiting += 1
            return  # changed since the last sync: read the new version first
        if self.clock() - _ts(meta["modifiedTime"]) < self.quiet_seconds:
            out.waiting += 1
            return
        data = writer.download(drive_id)
        if hashlib.md5(data).hexdigest() != meta.get("md5Checksum"):
            out.waiting += 1
            return

        new, done = data, []
        for r in reqs:
            job = self.state.cleaned_for(r["sync_key"])
            if job is None:
                self._fail_undo(r, "InkBridge has no clean-up of this page to undo", out)
                continue
            page_id = job["out_key"].split(":", 1)[1]
            try:
                if job["mode"] == "added":
                    new = remove_page(new, page_id)
                else:
                    owner = self.state.get(self._record_key(job["original_key"]))
                    original = self.publisher.original_file(owner.notion_page_id, job["archive"]) \
                        if owner and job["archive"] else None
                    if original is None:
                        raise RewriteError("the archived original isn't in Notion any more")
                    with zipfile.ZipFile(io.BytesIO(original)) as z:
                        note = next(n for n in z.namelist() if n.endswith(".note"))
                        new = restore_page(new, page_id, z.read(note))
                job["mark_off"] = False
                if r["via"] != "redo":  # after a redo the mark has to ask again
                    marked = job["original_key"]
                    bare = _without_mark(new, marked.split(":", 1)[1],
                                         by_hand=self.state.cleanup_via(marked) == "mark")
                    if bare is not None:
                        new, job["mark_off"] = bare, True
            except (RewriteError, StopIteration, zipfile.BadZipFile) as exc:
                self._fail_undo(r, f"not undone: {exc or 'archive holds no notebook'}", out)
                continue
            done.append((r, job))
        if not done:
            return

        # Keep the notebook as it is now (with anything written since the clean-up).
        name = first["notebook_rel_path"].rsplit("/", 1)[-1]
        stamp = time.strftime("%Y%m%d-%H%M", time.gmtime(self.clock()))
        nb = load_notebook(data)
        ids = [p.page_id for p in nb.pages]
        for r, job in done:
            # on the marked page's record, which stays (an added clean page's record goes)
            key = self._record_key(job["original_key"])
            rec = self.state.get(key)
            if rec is None:
                key, rec = _record(r), self.state.get(_record(r))
            index = ids.index(r["page_id"]) if r["page_id"] in ids else r["page_index"]
            current = self.publisher.last_edited(rec.notion_page_id)
            edited = self.publisher.archive_original(
                rec.notion_page_id, f"{name.removesuffix('.note')} p{index + 1} {stamp} undo.zip",
                _zipped(name, only_page(data, r["page_id"]) if r["page_id"] in ids else data),
                None, untick="Undo clean-up",
            )
            if rec.notion_last_edited == current:
                self.state.set_last_edited(key, edited)
            if key != _record(r) and r["via"] == "notion":
                self.publisher.untick_undo(r["notion_page_id"])

        latest = writer.file_state(drive_id)
        if latest.get("md5Checksum") != meta.get("md5Checksum"):
            out.waiting += 1
            out.messages.append(f"{first['notebook_rel_path']}: changed while undoing; "
                                "will try again")
            return
        writer.overwrite(drive_id, new)
        for r, job in done:
            self.state.finish_undo(r["sync_key"], "done")
            if r["via"] == "redo":
                # put back to be cleaned again: its mark asks again once the page is read
                self.state.set_cleaned_status(job["out_key"], "redone")
                self.state.forget_cleanup(job["original_key"])
                self.state.event(r["sync_key"], "clean-undone",
                                 "page put back as written, to be cleaned again")
                out.undone += 1
                continue
            self.state.set_cleaned_status(job["out_key"], "undone")
            if hasattr(self.state, "drop_mark_request"):  # the old circled c asks no more
                self.state.drop_mark_request(job["original_key"])
            if job["mark_off"]:
                self.state.mark_taken_off(job["original_key"])
            what = "clean page removed" if job["mode"] == "added" else "page put back as written"
            self.state.event(r["sync_key"], "clean-undone", what)
            out.undone += 1


def _without_mark(data: bytes, page_id: str, by_hand: bool) -> bytes | None:
    try:
        return take_off_mark(data, page_id, by_hand)
    except Exception as exc:  # noqa: BLE001 - the undo itself matters more
        log.warning("undo: the circled mark stays on the page: %s", exc)
        return None


def _service_down(exc: Exception) -> bool:
    """A failure of Claude's service or the network, not of this page: any reply with an HTTP
    status (busy, out of credit, a bad key) or none at all."""
    return isinstance(getattr(exc, "status_code", None), int) or is_transient(exc)


def _record(req: dict) -> str:
    """The key of the record a request's page is kept on."""
    return req.get("record_key") or req["sync_key"]


def _on_section(req: dict) -> bool:
    return _record(req) != req["sync_key"]


def split_keywords(markdown: str) -> tuple[str, list[str]]:
    """A restructured page's closing "Keywords: a, b" line, taken off: (page, keywords)."""
    lines = markdown.rstrip().splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip().lower().startswith(("keywords:", "**keywords:**")):
        words = lines.pop().split(":", 1)[1].replace("*", "")
        return "\n".join(lines).rstrip() + "\n", [
            w.strip() for w in words.split(",") if w.strip()][:2]
    return markdown, []


def _star_pixels(page) -> list[tuple]:
    """The page's tablet stars (FIVESTAR, kept in pen space like TOTALPATH) as pixel boxes."""
    out = []
    for entry in getattr(page.metadata, "five_star", None) or []:
        try:
            n = [int(float(v)) for v in str(entry).split(",")[:10]]
        except ValueError:
            continue
        if len(n) == 10:
            xs = [(SPACE_W - b) / SCALE for b in n[1::2]]
            ys = [a / SCALE for a in n[0::2]]
            out.append((min(xs), min(ys), max(xs), max(ys)))
    return out


_SKETCH_LINE = re.compile(r"^\[sketch:", re.MULTILINE)


def _close(a, b, step: float) -> bool:
    """Within a ruled line of each other, across or down the page."""
    return (a[0] - step < b[2] and b[0] - step < a[2]
            and a[1] - step < b[3] and b[1] - step < a[3])


def _join_links(items, whole, groups: list[set[int]], stars, step: float) -> list[set[int]]:
    """Sketch groups with the strokes no sketch took that lie inside one, or reach from one
    sketch to another (the line linking two circled words): those join the sketches they touch
    into one. Text items and the writer's star stay out."""
    pad = 0.25 * step
    for n, it in enumerate(items):
        b = whole[n]
        if it.kind == "text" or b is None or any(n in g for g in groups) \
                or any(_overlap(b, st) > 0.5 for st in stars):
            continue
        touch, inside = [], False
        for g in groups:
            gb = box_of(whole, sorted(g))
            if _overlap(b, (gb[0] - pad, gb[1] - pad, gb[2] + pad, gb[3] + pad)) > 0:
                touch.append(g)
                inside = inside or _overlap(b, gb) > 0.8
        if len(touch) > 1 or inside:
            groups = [g for g in groups if g not in touch] + [set().union(*touch) | {n}]
    return groups


def _overlap(a, b) -> float:
    """How much of box `a` lies inside box `b` (0 to 1)."""
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    area = max(1.0, (a[2] - a[0]) * (a[3] - a[1]))
    return max(0.0, w) * max(0.0, h) / area


def _rows(box, step: float) -> int:
    """Ruled lines a sketch takes, with a blank one above it."""
    return int(-(-(box[3] - box[1]) // step)) + 1


def _add_sketches(strokes, image, sketches, placed, rules, step):
    """The restructured page with each sketch below the notes, one under another, from the
    next ruled line down; it keeps its size and its place across the page."""
    bottom = max((b[3] for _, _, b in placed), default=rules[0] if rules else 0)
    out = list(strokes)
    seq = max((s.seq for s in out), default=0)
    for box, drawn in sketches:
        top = next((r for r in rules if r > bottom + 0.5 * step), bottom + step) + 0.25 * step
        dy = top - box[1]
        if box[3] + dy > PAGE_H - 40:
            log.warning("a sketch didn't fit under the restructured notes")
            continue
        for s in drawn:
            seq += 1
            out.append(s.moved(0, dy).with_seq(seq))
        bottom = box[3] + dy
    if len(out) == len(strokes):
        return strokes, image
    return out, render_strokes(out)


def _span(text: str, a: int, b: int, box, font: bytes | None):
    """The box of characters a..b of a written line (box = the whole line), measured with
    the font's own widths when there is one, else as if every character were as wide."""
    x0, y0, x1, y1 = box
    if font:
        f = _measure_font(font)
        whole = max(1.0, f.getlength(text))
        left, right = f.getlength(text[:a]) / whole, f.getlength(text[:b]) / whole
    else:
        left, right = a / max(1, len(text)), b / max(1, len(text))
    return (round(x0 + (x1 - x0) * left) - 6, y0 - 6, round(x0 + (x1 - x0) * right) + 6, y1 + 6)


_FONTS: dict[int, object] = {}


def _measure_font(font: bytes):
    key = hash(font)
    if key not in _FONTS:
        from PIL import ImageFont
        _FONTS.clear()
        _FONTS[key] = ImageFont.truetype(io.BytesIO(font), 100)
    return _FONTS[key]


def _word_box(placed, word: str, font: bytes | None = None):
    """Where a keyword is written on the restructured page (its row, from where the word
    starts), or None when it isn't written there."""
    want = word.lower().strip()
    for _, text, box in placed:
        at = text.lower().find(want)
        if want and at >= 0 and text:
            return _span(text, at, at + len(want), box, font)
    return None


def _stem(word: str) -> str:
    """A keyword for spotting repeats: lower case, a plural's "s" or "es" dropped."""
    w = " ".join(word.lower().split())
    for end in ("ies", "es", "s"):
        if len(w) > len(end) + 2 and w.endswith(end) and not w.endswith("ss"):
            return w[: -len(end)] + ("y" if end == "ies" else "")
    return w


_HEADING = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")


def _words(text: str) -> str:
    """A heading's words for comparing: lower case, no dates, marks or punctuation."""
    text = re.sub(r"\d{1,4}[/.-]\d{1,2}(?:[/.-]\d{1,4})?", " ", text.lower())
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def _phrase_box(placed, words: str, taken: list,
                font: bytes | None = None) -> tuple[float, tuple | None]:
    """The run of words on the restructured page that reads most like `words` (a heading
    the writer marked mid-sentence, left in its sentence), and how alike they are."""
    want = words.split()
    best, where = 0.0, None
    for _, text, box in placed:
        tokens = [(m.start(), m.end()) for m in re.finditer(r"\S+", text or "")]
        for i in range(len(tokens) - len(want) + 1):
            a, b = tokens[i][0], tokens[i + len(want) - 1][1]
            r = difflib.SequenceMatcher(None, " ".join(want), _words(text[a:b])).ratio()
            if r > best:
                cand = _span(text, a, b, box, font)
                if cand not in taken:
                    best, where = r, cand
    return best, where


def _tablet_headings(transcript: str, own: PageMarks, page_h: int,
                     heads: list[tuple[str, tuple]], placed=(),
                     font: bytes | None = None) -> list[tuple[int, tuple]]:
    """Which of the restructured page's headings (text, box) stand for the headings the
    writer marked on the tablet: (index in `own.titles`, new box) for each one found. Only
    those become tablet titles, so section labels the restructure adds ("Decisions",
    "Actions") or a title line the writer didn't mark stay plain writing.

    Each tablet heading is first matched to a heading in the transcript (same Markdown level
    as the tablet's, nearest in its place down the page), then to the restructured heading
    that reads most like it (the restructure may have fixed its spelling), else to the words
    in a written line that read like it (a heading word left in its sentence)."""
    lines = [s for s in transcript.splitlines() if s.strip()]
    found = [(n, len(m.group(1)), _words(m.group(2))) for n, s in enumerate(lines)
             if (m := _HEADING.match(s.strip()))]
    found = [f for f in found if f[2]]
    chosen: list[tuple[int, str]] = []
    used: set[int] = set()
    order = sorted(range(len(own.titles)), key=lambda i: own.titles[i][0][1])
    for i in order:
        box, level = own.titles[i]
        free = [f for f in found if f[0] not in used]
        same = [f for f in free if f[1] == level] or free
        if not same:
            continue
        where = box[1] / max(1, page_h)
        best = min(same, key=lambda f: abs(f[0] / max(1, len(lines)) - where))
        used.add(best[0])
        chosen.append((i, best[2]))
    out: list[tuple[int, tuple]] = []
    taken: set[int] = set()
    for i, words in chosen:
        score, pick = 0.0, None
        for k, (text, _) in enumerate(heads):
            if k in taken:
                continue
            r = difflib.SequenceMatcher(None, words, _words(text)).ratio()
            if r > score:
                score, pick = r, k
        # or left in its sentence: the title box goes over the words where they're written
        r, box = _phrase_box(placed, words, [b for _, b in out], font)
        if pick is not None and score >= 0.6 and score >= r:
            taken.add(pick)
            out.append((i, heads[pick][1]))
        elif box is not None and r >= 0.6:
            out.append((i, box))
    return out


def _follow(own: PageMarks, ink, placed) -> PageMarks | None:
    """The page's own titles and keywords moved onto the redrawn line they were on: the line
    whose original ink overlaps the title's box most. None when the page has neither."""
    if not own.titles and not own.keywords:
        return None
    boxes = [stroke_box(s) for s in ink]

    def moved(box):
        best, score = None, 0.0
        for item, new in placed:
            xs = [boxes[i] for i in item.strokes if i < len(boxes)]
            if not xs:
                continue
            was = (min(b[0] for b in xs), min(b[1] for b in xs),
                   max(b[2] for b in xs), max(b[3] for b in xs))
            w = min(was[2], box[2]) - max(was[0], box[0])
            h = min(was[3], box[3]) - max(was[1], box[1])
            if w > 0 and h > 0 and w * h > score:
                best, score = new, w * h
        if best is None:
            return box
        pad = 8
        return (round(best[0]) - pad, round(best[1]) - pad, round(best[2]) + pad,
                round(best[3]) + pad)

    return PageMarks(titles=[(moved(b), lvl) for b, lvl in own.titles], styles=own.styles,
                     keywords=[(w, moved(b) if b else None) for w, b in own.keywords])


def _zipped(name: str, data: bytes) -> bytes:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, data)
    return archive.getvalue()
