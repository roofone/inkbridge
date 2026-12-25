"""Outbound sync: notebook pages -> Notion. Idempotent by design (see docs/SYNC_PROTOCOL.md)."""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Protocol

from inkbridge.adapters.notion.publisher import Publisher
from inkbridge.adapters.supernote.parser import parse_notebook
from inkbridge.ai.transcriber import Transcriber
from inkbridge.models import (
    CLEAN_MARK,
    NOTES_MARK,
    RESTRUCTURE_MARK,
    UNDO_MARK,
    NotebookFile,
    RunSummary,
    Transcript,
    split_marks,
)
from inkbridge.rendering.png import render_page_png
from inkbridge.storage.state import META_VERSION, StateStore
from inkbridge.sync.retry import retry
from inkbridge.sync.selection import Selection

log = logging.getLogger(__name__)


# Bump to rewrite already-published page bodies once (see _reformat_once).
FORMAT_VERSION = "1"
# Bump to name already-published pages that have no heading once (see _name_untitled_once).
TITLE_VERSION = "1"


def _is_section(sync_key: str) -> bool:
    return "#" in sync_key or sync_key.endswith(":start")


_H1 = re.compile(r"^#\s+\S")


def _sections(pages, transcripts):
    """Yield (section record, member pages, markdown) in notebook order.

    A section starts at each level-1 heading line and runs until the next one, possibly over
    several pages. Text before the first heading is its own section, keyed ":start"."""
    sections: list[dict] = []
    current = None
    for page in pages:
        heading_no = 0
        for line in transcripts.get(page.sync_key, "").splitlines():
            if _H1.match(line.strip()):
                current = {"start": page, "n": heading_no, "lines": [], "members": []}
                sections.append(current)
                heading_no += 1
            elif current is None:
                if not line.strip():
                    continue
                current = {"start": page, "n": None, "lines": [], "members": []}
                sections.append(current)
            current["lines"].append(line)
            if not current["members"] or current["members"][-1] is not page:
                current["members"].append(page)
        if current is not None and (not current["members"] or current["members"][-1] is not page):
            current["members"].append(page)  # a blank page still belongs to the section
    for sec in sections:
        start, members = sec["start"], sec["members"]
        markdown = "\n".join(sec["lines"]).strip()
        page_id = f"{start.page_id}#{sec['n']}" if sec["n"] is not None else "start"
        h = hashlib.sha256(markdown.encode())
        for m in members:
            h.update(m.content_hash.encode())
        keywords = tuple(dict.fromkeys(k for m in members for k in m.keywords))
        record = replace(
            start,
            page_id=page_id,
            headings=(),
            keywords=keywords,
            recognized_text=None,
            content_hash=h.hexdigest(),
            starred=any(m.starred for m in members),
            stars=(),
        )
        yield record, members, markdown


_CONFLICT_COPY = re.compile(r"^(?P<name>.+?)_CONFLICT_[^/]*\.note$", re.IGNORECASE)


def conflict_copies(paths) -> set[str]:
    """Notebooks the tablet set aside after a sync conflict ("<name>_CONFLICT_<time>.note")
    while the notebook itself is there. They hold the same pages under the same IDs, so syncing
    both would switch each record back and forth."""
    have = {p.lower() for p in paths}
    return {p for p in paths if (m := _CONFLICT_COPY.match(p))
            and f"{m['name']}.note".lower() in have}


def _same_task(old: str, new: str) -> bool:
    """Whether two checkbox texts are one task read twice: nearly the same words in any order,
    and the same numbers. A different name or date makes it another task."""
    a, b = (re.sub(r"[^\w\s]", "", t.lower()).split() for t in (old, new))
    if not a or not b or re.findall(r"\d+", " ".join(sorted(a))) != re.findall(
            r"\d+", " ".join(sorted(b))):
        return False
    return max(difflib.SequenceMatcher(None, " ".join(x), " ".join(y)).ratio()
               for x, y in ((a, b), (sorted(a), sorted(b)))) >= 0.85


# What sets a remark off from the task before it. A hyphen or colon inside a word or time isn't one.
_REMARK = re.compile(r"\s+[-–—]+\s+|\s*[—;(]\s*|[,:.]\s+")


def _same_but_remark(old: str, new: str) -> bool:
    """Whether one text is the other plus a remark after it ("Call Sam — before lunch"), as when
    a restructure puts the remark on a line of its own."""
    a, b = (" ".join(re.sub(r"[^\w\s]", "", t.lower()).split()) for t in (old, new))
    long, short = (old, b) if len(a) > len(b) else (new, a)
    return len(short.split()) >= 2 and any(
        " ".join(re.sub(r"[^\w\s]", "", long[:m.start()].lower()).split()) == short
        for m in _REMARK.finditer(long))


def _tag_hash(page, notebook: str | None) -> str:
    """What the page's Notion tag columns should hold, including its notebook link and page
    number (pages are renumbered when one is moved out, added or reordered)."""
    key = f"{page.meta_hash}:{notebook or ''}:{page.page_index}"
    return hashlib.sha256(key.encode()).hexdigest()


