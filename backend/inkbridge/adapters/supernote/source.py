"""Source adapters: where .note files come from.

LocalFolderSource reads a folder on disk (a desktop-sync folder, a USB export).
DriveSource (adapters/gdrive) reads the Supernote folder in Google Drive over the API.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

from inkbridge.models import NotebookFile


class LocalFolderSource:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def list_notebooks(self) -> Iterator[NotebookFile]:
        if not self.root.is_dir():
            raise FileNotFoundError(f"source folder not found: {self.root}")
        for path in sorted(self.root.rglob("*.note")):
            st = path.stat()
            yield NotebookFile(
                path=path,
                rel_path=path.relative_to(self.root).as_posix(),
                size=st.st_size,
                mtime=st.st_mtime,
                source_id=path.relative_to(self.root).as_posix(),
                fingerprint=f"{st.st_size}:{st.st_mtime_ns}",
            )

    def read_bytes(self, nb: NotebookFile) -> bytes:
        """Read-only access. InkBridge never opens a notebook for writing."""
        with open(nb.path, "rb") as f:
            return f.read()
