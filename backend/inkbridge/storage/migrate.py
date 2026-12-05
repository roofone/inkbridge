"""One-time import of sync state from another install (e.g. moving the HA app to a new slug)."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

log = logging.getLogger(__name__)

STATE_SUFFIXES = ("", "-wal", "-shm")
TOKEN_NAME = "google-oauth-token.json"


def import_state(db_path: Path, token_path: Path, src: Path | None) -> list[str]:
    """Copy inkbridge.db (and the Drive sign-in token) from `src` if this install has no state.

    Never overwrites: once db_path exists the import folder is ignored, so leaving it in place
    is harmless. Returns the names copied.
    """
    if src is None or not src.is_dir() or db_path.exists():
        return []
    db = src / "inkbridge.db"
    if not db.is_file():
        return []
    db_path.parent.mkdir(parents=True, exist_ok=True)
    copied = []
    for suffix in STATE_SUFFIXES:
        f = src / f"inkbridge.db{suffix}"
        if f.is_file():
            shutil.copy2(f, db_path.with_name(db_path.name + suffix))
            copied.append(f.name)
    token = src / TOKEN_NAME
    if token.is_file() and not token_path.exists():
        shutil.copy2(token, token_path)
        token_path.chmod(0o600)
        copied.append(TOKEN_NAME)
    log.info("imported state from %s: %s", src, ", ".join(copied))
    return copied