class Source(Protocol):
    def list_notebooks(self): ...
    def read_bytes(self, nb: NotebookFile) -> bytes: ...


class SyncEngine:
    def __init__(
        self,
        source: Source,
        publisher: Publisher,
        transcriber: Transcriber,
        state: StateStore,
        page_limit: int = 0,
        retry_attempts: int = 4,
        retry_delay: float = 2.0,
        selection: Selection | None = None,
        split: Selection | None = None,
    ) -> None:
        self.source = source
        self.publisher = publisher
        self.transcriber = transcriber
        self.state = state
        self.page_limit = page_limit
        self.retry_attempts = retry_attempts
        self.retry_delay = retry_delay
        self.selection = selection or Selection()
        # Notebooks published as one record per marked heading: those whose "Split by heading"
        # box is ticked in the Notebooks database, plus any matching the older `split` option
        # (their box gets ticked, so the choice moves to Notion).
        self.split = split
        self._split_ids: set[str] = set()
        self._split_fetched = False
        self._ticked: set[str] = set()

    def _retry(self, fn, on_retry=None):
        return retry(fn, self.retry_attempts, self.retry_delay, on_retry=on_retry)

    def _reformat_once(self, run_id: int) -> None:
        """Pages published before inline formatting showed "**" and "<u>" as literal text.
        Rewrite those blocks once, in place (no transcription)."""
        self._once(run_id, "format_version", FORMAT_VERSION, "reformat_blocks", "reformatted")

    def _name_untitled_once(self, run_id: int) -> None:
        """Pages with no heading used to be called "<notebook> p<N>". Name them from their
        first line once, as new pages are."""
        self._once(run_id, "title_version", TITLE_VERSION, "name_untitled", "renamed")

    def _once(self, run_id: int, meta: str, version: str, method: str, action: str) -> None:
        """Run a publisher method on every published page, once per version, skipping pages
        edited in Notion since our last write."""
        if self.state.get_meta().get(meta) == version:
            return
        change = getattr(self.publisher, method, None)
        if change is None:
            return
        failed = False
        for key, notion_id, last in self.state.synced_pages():
            try:
                if last and self._retry(lambda n=notion_id: self.publisher.last_edited(n)) != last:
                    continue  # edited in Notion: leave it
                if self._retry(lambda n=notion_id: change(n)):
                    edited = self._retry(lambda n=notion_id: self.publisher.last_edited(n))
                    self.state.set_last_edited(key, edited)
                    self.state.log(run_id, key, action, notion_id)
            except Exception as exc:  # noqa: BLE001 - try again next run
                if getattr(exc, "status", None) == 404:
                    continue  # deleted in Notion: nothing to change
                failed = True
                self.state.log(run_id, key, "error", f"{action}: {exc}")
                log.warning("%s failed for %s: %s", method, key, exc)
        if not failed:
            self.state.set_meta(**{meta: version})

    def _file_is_current(self, nb: NotebookFile, now: datetime) -> bool:
        """True when this exact file version was fully synced, or failed and isn't due yet."""
        if not nb.fingerprint:
            return False
        prev = self.state.get_file(nb.key)
        if not prev or prev.fingerprint != nb.fingerprint:
            return False
        if prev.rel_path and prev.rel_path != nb.rel_path:
            return False  # renamed or moved on the tablet: same bytes, new name or folder
        if prev.complete:
            # Synced before a tag column existed: re-read once to backfill it.
            return prev.meta_version >= META_VERSION
        return bool(prev.retry_at) and datetime.fromisoformat(prev.retry_at) > now

    def run(self) -> RunSummary:
        summary = RunSummary()
        run_id = self.state.start_run()
        try:
            self._reformat_once(run_id)
            self._name_untitled_once(run_id)
            self._run(run_id, summary)
        except Exception as exc:  # source unreachable (e.g. Drive auth): record, then surface
            summary.errors += 1
            self.state.log(run_id, "source", "error", f"source: {exc}")
            raise
        finally:
            self.state.finish_run(run_id, summary)
        return summary

    def _split_option(self) -> str:
        return ",".join(self.split.include) if self.split and self.split.include else ""

    def _load_split_choice(self) -> None:
        """Read which notebooks are ticked "Split by heading" in Notion. Ticking or unticking a
        box doesn't change the file, so when the choice changed since last run every file is
        read again once (unchanged pages are still skipped without transcribing)."""
        stored = self.state.get_meta().get("split_state")
        fetch = getattr(self.publisher, "split_notebooks", None)
        ids = None
        if fetch is not None:
            try:
                ids = self._retry(fetch)
            except Exception as exc:  # noqa: BLE001 - keep last run's choice
                log.warning("couldn't read Split by heading from Notion: %s", exc)
        self._split_fetched = ids is not None
        if ids is None:  # Notion unreachable or no Notebooks database: keep the last choice
            self._split_ids = set(json.loads(stored)["ids"]) if stored else set()
            return
        self._split_ids = set(ids)
        current = json.dumps({"ids": sorted(ids), "option": self._split_option()})
        first_run_nothing_split = stored is None and not ids and not self._split_option()
        if current != stored and not first_run_nothing_split:
            self.state.invalidate_files()

    def _save_split_choice(self) -> None:
        if self._split_fetched:
            ids = sorted(self._split_ids | self._ticked)
            self.state.set_meta(
                split_state=json.dumps({"ids": ids, "option": self._split_option()})
            )

    def _splits(self, parsed, notebook: str | None) -> bool:
        if parsed.file_id in self._split_ids:
            return True
        if not (self.split and self.split.include and self.split.wants(parsed.rel_path)):
            return False
        tick = getattr(self.publisher, "tick_split", None)
        if notebook and tick is not None and parsed.file_id not in self._ticked:
            try:
                self._retry(lambda: tick(notebook))
                self._ticked.add(parsed.file_id)
            except Exception as exc:  # noqa: BLE001 - still split; tick again next time
                log.warning("couldn't tick Split by heading for %s: %s", parsed.rel_path, exc)
        return True

    def _run(self, run_id: int, summary: RunSummary) -> None:
        self._load_split_choice()
        complete = self._run_files(run_id, summary)
        self._save_split_choice()
        self._remove_gone(run_id, summary, complete)

    def _run_files(self, run_id: int, summary: RunSummary) -> bool:
        """Sync every changed file. True when every file was read to the end, so pages missing
        from a notebook really are gone (moved elsewhere or deleted), not just not read yet."""
        worked = 0  # pages rendered/transcribed/published this run (what page_limit caps)
        complete = True
        now = datetime.now(UTC)
        notebooks = self._retry(lambda: list(self.source.list_notebooks()))
        aside = conflict_copies([n.rel_path for n in notebooks])
        self._note_conflict_copies(run_id, aside)
        notebooks = [n for n in notebooks if n.rel_path not in aside]
        self._listing = notebooks
        if notebooks and not getattr(self.source, "modified_after", None):
            self.state.keep_files({n.key for n in notebooks})
        self._page_ids: dict[str, set[str]] = {}  # FILE_ID -> PAGEIDs, for files read this run
        for nb_file in notebooks:
            if not self.selection.wants(nb_file.rel_path):
                continue
            if self.page_limit and worked >= self.page_limit:
                complete = False
                break  # the rest waits for the next run; those files stay unmarked
            if self._file_is_current(nb_file, now):
                summary.files_skipped += 1
                continue

            try:
                data = self._retry(lambda nb=nb_file: self.source.read_bytes(nb))
                parsed = parse_notebook(data, nb_file.rel_path)
            except Exception as exc:  # one bad file must not stop the run
                complete = False
                summary.errors += 1
                self.state.log(run_id, nb_file.rel_path, "error", f"read/parse: {exc}")
                self.state.file_failed(nb_file, f"read/parse: {exc}")
                log.exception("failed to read %s", nb_file.rel_path)
                continue

            # A page Claude's notes were added to still counts as the page it was.
            parsed.pages = [replace(p, content_hash=self.state.page_alias(p.content_hash))
                            for p in parsed.pages]
            self.state.tablet_notes_seen(parsed.file_id, parsed.noted)
            self._page_ids[parsed.file_id] = {p.page_id for p in parsed.pages}
            self.state.set_file_path(parsed.file_id, parsed.rel_path)
            file_errors: list[str] = []
            truncated = False
            split = False
            # Pages InkBridge filed into the notebook (ADR 0014) are Notion pages, not notes:
            # marks on them become proposed edits (sync/annotations.py).
            filed = self.state.filed_page_ids(parsed.file_id)
            wanted = [p for p in parsed.pages
                      if p.page_id not in filed and self.selection.wants_page(p.keywords)]
            notebook = None
            if wanted:
                try:
                    notebook = self._notebook(parsed)
                except Exception as exc:  # pages still sync; the link is filled in next time
                    summary.errors += 1
                    file_errors.append(f"notebook row: {exc}")
                    self.state.log(run_id, nb_file.rel_path, "error", f"notebook row: {exc}")
                    log.exception("failed to update notebook row for %s", nb_file.rel_path)
            if wanted and self._splits(parsed, notebook):
                budget = self.page_limit - worked if self.page_limit else 0
                used, truncated = self._sync_split(
                    run_id, parsed, wanted, notebook, summary, file_errors, budget
                )
                worked += used
                wanted = []  # handled as sections
                split = True
            for page in wanted:
                key = page.sync_key
                prev = self.state.get(key)
                if not prev:
                    try:
                        prev = self._adopt_moved(run_id, page, summary)
                    except Exception as exc:  # noqa: BLE001 - publish it as a new page instead
                        self.state.log(run_id, key, "error", f"move: {exc}")
                        log.warning("couldn't check %s for a move: %s", key, exc)
                tag_hash = _tag_hash(page, notebook)

                if prev and prev.content_hash == page.content_hash:
                    if prev.meta_hash == tag_hash:
                        summary.skipped += 1
                        continue
                    # Ink unchanged, tags changed (or never written): update columns only.
                    # Cheap (no render or transcription), so it doesn't count toward page_limit.
                    try:
                        self._retag(run_id, page, prev, summary, notebook, tag_hash)
                    except Exception as exc:
                        summary.errors += 1
                        file_errors.append(f"p{page.page_index + 1}: {exc}")
                        self.state.log(run_id, key, "error", str(exc))
                        log.exception("failed to retag %s", key)
                    continue
                if self.page_limit and worked >= self.page_limit:
                    truncated = True
                    break
                worked += 1

                try:
                    action = self._sync_page(
                        run_id, parsed, page, prev, summary, notebook, tag_hash
                    )
                    if action:
                        summary.details.append(
                            f"{action} {page.notebook_name} p{page.page_index + 1}"
                        )
                except Exception as exc:
                    summary.errors += 1
                    file_errors.append(f"p{page.page_index + 1}: {exc}")
                    self.state.log(run_id, key, "error", str(exc))
                    log.exception("failed to sync %s", key)

            if wanted and not file_errors and not truncated:
                # Section records from when this notebook was split are now duplicates.
                keys = self.state.keys_for_file(parsed.file_id)
                self._retire(run_id, [k for k in keys if _is_section(k)])
            if not split and not file_errors and not truncated:
                # Pages no longer in this notebook: moved to another one or deleted on the
                # tablet. Removed at the end of the run, once a move has had its chance to
                # hand the record to the new notebook.
                present = {p.sync_key for p in parsed.pages}
                gone = [
                    k for k in self.state.keys_for_file(parsed.file_id)
                    if not _is_section(k) and k not in present
                ]
                self._add_gone(gone)
            if file_errors:
                complete = False
                self.state.file_failed(nb_file, "; ".join(file_errors))
            elif truncated:
                complete = False
            else:
                self.state.file_done(nb_file)
        return complete

    def _note_conflict_copies(self, run_id: int, aside: set[str]) -> None:
        now = json.dumps(sorted(aside)) if aside else None
        before = self.state.get_meta().get("conflict_copies")
        if now == before:
            return
        self.state.set_meta(conflict_copies=now)
        for path in sorted(aside - set(json.loads(before or "[]"))):
            self.state.log(run_id, path, "conflict-copy", "set aside by the tablet: not synced")
            log.warning("%s is a sync conflict copy made by the tablet: not synced", path)

    def _edited_in_notion(self, key: str, notion_id: str, last: str | None, page) -> str | None:
        """When the owner edited the record since InkBridge wrote it, else None. Ticking a box
        moves Notion's edit time too, so then the page itself is compared."""
        current = self._retry(lambda: self.publisher.last_edited(notion_id))
        if not last or current == last or untouched(
                self.state, self.publisher, key, notion_id, page):
            return None
        return current

    def _write(self, key: str, notion_id: str, write):
        """Rewrite a record. One left half-written by a failure is InkBridge's own doing, not an
        edit by the owner, so the next try may write over it."""
        self.state.set_last_edited(key, None)  # in case the app stops midway
        try:
            return self._retry(write)
        except Exception:
            try:
                self.state.set_last_edited(key, self.publisher.last_edited(notion_id))
            except Exception as exc:  # noqa: BLE001 - it stays free to be written over
                log.info("couldn't read %s after a failed write: %s", notion_id, exc)
            raise

    # --- pages moved between notebooks, or deleted, on the tablet -----------------------
    def _add_gone(self, keys) -> None:
        if not keys:
            return
        stored = json.loads(self.state.get_meta().get("gone_keys") or "[]")
        self.state.set_meta(gone_keys=json.dumps(sorted(set(stored) | set(keys))))

    def _still_has(self, file_id: str, rel_path: str, page_id: str) -> bool:
        """Does the notebook a record came from still hold this page? A copy keeps it there;
        a move takes it out. A notebook no longer on the tablet holds nothing."""
        if file_id in self._page_ids:
            return page_id in self._page_ids[file_id]
        nb_file = next((f for f in self._listing if f.rel_path == rel_path), None)
        if nb_file is None:
            return False  # deleted, or renamed and changed: either way not read as that file
        if self._file_is_current(nb_file, datetime.now(UTC)):
            return True  # unchanged since its pages were synced
        data = self._retry(lambda: self.source.read_bytes(nb_file))
        parsed = parse_notebook(data, nb_file.rel_path)
        self._page_ids[parsed.file_id] = {p.page_id for p in parsed.pages}
        if parsed.file_id != file_id:
            return False  # another notebook now sits at that path
        return page_id in self._page_ids[file_id]

    def _adopt_moved(self, run_id, page, summary: RunSummary):
        """A page moved to this notebook on the tablet keeps its PAGEID. Hand its existing
        record over (no new transcription, Notion links kept) instead of making a second one.
        A record edited in Notion stays where it is."""
        old = self.state.moved_page(page)
        if not old:
            return None
        if self._still_has(old["notebook_file_id"], old["notebook_rel_path"], page.page_id):
            return None  # copied, not moved: both notebooks get a record
        notion_id = old["notion_page_id"]
        if self._edited_in_notion(old["sync_key"], notion_id, old["notion_last_edited"], page):
            self.state.log(run_id, page.sync_key, "kept", f"moved, but {notion_id} edited in Notion")
            return None
        self.state.rekey(old["sync_key"], page)
        self.state.log(run_id, page.sync_key, "moved", f"from {old['sync_key']}")
        summary.moved += 1
        summary.details.append(f"moved {page.notebook_name} p{page.page_index + 1}")
        return self.state.get(page.sync_key)

    def _remove_gone(self, run_id, summary: RunSummary, complete: bool) -> None:
        """Trash the records of pages no longer on the tablet, once every file was read in
        full (so a move has been seen at both ends). Covers notebooks deleted from Drive too."""
        if not complete:
            return
        gone = set(json.loads(self.state.get_meta().get("gone_keys") or "[]"))
        paths = {f.rel_path for f in self._listing}
        # Only a full listing says a notebook is gone: not an empty one (more likely a glitch)
        # nor one filtered by modification date.
        if self._listing and not getattr(self.source, "modified_after", None):
            for key, file_id, rel_path in self.state.page_files():
                if file_id not in self._page_ids and rel_path not in paths:
                    gone.add(key)  # its notebook is no longer on the tablet
        self.state.set_meta(gone_keys=None)  # any that fail are added back for next run
        keys = [k for k in sorted(gone) if self.state.get(k)]
        if keys:
            summary.removed += self._retire(run_id, keys, forget_kept=True)

    # --- notebooks split into one record per marked heading ---------------------------
    def _sync_split(self, run_id, parsed, wanted, notebook, summary, file_errors, budget):
        """Publish the notebook as sections: each starts at a # heading (the tablet's marked
        headings) and runs until the next one, across pages. Page transcripts are kept in
        state so only changed pages are transcribed. Returns (pages transcribed, truncated)."""
        pages = [replace(p, split=True) for p in wanted]
        transcripts: dict[str, str] = {}
        pngs: dict[str, bytes] = {}
        used = 0
        marks: dict[str, set[str]] = {}
        since = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        for page in pages:
            cached = self.state.get_transcript(page.sync_key, page.content_hash)
            lacks = getattr(self.state, "transcript_lacks_marks", None)
            if cached and not (lacks and lacks(page.sync_key, since)):
                # the page's clean-up marks are kept at the end of its saved transcript
                transcripts[page.sync_key], marks[page.sync_key] = split_marks(cached[0])
                continue
            if budget and used >= budget:
                return used, True  # publish once every page has a transcript
            used += 1
            try:
                png = render_page_png(parsed.notebook, page.page_index)
                pngs[page.sync_key] = png
                t = self._retry(lambda p=page, i=png: self.transcriber.transcribe(p, i))
            except Exception as exc:
                summary.errors += 1
                file_errors.append(f"p{page.page_index + 1}: {exc}")
                self.state.log(run_id, page.sync_key, "error", str(exc))
                log.exception("failed to transcribe %s", page.sync_key)
                return used, True
            found = {m for m, on in ((CLEAN_MARK, t.clean_up), (UNDO_MARK, t.undo_clean),
                                     (RESTRUCTURE_MARK, t.restructure),
                                     (NOTES_MARK, t.ask_notes)) if on}
            kept = t.markdown.rstrip() + "\n\n" + "\n".join(sorted(found)) if found \
                else t.markdown
            self.state.save_transcript(page.sync_key, page.content_hash, kept, t.source,
                                       marks_kept=True)
            transcripts[page.sync_key], marks[page.sync_key] = t.markdown, found

        produced: set[str] = set()
        sections = list(_sections(pages, transcripts))
        self._split_clean_requests(run_id, pages, sections, transcripts, marks)
        for section, members, markdown in sections:
            produced.add(section.sync_key)
            key = section.sync_key
            prev = self.state.get(key)
            tag_hash = _tag_hash(section, notebook)
            try:
                if prev and prev.content_hash == section.content_hash:
                    if prev.meta_hash == tag_hash:
                        summary.skipped += 1
                    else:
                        self._retag(run_id, section, prev, summary, notebook, tag_hash)
                    continue
                notion_id = prev.notion_page_id if prev else self._retry(
                    lambda k=key: self.publisher.find(k)
                )
                if prev and notion_id and (current := self._edited_in_notion(
                        key, notion_id, prev.notion_last_edited, section)):
                    summary.conflicts += 1
                    self.state.log(run_id, key, "conflict", f"notion edited at {current}")
                    continue
                images = []
                for m in members:
                    if m.sync_key not in pngs:
                        pngs[m.sync_key] = render_page_png(parsed.notebook, m.page_index)
                    images.append(pngs[m.sync_key])
                transcript = Transcript(markdown=markdown, source="sections")
                if notion_id:
                    edited = self._write(
                        key, notion_id,
                        lambda n=notion_id, sec=section, t=transcript, im=images: (
                            self.publisher.update(n, sec, t, im, notebook)
                        )
                    )
                    action = "updated"
                    summary.updated += 1
                else:
                    notion_id, edited, action = self._create(section, transcript, images, notebook)
                    if action == "created":
                        summary.created += 1
                    else:
                        summary.updated += 1
                self.state.upsert(section, notion_id, edited, "sections", tag_hash)
                asking = [m.page_id for m in members if NOTES_MARK in marks.get(m.sync_key, ())]
                self._notes_request(run_id, key, [m.sync_key for m in members], bool(asking),
                                    asking[0] if asking else None)
                self.state.log(run_id, key, action, notion_id)
                summary.details.append(f"{action} {section.notebook_name}: {transcript.title}")
                self._sync_tasks(section, notion_id, transcript, summary)
            except Exception as exc:
                summary.errors += 1
                file_errors.append(f"{key}: {exc}")
                self.state.log(run_id, key, "error", str(exc))
                log.exception("failed to sync section %s", key)
        stale = set(self.state.keys_for_file(parsed.file_id)) - produced
        if produced and not file_errors:
            # Per-page records from before the notebook was split are now duplicates.
            self._retire(run_id, [k for k in stale if not _is_section(k)])
        for key in stale:
            if _is_section(key):
                # Heading removed or re-marked on the tablet: the old record is left as is.
                self.state.log(run_id, key, "orphaned", "section no longer on the tablet")
        return used, False

    def _split_clean_requests(self, run_id, pages, sections, transcripts, marks) -> None:
        """Clean-up marks on pages of a split notebook: each page is kept on the first section
        record it belongs to (its original is archived there), then queued like any page."""
        save = getattr(self.state, "save_split_page", None)
        if save is None:
            return
        owner: dict[str, str] = {}
        for section, members, _ in sections:
            for m in members:
                owner.setdefault(m.sync_key, section.sync_key)
        for page in pages:
            found = (marks.get(page.sync_key) or set()) - {NOTES_MARK}
            if not found or page.sync_key not in owner:
                continue
            save(page, owner[page.sync_key])
            self.state.save_page_text(page.sync_key, page.content_hash,
                                      transcripts.get(page.sync_key, ""))
            self._clean_request(run_id, page.sync_key, page.content_hash, Transcript(
                markdown=transcripts.get(page.sync_key, ""), source="sections",
                clean_up=CLEAN_MARK in found, undo_clean=UNDO_MARK in found,
                restructure=RESTRUCTURE_MARK in found,
            ))

    def _retire(self, run_id, keys, forget_kept: bool = False) -> int:
        """Move records InkBridge replaced to Notion's trash (restorable there for 30 days).
        A record edited in Notion is kept, since it holds the user's own work; with forget_kept
        InkBridge also stops tracking it (its page is gone from the tablet). Returns how many
        were trashed."""
        trashed = 0
        for key in keys:
            prev = self.state.get(key)
            if not prev:
                continue
            try:
                current = self._retry(lambda n=prev.notion_page_id: self.publisher.last_edited(n))
                if prev.notion_last_edited and current != prev.notion_last_edited:
                    if forget_kept:
                        self.state.forget_page(key)
                        self.state.log(run_id, key, "kept", "gone from tablet, edited in Notion")
                    else:
                        self.state.log(run_id, key, "kept", "replaced, but edited in Notion")
                    continue
                self._retry(lambda n=prev.notion_page_id: self.publisher.trash(n))
            except Exception as exc:  # noqa: BLE001 - try again next time the file changes
                if forget_kept and getattr(exc, "status", None) == 404:
                    self.state.forget_page(key)  # already deleted in Notion
                    self.state.log(run_id, key, "forgotten", "gone from tablet and Notion")
                    continue
                self.state.log(run_id, key, "error", f"retire: {exc}")
                if forget_kept:
                    self._add_gone([key])
                continue
            if forget_kept:
                self.state.forget_page(key)
            else:
                self.state.delete_page(key)
            self.state.log(run_id, key, "trashed", prev.notion_page_id)
            trashed += 1
        return trashed

    def _notebook(self, parsed) -> str | None:
        """Notion row for this notebook in the Notebooks database, kept in step with renames
        and moves. Only calls Notion when the name or folder changed since last time."""
        first = parsed.pages[0] if parsed.pages else None
        folder = first.folder if first else ""
        h = hashlib.sha256(f"{parsed.name}\x00{folder}\x00{parsed.rel_path}".encode()).hexdigest()
        known = self.state.get_notebook(parsed.file_id)
        if known and known[1] == h:
            return known[0]
        notebook_id = self._retry(
            lambda: self.publisher.upsert_notebook(
                parsed.file_id, parsed.name, folder, parsed.rel_path, known[0] if known else None
            )
        )
        if notebook_id:
            self.state.save_notebook(parsed.file_id, notebook_id, h)
        return notebook_id

    def _sync_page(
        self, run_id, parsed, page, prev, summary: RunSummary, notebook=None, tag_hash=None
    ) -> str | None:
        key = page.sync_key
        if prev:
            notion_id = prev.notion_page_id
        else:
            notion_id = self._retry(lambda: self.publisher.find(key))
        if prev and notion_id and (current := self._edited_in_notion(
                key, notion_id, prev.notion_last_edited, page)):
            # Someone edited the Notion page since our last write: don't overwrite.
            summary.conflicts += 1
            self.state.log(run_id, key, "conflict", f"notion edited at {current}")
            return None

        png = render_page_png(parsed.notebook, page.page_index)
        transcript = self._retry(lambda: self.transcriber.transcribe(page, png))

        if notion_id:
            edited = self._write(
                key, notion_id, lambda: self.publisher.update(notion_id, page, transcript, png, notebook)
            )
            action = "updated"
        else:
            notion_id, edited, action = self._create(page, transcript, png, notebook)
        if action == "created":
            summary.created += 1
        else:
            summary.updated += 1
        self.state.upsert(page, notion_id, edited, transcript.source, tag_hash)
        self.state.log(run_id, key, action, notion_id)
        # Kept for the clean-up pass, which writes this text back in the owner's font.
        self.state.save_page_text(key, page.content_hash, transcript.markdown)
        self._clean_request(run_id, key, page.content_hash, transcript)
        self._notes_request(run_id, key, [key], transcript.ask_notes, page.page_id)
        try:
            self._sync_tasks(page, notion_id, transcript, summary)
        except Exception as exc:  # the page itself is saved; don't fail or redo it for this
            summary.errors += 1
            self.state.log(run_id, key, "error", f"tasks: {exc}")
            log.exception("failed to sync tasks for %s", key)
        return action

    def _clean_request(self, run_id, key: str, content_hash: str, transcript) -> None:
        """The page carries the circled-c mark: queue it for the clean-up pass (ADR 0013).
        After an undo the same mark is ignored until it has been taken off the page."""
        marked = getattr(transcript, "restructure", False) or getattr(transcript, "clean_up", False)
        undone = getattr(self.state, "undone_mark", None)
        if undone and undone(key):
            if not marked:
                self.state.mark_taken_off(key)
            elif not getattr(transcript, "undo_clean", False):
                self.state.log(run_id, key, "clean-skipped",
                               "clean-up was undone: take the circled mark off, then draw it "
                               "again (or tick Clean up) to clean this page again")
            transcript = _NoMarks(transcript)
        if getattr(transcript, "restructure", False):
            if self.state.request_cleanup(key, content_hash, "mark", style="restructure"):
                self.state.log(run_id, key, "clean-requested", "circled r on the page")
        elif getattr(transcript, "clean_up", False) and self.state.request_cleanup(
            key, content_hash, "mark"
        ):
            self.state.log(run_id, key, "clean-requested", "circled c on the page")
        if getattr(transcript, "undo_clean", False) and self.state.request_undo(key, "mark"):
            self.state.log(run_id, key, "undo-requested", "circled u on the page")

    def _notes_request(self, run_id, key: str, pages: list[str], marked: bool,
                       page_id: str | None) -> None:
        """The page carries the circled-? mark: notes are wanted on this record for as long as
        it does (ADR 0018). A clean-up takes the mark off the page, which isn't the owner
        changing their mind."""
        if marked:
            if self.state.ask_notes(key, True, page_id):
                self.state.log(run_id, key, "notes-requested", "circled ? on the page")
        elif not any(self.state.cleaned_for(p) for p in pages):
            self.state.ask_notes(key, False)

    def _sync_tasks(self, page, notion_id: str, transcript, summary: RunSummary) -> None:
        """One Tasks row per checkbox. New checkboxes get a row; a box ticked or unticked on the
        tablet updates Done, and crossing out its line closes it. Ticking it in Notion is never undone, and rows for checkboxes
        removed from the page are left alone."""
        seen: dict[str, int] = {}

        def id_of(text: str) -> str:
            norm = " ".join(re.sub(r"[^\w\s]", "", text.lower()).split())
            base = hashlib.sha256(norm.encode()).hexdigest()[:16]
            seen[base] = seen.get(base, 0) + 1
            return f"{page.sync_key}#{base}" + (f"-{seen[base]}" if seen[base] > 1 else "")

        tasks = [(id_of(text), text, done) for text, done in transcript.tasks]
        crossed = [id_of(text) for text in transcript.crossed_tasks]
        self._reworded_tasks(page.sync_key, tasks, crossed)
        known = self.state.get_tasks(page.sync_key)
        for task_id, text, done in tasks:
            if task_id in known:
                task_page, last_done = known[task_id]
                if last_done != done:
                    self._retry(lambda t=task_page, d=done: self.publisher.set_task_done(t, d))
                self.state.save_task(task_id, page.sync_key, task_page, done, text)
                continue
            task_page = self._retry(
                lambda tid=task_id, t=text, d=done: self.publisher.create_task(
                    tid, t, d, notion_id, page.notebook_name
                )
            )
            if not task_page:
                return  # no Tasks database: checkboxes stay as to-dos on the page only
            self.state.save_task(task_id, page.sync_key, task_page, done, text)
            summary.tasks += 1
        for task_id in crossed:  # crossed out since it was added: closed
            if task_id in known and not known[task_id][1]:
                task_page = known[task_id][0]
                self._retry(lambda t=task_page: self.publisher.set_task_done(t, True))
                self.state.save_task(task_id, page.sync_key, task_page, True)

    def _reworded_tasks(self, key: str, tasks, crossed) -> None:
        """A checkbox read with slightly other words (a fresh reading, a restructured page) is
        still the same task: its row is kept, not left behind beside a new one."""
        look = getattr(self.publisher, "task_state", None)
        known = self.state.get_tasks(key)
        here = {t[0] for t in tasks} | set(crossed)
        new = [t for t in tasks if t[0] not in known]
        left = [k for k in known if k not in here]
        if look is None or not new or not left:
            return
        texts = self.state.task_texts(key)
        rows = {}
        for old_id in left:
            row = self._retry(lambda p=known[old_id][0]: look(p))
            if row and not row[1]:  # deleted or done: a new checkbox is a new task
                rows[old_id] = row[0]
        pairs, free = [], list(rows)
        for same in (_same_task, _same_but_remark):  # the closest readings pair up first
            for t in new:
                if any(t is p[0] for p in pairs):
                    continue
                old_id = next((k for k in free if same(texts.get(k) or rows[k], t[1])), None)
                if old_id is not None:
                    free.remove(old_id)
                    pairs.append((t, old_id))
        for (task_id, text, _), old_id in pairs:
            title = rows.pop(old_id)
            # A title changed in Notion since is the owner's: it stays.
            renamed = texts.get(old_id) is not None and title != texts[old_id]
            self._retry(lambda p=known[old_id][0], i=task_id, t=None if renamed else text:
                        self.publisher.reword_task(p, i, t))
            self.state.reword_task(old_id, task_id, text)

    def _retag(self, run_id, page, prev, summary: RunSummary, notebook=None, tag_hash=None):
        key = page.sync_key
        notion_id = prev.notion_page_id
        if current := self._edited_in_notion(key, notion_id, prev.notion_last_edited, page):
            # Same rule as content: a page edited in Notion is left alone.
            summary.conflicts += 1
            self.state.log(run_id, key, "conflict", f"notion edited at {current}")
            return
        edited = self._write(
            key, notion_id, lambda: self.publisher.update_tags(notion_id, page, notebook))
        self.state.tags_updated(page, edited, tag_hash)
        self.state.log(run_id, key, "retagged", notion_id)
        summary.retagged += 1
        summary.details.append(f"retagged {page.notebook_name} p{page.page_index + 1}")

    def _create(self, page, transcript, png, notebook=None):
        """Create, without duplicating if a timed-out create actually landed in Notion."""
        retried = False

        def attempt():
            if retried:
                existing = self.publisher.find(page.sync_key)
                if existing:
                    edited = self.publisher.update(existing, page, transcript, png, notebook)
                    return existing, edited, "updated"
            notion_id, edited = self.publisher.create(page, transcript, png, notebook)
            return notion_id, edited, "created"

        def mark():
            nonlocal retried
            retried = True

        return self._retry(attempt, on_retry=mark)


def untouched(state, publisher, key: str, notion_id: str, page) -> bool:
    """Whether a record Notion calls edited still reads as InkBridge wrote it. False when that
    can't be told (no saved text, or a publisher that can't compare)."""
    compare = getattr(publisher, "unedited", None)
    text = state.last_page_text(key)
    if compare is None or text is None:
        return False
    try:
        closed = {line for kind in ("questions", "follow_ups")
                  for rec, line in state.weekly_seen(kind, done=True) if rec == notion_id}
        return compare(notion_id, page, text, **({"closed": closed} if closed else {}))
    except Exception as exc:  # noqa: BLE001 - leave the page alone when unsure
        log.warning("couldn't compare %s with its last version: %s", notion_id, exc)
        return False


class _NoMarks:
    """A transcript seen without its clean-up marks (they were already acted on)."""

    restructure = False
    clean_up = False

    def __init__(self, transcript) -> None:
        self.undo_clean = getattr(transcript, "undo_clean", False)
