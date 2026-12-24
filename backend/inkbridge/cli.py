"""Command line entry point: `inkbridge inspect|render|sample|notion-setup|sync|list|watch|
pdf|send|annotations|todoist|drive-connect|font-sheet|font-build`."""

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


def _font_sheet(args) -> int:
    from inkbridge.fonts.handwriting import sheet_pngs

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for i, png in enumerate(sheet_pngs(), start=1):
        dest = out / f"handwriting-sheet-{i}.png"
        dest.write_bytes(png)
        print(dest)
    return 0


def _font_build(args) -> int:
    from inkbridge.fonts.handwriting import (
        build_font,
        ink_pages_from_images,
        ink_pages_from_note,
        preview_png,
    )

    paths = [Path(p) for p in args.paths]
    if len(paths) == 1 and paths[0].suffix.lower() == ".note":
        pages = ink_pages_from_note(paths[0].read_bytes())
        pages = pages[args.first_page - 1 :]
    else:
        pages = ink_pages_from_images(paths)
    font, missing = build_font(
        pages, family=args.name, neat=args.neat, make_variants=args.make_variants
    )
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(font)
    print(out)
    sample = "The quick brown fox jumps over the lazy dog.\nPack my box with 5 dozen jugs! (1,234.56)"
    preview = out.with_suffix(".png")
    preview.write_bytes(preview_png(font, sample))
    print(preview)
    if missing:
        print("empty boxes (left out):", " ".join(missing))
    return 0


def _notion_setup(args) -> int:
    from inkbridge.adapters.notion.publisher import NotionPublisher

    s = Settings.from_env()
    if not (s.notion_token and s.notion_data_source_id):
        print("Set NOTION_TOKEN and NOTION_DATA_SOURCE_ID first.", file=sys.stderr)
        return 2
    pub = NotionPublisher.from_token(s.notion_token, s.notion_data_source_id)
    added = pub.ensure_schema()
    print("added columns:", ", ".join(added) or "none")
    print("notebooks given a page list:", pub.add_all_page_views())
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

    from inkbridge.storage.migrate import import_state

    if src := os.getenv("INKBRIDGE_IMPORT_DIR"):
        import_state(s.db_path, s.oauth_token_path, Path(src))
    state = StateStore(s.db_path)
    # Watch mode default: no per-run cap, unless INKBRIDGE_PAGE_LIMIT is set explicitly.
    limit = s.page_limit if os.getenv("INKBRIDGE_PAGE_LIMIT") else 0
    engine = build_engine(s, page_limit=limit, state=state)
    factory = None
    if s.send_enabled:
        from inkbridge.runtime import build_outbox

        def factory():
            return build_outbox(s, state)

    marks = None
    if s.annotations_enabled:
        from inkbridge.runtime import build_annotations

        def marks():
            return build_annotations(s, state)

    todo = None
    if s.todoist_enabled:
        from inkbridge.runtime import build_todoist

        def todo():
            return build_todoist(s, state)

    dates = None
    if s.appointments_enabled:
        from inkbridge.runtime import build_appointments

        def dates():
            return build_appointments(s, state)

    clean = None
    if s.clean_up:
        from inkbridge.runtime import build_cleanup

        def clean():
            return build_cleanup(s, state)

    notes = None
    if s.notes_enabled:
        from inkbridge.runtime import build_notes

        def notes():
            return build_notes(s, state)

    weekly = None
    if s.weekly_enabled:
        from inkbridge.runtime import build_weekly

        def weekly():
            return build_weekly(s, state)

    Watcher(
        engine, state, s.poll_seconds, Notifier(s.notify_url), factory,
        annotations_factory=marks, todoist_factory=todo, cleanup_factory=clean,
        appointments_factory=dates,
        weekly_factory=weekly, notes_factory=notes,
    ).run_forever()
    return 0


def _pdf(args) -> int:
    """Render one Notion page to a local PDF, to check the layout. Needs only NOTION_TOKEN."""
    from inkbridge.adapters.notion.reader import NotionReader, notion_id
    from inkbridge.rendering.pdf import render
    from inkbridge.sync.outbox import file_stem

    s = Settings.from_env()
    if not s.notion_token:
        print("NOTION_TOKEN is not set", file=sys.stderr)
        return 2
    doc = NotionReader.from_token(s.notion_token).fetch(notion_id(args.page))
    out = render(doc, s.send_notes_page)
    dest = Path(args.out or f"{file_stem(doc.title)[:60] or 'page'}.pdf")
    dest.write_bytes(out.pdf)
    print(f"{dest}  ({out.pages} pages, {len(out.snapshot)} blocks)")
    return 0


def _send(args) -> int:
    """One Notion → Supernote pass: render chosen pages and upload them to Drive."""
    from inkbridge.runtime import build_outbox
    from inkbridge.storage.state import StateStore

    s = Settings.from_env()
    if not s.notion_token:
        print("NOTION_TOKEN is not set", file=sys.stderr)
        return 2
    if not s.send_enabled:
        print("Nothing to send from: set INKBRIDGE_SEND_DATABASES or INKBRIDGE_SEND_INBOX_PAGE",
              file=sys.stderr)
        return 2
    state = StateStore(s.db_path)
    summary = build_outbox(s, state).run()
    print(json.dumps(asdict(summary), indent=2))
    meta = state.get_meta()
    if url := meta.get("send_folder_url"):
        print(f"Drive folder: {url}  (it must sit inside Supernote/Document)")
    return 1 if summary.errors else 0


