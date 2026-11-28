"""Choose which notebooks sync, by path relative to the watched folder.

Patterns are case-insensitive and separated by commas or new lines:

- `Work` or `Work/` matches every notebook in the Work folder and its subfolders.
- `Journal` or `Journal.note` matches that notebook (at any depth if no folder is given).
- Globs work too: `Projects/*/Plan*`, `*.note`.

No include patterns means everything is included. Exclude wins over include.

`keyword` narrows further to pages: when set, only pages tagged on the tablet with that
Supernote keyword sync (case-insensitive, a leading # is ignored).
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase


def parse_patterns(value: str | list | None) -> tuple[str, ...]:
    if not value:
        return ()
    items = value if isinstance(value, list) else value.replace("\n", ",").split(",")
    return tuple(p.strip().strip("/").lower() for p in items if p and p.strip().strip("/"))


def _matches(path: str, pattern: str) -> bool:
    stem = path.removesuffix(".note")
    if fnmatchcase(path, pattern) or fnmatchcase(stem, pattern):
        return True
    if path.startswith(pattern + "/"):  # folder prefix
        return True
    if "/" not in pattern:  # bare notebook or folder name at any depth
        parts = stem.split("/")
        return pattern in parts or any(fnmatchcase(p, pattern) for p in parts)
    return False


@dataclass(frozen=True)
class Selection:
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    keyword: str | None = None

    @classmethod
    def from_strings(cls, include=None, exclude=None, keyword=None) -> Selection:
        kw = (keyword or "").strip().lstrip("#").strip().lower() or None
        return cls(parse_patterns(include), parse_patterns(exclude), kw)

    def wants_page(self, keywords) -> bool:
        if not self.keyword:
            return True
        return any(k.strip().lstrip("#").strip().lower() == self.keyword for k in keywords)

    def wants(self, rel_path: str) -> bool:
        path = rel_path.lower().strip("/")
        if any(_matches(path, p) for p in self.exclude):
            return False
        return not self.include or any(_matches(path, p) for p in self.include)

    def describe(self) -> str:
        inc = ", ".join(self.include) or "everything"
        out = f"include: {inc}"
        if self.exclude:
            out += f"; exclude: {', '.join(self.exclude)}"
        if self.keyword:
            out += f"; only pages with keyword '{self.keyword}'"
        return out
