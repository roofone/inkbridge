"""Outbound sync: notebook pages -> Notion. Idempotent by design (see docs/SYNC_PROTOCOL.md)."""

from __future__ import annotations

import logging

from inkbridge.adapters.notion.publisher import Publisher
from inkbridge.adapters.supernote.parser import parse_notebook
from inkbridge.adapters.supernote.source import LocalFolderSource
from inkbridge.ai.transcriber import Transcriber
from inkbridge.models import RunSummary
from inkbridge.rendering.png import render_page_png
from inkbridge.storage.state import StateStore

log = logging.getLogger(__name__)


class SyncEngine:
    def __init__(
        self,
        source: LocalFolderSource,
        publisher: Publisher,
        transcriber: Transcriber,
        state: StateStore,
        page_limit: int = 0,
    ) -> None:
        self.source = source
        self.publisher = publisher
        self.transcriber = transcriber
        self.state = state
        self.page_limit = page_limit

    def run(self) -> RunSummary:
        summary = RunSummary()
        run_id = self.state.start_run()
        processed = 0
        for nb_file in self.source.list_notebooks():
            try:
                parsed = parse_notebook(self.source.read_bytes(nb_file), nb_file.rel_path)
            except Exception as exc:  # one bad file must not stop the run
                summary.errors += 1
                self.state.log(run_id, nb_file.rel_path, "error", f"parse: {exc}")
                log.exception("failed to parse %s", nb_file.rel_path)
                continue

            for page in parsed.pages:
                if self.page_limit and processed >= self.page_limit:
                    break
                processed += 1
                key = page.sync_key
                prev = self.state.get(key)

                if prev and prev.content_hash == page.content_hash:
                    summary.skipped += 1
                    continue

                try:
                    notion_id = prev.notion_page_id if prev else self.publisher.find(key)
                    if prev and notion_id:
                        # Someone edited the Notion page since our last write: don't overwrite.
                        current = self.publisher.last_edited(notion_id)
                        if prev.notion_last_edited and current != prev.notion_last_edited:
                            summary.conflicts += 1
                            self.state.log(run_id, key, "conflict", f"notion edited at {current}")
                            continue

                    png = render_page_png(parsed.notebook, page.page_index)
                    transcript = self.transcriber.transcribe(page, png)

                    if notion_id:
                        edited = self.publisher.update(notion_id, page, transcript, png)
                        summary.updated += 1
                        action = "updated"
                    else:
                        notion_id, edited = self.publisher.create(page, transcript, png)
                        summary.created += 1
                        action = "created"
                    self.state.upsert(page, notion_id, edited, transcript.source)
                    self.state.log(run_id, key, action, notion_id)
                    summary.details.append(f"{action} {page.notebook_name} p{page.page_index + 1}")
                except Exception as exc:
                    summary.errors += 1
                    self.state.log(run_id, key, "error", str(exc))
                    log.exception("failed to sync %s", key)

        self.state.finish_run(run_id, summary)
        return summary