def _annotations(args) -> int:
    """One Supernote → Notion pass: read pen marks on sent PDFs, propose edits, apply approved."""
    from inkbridge.runtime import build_annotations
    from inkbridge.storage.state import StateStore

    s = Settings.from_env()
    if not s.annotations_enabled:
        print("Needs send_databases or send_inbox_page, the service account key, and "
              "annotations on.", file=sys.stderr)
        return 2
    state = StateStore(s.db_path)
    summary = build_annotations(s, state).run(dry_run=args.dry_run)
    print(json.dumps(asdict(summary), indent=2, ensure_ascii=False))
    return 1 if summary.errors else 0


def _todoist(args) -> int:
    """One Todoist pass: add new checkbox tasks, sync completion both ways."""
    from inkbridge.runtime import build_todoist
    from inkbridge.storage.state import StateStore

    s = Settings.from_env()
    if not s.todoist_enabled:
        print("Set todoist_token (INKBRIDGE_TODOIST_TOKEN) first.", file=sys.stderr)
        return 2
    state = StateStore(s.db_path)
    summary = build_todoist(s, state).run(backlog=args.backlog, dry_run=args.dry_run)
    print(json.dumps(asdict(summary), indent=2, ensure_ascii=False))
    return 1 if summary.errors else 0


def _drive_connect(args) -> int:
    """Let InkBridge write to Google Drive (OAuth: drive.file, or the whole Drive when the
    clean_up option is on)."""
    from inkbridge.adapters.gdrive.writer import (
        TokenStore,
        finish_auth,
        load_client,
        parse_pasted,
        start_auth,
    )

    s = Settings.from_env()
    client = load_client(s.google_oauth_client, s.google_oauth_client_json)
    if not client:
        print("Set INKBRIDGE_GOOGLE_OAUTH_CLIENT to the OAuth client JSON file first.",
              file=sys.stderr)
        return 2
    url, pending = start_auth(client, full=s.clean_up)
    print("1. Open this link, pick your Google account, and allow access:\n")
    print(url)
    print("\n2. The browser then fails to load a 127.0.0.1 page. That's expected.")
    pasted = input("3. Copy that page's full address from the address bar and paste it here: ")
    code = parse_pasted(pasted, pending["state"])
    TokenStore(s.oauth_token_path).save(finish_auth(client, code, pending["verifier"]))
    print(f"Connected. Token saved to {s.oauth_token_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # One line per request would bury the rest, and some addresses hold signed file links.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("fontTools").setLevel(logging.WARNING)  # chatty during PDF rendering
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

    p = sub.add_parser("font-sheet", help="write the handwriting sheet templates (PNG)")
    p.add_argument("--out", default="./out")
    p.set_defaults(fn=_font_sheet)

    p = sub.add_parser("font-build", help="make a font from handwriting written on the sheets")
    p.add_argument("paths", nargs="+", help="a .note file, or page images in sheet order")
    p.add_argument("--out", default="./out/handwriting.otf")
    p.add_argument("--name", default="My Handwriting", help="font family name")
    p.add_argument("--first-page", type=int, default=1, help="page of the .note with sheet 1")
    p.add_argument(
        "--neat",
        type=float,
        default=0.85,
        help="0-1: even out letter sizes and baselines, drop stray marks (0 = as written)",
    )
    p.add_argument(
        "--make-variants",
        action="store_true",
        help="fill empty #2/#3 boxes with slightly varied copies of the main letter",
    )
    p.set_defaults(fn=_font_build)

    p = sub.add_parser("notion-setup", help="add InkBridge columns, and a page list to each notebook, in Notion")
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

    p = sub.add_parser("pdf", help="render a Notion page to a local e-ink PDF")
    p.add_argument("page", help="Notion page URL or ID")
    p.add_argument("--out", help="output file (default: the page title)")
    p.set_defaults(fn=_pdf)

    p = sub.add_parser("send", help="send chosen Notion pages to the Supernote once")
    p.set_defaults(fn=_send)

    p = sub.add_parser("annotations", help="turn pen marks on sent PDFs into proposed edits once")
    p.add_argument("--dry-run", action="store_true",
                   help="print what would be proposed; write nothing to Notion or state")
    p.set_defaults(fn=_annotations)

    p = sub.add_parser("todoist", help="send checkbox tasks to Todoist and sync completion once")
    p.add_argument("--backlog", action="store_true",
                   help="also add open tasks from before Todoist was turned on")
    p.add_argument("--dry-run", action="store_true",
                   help="print what would change; write nothing")
    p.set_defaults(fn=_todoist)

    p = sub.add_parser("drive-connect", help="allow InkBridge to write its PDFs to Google Drive")
    p.set_defaults(fn=_drive_connect)

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
