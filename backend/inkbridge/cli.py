"""Command line entry point: `inkbridge inspect|render|sample|notion-setup|sync|list|watch`."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import asdict
from pathlib import Path

from inkbridge.config import Settings


def _inspect(args) -> int:
    from inkbridge.adapters.supernote.parser import parse_notebook

    path = Path(args.path)
    parsed = parse_notebook(path.read_bytes(), path.name)
    nb = parsed.notebook
    out = {
        "file_id": parsed.file_id,
        "pages": nb.total_pages,
        "size": [nb.width, nb.height],
        "page_records": [
            {**asdict(p), "sync_key": p.sync_key, "content_hash": p.content_hash[:12]}
            for p in parsed.pages
        ],
    }
    print(json.dumps(out, indent=2, default=str))
    return 0


def _render(args) -> int:
    from inkbridge.adapters.supernote.parser import parse_notebook
    from inkbridge.rendering.png import render_page_png

    path = Path(args.path)
    parsed = parse_notebook(path.read_bytes(), path.name)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for p in parsed.pages:
        dest = out / f"{parsed.name}-p{p.page_index + 1:03d}.png"
        dest.write_bytes(render_page_png(parsed.notebook, p.page_index))
        print(dest)
    return 0


def _sample(args) -> int:
    """Write a synthetic notebook (needs the dev extra) so the pipeline can run without a device."""
    from supernote.testing.notebook_fixtures import build_synthetic_notebook

    sn = build_synthetic_notebook(
        [
            "# Weekly sync\n\nShip the Supernote parser by Friday.\n\n- [ ] Email Dana the plan\n- [ ] Book the room\n\n#inkbridge",
            "# Ideas\n\nWatch the Google Drive folder for new notebooks.\n\n#ideas",
        ]
    )
    dest = sn.write_to(args.out)
    print(dest)
    return 0


def _notion_setup(args) -> int:
    from inkbridge.adapters.notion.publisher import NotionPublisher

    s = Settings.from_env()
    if not (s.notion_token and s.notion_data_source_id):
        print("Set NOTION_TOKEN and NOTION_DATA_SOURCE_ID first.", file=sys.stderr)
        return 2
    added = NotionPublisher.from_token(s.notion_token, s.notion_data_source_id).ensure_schema()
    print("added columns:", ", ".join(added) or "none")
    return 0


def _sync(args) -> int:
    from inkbridge.runtime import build_engine

    s = Settings.from_env()
    if problems := s.problems():
        print("\n".join(problems), file=sys.stderr)
        return 2
    summary = build_engine(s, source_dir=args.source, page_limit=args.limit).run()
    print(json.dumps(asdict(summary), indent=2))
    return 1 if summary.errors else 0


def _list(args) -> int:
    """Show which notebooks the source has and which the include/exclude rules select.

    Needs only the source settings (no Notion or Anthropic key), so it is the first check
    after setting up Drive access.
    """
    from datetime import UTC, datetime

    from inkbridge.runtime import build_selection, build_source

    s = Settings.from_env()
    problems = [p for p in s.problems() if not p.startswith("NOTION")]
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 2
    sel = build_selection(s)
    source = build_source(s, args.source)
    files = list(source.list_notebooks())
    state = None
    if args.pages:
        from inkbridge.adapters.supernote.parser import parse_notebook
        from inkbridge.storage.state import StateStore

        state = StateStore(s.db_path)
    chosen = total_pages = todo_pages = 0
    for nb in files:
        ok = sel.wants(nb.rel_path)
        chosen += ok
        when = datetime.fromtimestamp(nb.mtime, UTC).strftime("%Y-%m-%d")
        extra = ""
        if ok and state is not None:
            try:
                pages = parse_notebook(source.read_bytes(nb), nb.rel_path).pages
            except Exception as exc:  # noqa: BLE001 - report and keep listing
                extra = f"  (unreadable: {exc})"
            else:
                wanted = [p for p in pages if sel.wants_page(p.keywords)]
                todo = [
                    p for p in wanted
                    if (prev := state.get(p.sync_key)) is None
                    or prev.content_hash != p.content_hash
                ]
                total_pages += len(wanted)
                todo_pages += len(todo)
                extra = f"  {len(todo)}/{len(wanted)} pages to transcribe"
        print(f"{'sync' if ok else 'skip'}  {when}  {nb.size / 1e6:6.1f} MB  {nb.rel_path}{extra}")
    print(f"\n{chosen} of {len(files)} notebooks selected ({sel.describe()})")
    if state is not None:
        print(f"{todo_pages} of {total_pages} selected pages are new or changed and would be "
              "transcribed (one Claude call each)")
    return 0


def _watch(args) -> int:
    """Run forever: poll, sync changes, serve /health and /status."""
    from inkbridge.runtime import build_engine
    from inkbridge.storage.state import StateStore
    from inkbridge.sync.watcher import Notifier, Watcher

    s = Settings.from_env()
    if problems := s.problems():
        # Exit so the container restarts and the log says exactly what to fix.
        print("InkBridge can't start:\n- " + "\n- ".join(problems), file=sys.stderr)
        return 2
    port = args.port if args.port is not None else s.http_port
    if port:
        import threading

        import uvicorn

        from inkbridge.api.app import app

        server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port, log_level="warning"))
        threading.Thread(target=server.run, daemon=True).start()
        logging.getLogger(__name__).info("status on http://0.0.0.0:%d/status", port)

    state = StateStore(s.db_path)
    # Watch mode default: no per-run cap, unless INKBRIDGE_PAGE_LIMIT is set explicitly.
    limit = s.page_limit if os.getenv("INKBRIDGE_PAGE_LIMIT") else 0
    engine = build_engine(s, page_limit=limit, state=state)
    Watcher(engine, state, s.poll_seconds, Notifier(s.notify_url)).run_forever()
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="inkbridge")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("inspect", help="print page IDs, headings, keywords of a .note file")
    p.add_argument("path")
    p.set_defaults(fn=_inspect)

    p = sub.add_parser("render", help="render every page of a .note file to PNG")
    p.add_argument("path")
    p.add_argument("--out", default="./out")
    p.set_defaults(fn=_render)

    p = sub.add_parser("sample", help="write a synthetic .note file for testing")
    p.add_argument("--out", default="./samples/sample.note")
    p.set_defaults(fn=_sample)

    p = sub.add_parser("notion-setup", help="add InkBridge columns to the Notion database")
    p.set_defaults(fn=_notion_setup)

    p = sub.add_parser("sync", help="sync notebooks in the source folder to Notion")
    p.add_argument("--source", help="override INKBRIDGE_SOURCE_DIR")
    p.add_argument("--limit", type=int, help="max pages this run (0 = all)")
    p.set_defaults(fn=_sync)

    p = sub.add_parser("list", help="list notebooks in the source and which ones would sync")
    p.add_argument("--source", help="override INKBRIDGE_SOURCE_DIR (local source)")
    p.add_argument(
        "--pages", action="store_true",
        help="download selected notebooks and count pages the next sync would transcribe",
    )
    p.set_defaults(fn=_list)

    p = sub.add_parser("watch", help="run forever: poll the source and sync changes")
    p.add_argument("--port", type=int, help="serve /health and /status (0 = off)")
    p.set_defaults(fn=_watch)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
