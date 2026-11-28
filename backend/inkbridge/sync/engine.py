"""Outbound sync: notebook pages -> Notion. Idempotent by design (see docs/SYNC_PROTOCOL.md)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Protocol

from inkbridge.adapters.notion.publisher import Publisher
from inkbridge.adapters.supernote.parser import parse_notebook
from inkbridge.ai.transcriber import Transcriber
from inkbridge.models import NotebookFile, RunSummary
from inkbridge.rendering.png import render_page_png
from inkbridge.storage.state import META_VERSION, StateStore
from inkbridge.sync.retry import retry
from inkbridge.sync.selection import Selection

log = logging.getLogger(__name__)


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
    ) -> None:
        self.source = source
        self.publisher = publisher
        self.transcriber = transcriber
        self.state = state
        self.page_limit = page_limit
        self.retry_attempts = retry_attempts
        self.retry_delay = retry_delay
        self.selection = selection or Selection()

    def _retry(self, fn, on_retry=None):
        return retry(fn, self.retry_attempts, self.retry_delay, on_retry=on_retry)

    def _file_is_current(self, nb: NotebookFile, now: datetime) -> bool:
        """True when this exact file version was fully synced, or failed and isn't due yet."""
        if not nb.fingerprint:
            return False
        prev = self.state.get_file(nb.key)
        if not prev or prev.fingerprint != nb.fingerprint:
            return False
        if prev.complete:
            # Synced before a tag column existed: re-read once to backfill it.
            return prev.meta_version >= META_VERSION
        return bool(prev.retry_at) and datetime.fromisoformat(prev.retry_at) > now

    def run(self) -> RunSummary:
        summary = RunSummary()
        run_id = self.state.start_run()
        try:
            self._run(run_id, summary)
        except Exception as exc:  # source unreachable (e.g. Drive auth): record, then surface
            summary.errors += 1
            self.state.log(run_id, "source", "error", f"source: {exc}")
            raise
        finally:
            self.state.finish_run(run_id, summary)
        return summary

    def _run(self, run_id: int, summary: RunSummary) -> None:
        worked = 0  # pages rendered/transcribed/published this run (what page_limit caps)
        now = datetime.now(UTC)
        notebooks = self._retry(lambda: list(self.source.list_notebooks()))
        for nb_file in notebooks:
            if not self.selection.wants(nb_file.rel_path):
                continue
            if self.page_limit and worked >= self.page_limit:
                break  # the rest waits for the next run; those files stay unmarked
            if self._file_is_current(nb_file, now):
                summary.files_skipped += 1
                continue

            try:
                data = self._retry(lambda nb=nb_file: self.source.read_bytes(nb))
                parsed = parse_notebook(data, nb_file.rel_path)
            except Exception as exc:  # one bad file must not stop the run
                summary.errors += 1
                self.state.log(run_id, nb_file.rel_path, "error", f"read/parse: {exc}")
                self.state.file_failed(nb_file, f"read/parse: {exc}")
                log.exception("failed to read %s", nb_file.rel_path)
                continue

            file_errors: list[str] = []
            truncated = False
            for page in parsed.pages:
                if not self.selection.wants_page(page.keywords):
                    continue  # not tagged for Notion on the tablet
                key = page.sync_key
                prev = self.state.get(key)

                if prev and prev.content_hash == page.content_hash:
                    if prev.meta_hash == page.meta_hash:
                        summary.skipped += 1
                        continue
                    # Ink unchanged, tags changed (or never written): update columns only.
                    # Cheap (no render or transcription), so it doesn't count toward page_limit.
                    try:
                        self._retag(run_id, page, prev, summary)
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
                    action = self._sync_page(run_id, parsed, page, prev, summary)
                    if action:
                        summary.details.append(
                            f"{action} {page.notebook_name} p{page.page_index + 1}"
                        )
                except Exception as exc:
                    summary.errors += 1
                    file_errors.append(f"p{page.page_index + 1}: {exc}")
                    self.state.log(run_id, key, "error", str(exc))
                    log.exception("failed to sync %s", key)

            if file_errors:
                self.state.file_failed(nb_file, "; ".join(file_errors))
            elif not truncated:
                self.state.file_done(nb_file)

    def _sync_page(self, run_id, parsed, page, prev, summary: RunSummary) -> str | None:
        key = page.sync_key
        if prev:
            notion_id = prev.notion_page_id
        else:
            notion_id = self._retry(lambda: self.publisher.find(key))
        if prev and notion_id:
            # Someone edited the Notion page since our last write: don't overwrite.
            current = self._retry(lambda: self.publisher.last_edited(notion_id))
            if prev.notion_last_edited and current != prev.notion_last_edited:
                summary.conflicts += 1
                self.state.log(run_id, key, "conflict", f"notion edited at {current}")
                return None

        png = render_page_png(parsed.notebook, page.page_index)
        transcript = self._retry(lambda: self.transcriber.transcribe(page, png))

        if notion_id:
            edited = self._retry(lambda: self.publisher.update(notion_id, page, transcript, png))
            action = "updated"
        else:
            notion_id, edited, action = self._create(page, transcript, png)
        if action == "created":
            summary.created += 1
        else:
            summary.updated += 1
        self.state.upsert(page, notion_id, edited, transcript.source)
        self.state.log(run_id, key, action, notion_id)
        return action

    def _retag(self, run_id, page, prev, summary: RunSummary) -> None:
        key = page.sync_key
        notion_id = prev.notion_page_id
        current = self._retry(lambda: self.publisher.last_edited(notion_id))
        if prev.notion_last_edited and current != prev.notion_last_edited:
            # Same rule as content: a page edited in Notion is left alone.
            summary.conflicts += 1
            self.state.log(run_id, key, "conflict", f"notion edited at {current}")
            return
        edited = self._retry(lambda: self.publisher.update_tags(notion_id, page))
        self.state.tags_updated(page, edited)
        self.state.log(run_id, key, "retagged", notion_id)
        summary.retagged += 1
        summary.details.append(f"retagged {page.notebook_name} p{page.page_index + 1}")

    def _create(self, page, transcript, png):
        """Create, without duplicating if a timed-out create actually landed in Notion."""
        retried = False

        def attempt():
            if retried:
                existing = self.publisher.find(page.sync_key)
                if existing:
                    return existing, self.publisher.update(existing, page, transcript, png), "updated"
            notion_id, edited = self.publisher.create(page, transcript, png)
            return notion_id, edited, "created"

        def mark():
            nonlocal retried
            retried = True

        return self._retry(attempt, on_retry=mark)
