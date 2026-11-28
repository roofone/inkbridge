"""Command line entry point: `inkbridge inspect|render|sample|notion-setup|sync`."""

from __future__ import annotations

import argparse
import json
import logging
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
    from inkbridge.adapters.notion.publisher import NotionPublisher
    from inkbridge.adapters.supernote.source import LocalFolderSource
    from inkbridge.ai.transcriber import build_transcriber
    from inkbridge.storage.state import StateStore
    from inkbridge.sync.engine import SyncEngine

    s = Settings.from_env()
    if not (s.notion_token and s.notion_data_source_id):
        print("Set NOTION_TOKEN and NOTION_DATA_SOURCE_ID first.", file=sys.stderr)
        return 2
    publisher = NotionPublisher.from_token(s.notion_token, s.notion_data_source_id)
    publisher.ensure_schema()
    engine = SyncEngine(
        source=LocalFolderSource(Path(args.source or s.source_dir)),
        publisher=publisher,
        transcriber=build_transcriber(s.transcriber, s.anthropic_api_key, s.claude_model),
        state=StateStore(s.db_path),
        page_limit=s.page_limit if args.limit is None else args.limit,
    )
    summary = engine.run()
    print(json.dumps(asdict(summary), indent=2))
    return 1 if summary.errors else 0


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

    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
