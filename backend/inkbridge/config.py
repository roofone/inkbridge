"""Settings from environment (and .env). Secrets are read here and nowhere else."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv

# When a network proxy adds the real Authorization header (e.g. Claude cloud environments'
# network secrets), the token never reaches this process. The client still needs a value.
PROXY_PLACEHOLDER = "injected-by-proxy"

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

# Home Assistant apps (add-ons) receive their settings as JSON here.
HA_OPTIONS_FILE = "/data/options.json"


# Options the HA app hides until they are set, and what each does when unset. They have no default
# in inkbridge/config.yaml, so a saved value equal to one of these can be cleared to hide it.
ADVANCED_DEFAULTS = {
    "exclude": [],
    "keyword": "",
    "modified_after": "",
    "split": [],
    "page_limit": 25,  # set in the Dockerfile
    "transcriber": "auto",
    "preferences": True,
    "clean_quiet_minutes": 10,
    "clean_line_rules": 1,
    "clean_keep_original": False,
    "notify_url": "",
    "lan_access": False,
    "allowed_hosts": [],
    "dev_replay": False,
}


def advanced_options() -> dict[str, list[str]]:
    """Names (never values) of the advanced HA options that are saved: changed, or at default."""
    p = Path(os.getenv("INKBRIDGE_OPTIONS_FILE", HA_OPTIONS_FILE))
    saved = json.loads(p.read_text()) if p.is_file() else {}
    out: dict[str, list[str]] = {"changed": [], "at_default": []}
    for name, default in ADVANCED_DEFAULTS.items():
        if name in saved:
            same = saved[name] == default or (saved[name] is None and not default)
            out["at_default" if same else "changed"].append(name)
    return out


def _injected_placeholder() -> str | None:
    return PROXY_PLACEHOLDER if os.getenv("INKBRIDGE_NOTION_AUTH_INJECTED") == "1" else None


def load_options_file(path: str | None = None) -> None:
    """Copy Home Assistant app options into env vars.

    `notion_token` -> NOTION_TOKEN, `notion_data_source_id` -> NOTION_DATA_SOURCE_ID,
    anything else `x` -> INKBRIDGE_X. Options win over the image's ENV defaults, and an
    empty option clears the default (so `include: []` means "every notebook").
    """
    p = Path(path or os.getenv("INKBRIDGE_OPTIONS_FILE", HA_OPTIONS_FILE))
    if not p.is_file():
        return
    for key, value in json.loads(p.read_text()).items():
        name = key.upper()
        if not name.startswith("NOTION_"):
            name = f"INKBRIDGE_{name}"
        if isinstance(value, list):  # HA list options, e.g. include: [Work, Journal]
            value = "\n".join(str(v) for v in value)
        os.environ[name] = "" if value is None else str(value)


def _date(value: str | None) -> float | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.timestamp()


def _list(value: str | None) -> tuple[str, ...]:
    """Newline- or comma-separated values (HA list options arrive newline-joined)."""
    if not value:
        return ()
    return tuple(v.strip() for v in value.replace(",", "\n").splitlines() if v.strip())


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    source_dir: Path
    db_path: Path
    page_limit: int
    notion_token: str | None
    notion_data_source_id: str | None
    transcriber: str
    anthropic_api_key: str | None
    claude_model: str
    # Phase 1: Google Drive source and the long-running watcher.
    source: str = "local"
    drive_folder_id: str | None = None
    google_credentials: str | None = None
    # The key file's contents (raw JSON or base64), for hosts that only offer env vars.
    google_credentials_json: str | None = None
    include: str | None = None
    exclude: str | None = None
    keyword: str | None = None
    # Notebooks published as one record per marked heading (same patterns as include).
    split: str | None = None
    modified_after: float | None = None
    poll_seconds: int = 1800
    notify_url: str | None = None
    http_port: int = 0
    # Phase 3: Notion -> Supernote PDFs.
    send_databases: tuple[str, ...] = ()
    send_inbox_page: str | None = None
    send_folder_name: str = "InkBridge"
    send_limit: int = 20
    send_notes_page: bool = True
    # File each sent page into a matching notebook (new pages at its end) instead of a PDF
    # (ADR 0014). Needs full Drive access; waits for clean_quiet_minutes of quiet.
    send_to_notebooks: bool = False
    # Delete a page's link line from the send inbox once it is on the tablet; later edits
    # then stay in Notion until the page is linked again.
    send_clear_inbox: bool = True
    # Set sent PDFs' text in the owner's handwriting font (from `inkbridge font-build`).
    handwriting: bool = False
    # Where that font is: a Drive link or file ID the service account can read, or a path.
    handwriting_font: str | None = None
    # Rewrite pages marked with a circled c (or ticked "Clean up" in Notion) in the handwriting
    # font, in place in the notebook (ADR 0013). Needs handwriting_font and full Drive access.
    clean_up: bool = False
    # Only rewrite a notebook nobody has changed for this long (the tablet may be syncing).
    clean_quiet_minutes: int = 10
    # "tidy": redraw each line where it was written, keep drawings, then close big gaps, line up
    # left edges and gather checkbox lines under "Actions" (needs anthropic_api_key);
    # "keep": the same without tidying; "reflow": write the transcript top to bottom.
    clean_layout: str = "tidy"
    # Only clean these notebooks (names, case ignored); empty = every notebook.
    clean_notebooks: tuple[str, ...] = ()
    # Add the clean page right after the original instead of replacing it.
    clean_keep_original: bool = False
    dev_replay: bool = False  # development: POST /replay re-runs a clean-up in memory
    clean_line_rules: int = 1  # tidy/restructure: ruled lines each written line takes (1 or 2)
    google_oauth_client: str | None = None
    google_oauth_client_json: str | None = None
    google_oauth_token: Path | None = None
    # Phase 4: pen marks on sent PDFs -> rows in a "Proposed edits" database.
    annotations: bool = True
    # all: every pen edit goes on the page, unsure ones marked " [?]" (ADR 0015).
    # high | medium: only edits at that confidence or above. off: every edit waits for Apply.
    auto_apply: str = "all"
    # Add the owner's "Writing preferences" Notion page to Claude's prompts.
    preferences: bool = True
    # Checkbox tasks -> Todoist, completion both ways. Off until a token is set.
    todoist_token: str | None = None
    # Project for new tasks (created if missing); empty = "InkBridge". "Inbox" = the Inbox.
    todoist_project: str | None = None
    # One section per notebook inside that project.
    todoist_sections: bool = True
    # Google calendar shared with the service account (its ID; for a main calendar, the owner's
    # address). Empty = no calendar.
    calendar_id: str | None = None
    # Put appointments written in the notebooks on that calendar (ADR 0016).
    calendar_appointments: bool = True
    # Weekly review page (ADR 0017): the day it is made and sent, or "off".
    weekly_day: str = "off"
    weekly_hour: int = 5  # local time, 0-23
    # Web UI: answer requests that don't come through Home Assistant ingress (direct port).
    # On by default for docker-compose; the HA app defaults it to off.
    lan_access: bool = True
    # Extra host names (beyond IPs, single-label names and *.local) the web UI answers to.
    allowed_hosts: tuple[str, ...] = ()

    @property
    def annotations_enabled(self) -> bool:
        has_sa = bool(self.google_credentials_json) or bool(
            self.google_credentials and Path(self.google_credentials).is_file()
        )
        return self.annotations and self.send_enabled and has_sa

    @property
    def todoist_enabled(self) -> bool:
        return bool(self.todoist_token)

    @property
    def appointments_enabled(self) -> bool:
        return bool(self.calendar_id and self.calendar_appointments and self.anthropic_api_key)

    @property
    def notes_enabled(self) -> bool:
        """Claude's notes can run; the "Claude's notes" boxes in Notion choose the notebooks."""
        return bool(self.anthropic_api_key)

    @property
    def send_enabled(self) -> bool:
        return bool(self.send_databases or self.send_inbox_page or self.weekly_enabled)

    @property
    def weekly_enabled(self) -> bool:
        return self.weekly_day in DAYS

    @property
    def oauth_token_path(self) -> Path:
        return self.google_oauth_token or self.db_path.parent / "google-oauth-token.json"

    @classmethod
    def from_env(cls) -> Settings:
        load_options_file()
        load_dotenv()
        return cls(
            source_dir=Path(os.getenv("INKBRIDGE_SOURCE_DIR", "./samples")),
            db_path=Path(os.getenv("INKBRIDGE_DB_PATH", "./data/inkbridge.db")),
            page_limit=int(os.getenv("INKBRIDGE_PAGE_LIMIT", "1")),
            notion_token=os.getenv("NOTION_TOKEN") or _injected_placeholder(),
            notion_data_source_id=os.getenv("NOTION_DATA_SOURCE_ID") or None,
            transcriber=os.getenv("INKBRIDGE_TRANSCRIBER", "auto"),
            anthropic_api_key=(
                os.getenv("INKBRIDGE_ANTHROPIC_API_KEY")
                or os.getenv("ANTHROPIC_API_KEY")
                or None
            ),
            claude_model=os.getenv("INKBRIDGE_CLAUDE_MODEL", "claude-opus-5-5"),
            source=os.getenv("INKBRIDGE_SOURCE", "local"),
            drive_folder_id=os.getenv("INKBRIDGE_DRIVE_FOLDER_ID") or None,
            google_credentials=(
                os.getenv("INKBRIDGE_GOOGLE_CREDENTIALS")
                or os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
                or None
            ),
            google_credentials_json=os.getenv("INKBRIDGE_GOOGLE_CREDENTIALS_JSON") or None,
            include=os.getenv("INKBRIDGE_INCLUDE") or None,
            exclude=os.getenv("INKBRIDGE_EXCLUDE") or None,
            keyword=os.getenv("INKBRIDGE_KEYWORD") or None,
            split=os.getenv("INKBRIDGE_SPLIT") or None,
            modified_after=_date(os.getenv("INKBRIDGE_MODIFIED_AFTER")),
            poll_seconds=int(os.getenv("INKBRIDGE_POLL_SECONDS", "1800")),
            notify_url=os.getenv("INKBRIDGE_NOTIFY_URL") or None,
            http_port=int(os.getenv("INKBRIDGE_HTTP_PORT", "0")),
            send_databases=_list(os.getenv("INKBRIDGE_SEND_DATABASES")),
            send_inbox_page=os.getenv("INKBRIDGE_SEND_INBOX_PAGE") or None,
            send_folder_name=os.getenv("INKBRIDGE_SEND_FOLDER_NAME") or "InkBridge",
            send_limit=int(os.getenv("INKBRIDGE_SEND_LIMIT") or "20"),
            send_notes_page=_bool(os.getenv("INKBRIDGE_SEND_NOTES_PAGE"), True),
            send_to_notebooks=_bool(os.getenv("INKBRIDGE_SEND_TO_NOTEBOOKS"), False),
            send_clear_inbox=_bool(os.getenv("INKBRIDGE_SEND_CLEAR_INBOX"), True),
            handwriting=_bool(os.getenv("INKBRIDGE_HANDWRITING"), False),
            handwriting_font=os.getenv("INKBRIDGE_HANDWRITING_FONT") or None,
            clean_up=_bool(os.getenv("INKBRIDGE_CLEAN_UP"), False),
            clean_quiet_minutes=int(os.getenv("INKBRIDGE_CLEAN_QUIET_MINUTES") or "10"),
            clean_layout=os.getenv("INKBRIDGE_CLEAN_LAYOUT") or "tidy",
            clean_notebooks=_list(os.getenv("INKBRIDGE_CLEAN_NOTEBOOKS")),
            clean_keep_original=_bool(os.getenv("INKBRIDGE_CLEAN_KEEP_ORIGINAL"), False),
            dev_replay=_bool(os.getenv("INKBRIDGE_DEV_REPLAY"), False),
            clean_line_rules=min(2, max(1, int(os.getenv("INKBRIDGE_CLEAN_LINE_RULES") or "1"))),
            google_oauth_client=os.getenv("INKBRIDGE_GOOGLE_OAUTH_CLIENT") or None,
            google_oauth_client_json=os.getenv("INKBRIDGE_GOOGLE_OAUTH_CLIENT_JSON") or None,
            google_oauth_token=(
                Path(v) if (v := os.getenv("INKBRIDGE_GOOGLE_OAUTH_TOKEN")) else None
            ),
            annotations=_bool(os.getenv("INKBRIDGE_ANNOTATIONS"), True),
            auto_apply=(os.getenv("INKBRIDGE_AUTO_APPLY") or "all").strip().lower(),
            preferences=_bool(os.getenv("INKBRIDGE_PREFERENCES"), True),
            todoist_token=os.getenv("INKBRIDGE_TODOIST_TOKEN") or None,
            todoist_project=os.getenv("INKBRIDGE_TODOIST_PROJECT") or None,
            todoist_sections=_bool(os.getenv("INKBRIDGE_TODOIST_SECTIONS"), True),
            calendar_id=(os.getenv("INKBRIDGE_CALENDAR_ID") or "").strip() or None,
            calendar_appointments=_bool(os.getenv("INKBRIDGE_CALENDAR_APPOINTMENTS"), True),
            weekly_day=(os.getenv("INKBRIDGE_WEEKLY_DAY") or "off").strip().lower(),
            weekly_hour=min(23, max(0, int(os.getenv("INKBRIDGE_WEEKLY_HOUR") or "5"))),
            # Off by default under Home Assistant (sidebar only), on for docker-compose.
            lan_access=_bool(
                os.getenv("INKBRIDGE_LAN_ACCESS"),
                not Path(os.getenv("INKBRIDGE_OPTIONS_FILE", HA_OPTIONS_FILE)).is_file(),
            ),
            allowed_hosts=tuple(h.lower() for h in _list(os.getenv("INKBRIDGE_ALLOWED_HOSTS"))),
        )

    def problems(self) -> list[str]:
        """Missing settings that would stop a sync, in words a person can act on."""
        out = []
        if not self.notion_token:
            out.append("NOTION_TOKEN is not set")
        if not self.notion_data_source_id:
            out.append("NOTION_DATA_SOURCE_ID is not set")
        if self.source == "gdrive":
            if not self.drive_folder_id:
                out.append("INKBRIDGE_DRIVE_FOLDER_ID is not set")
            if self.google_credentials_json:
                pass
            elif not self.google_credentials:
                out.append("INKBRIDGE_GOOGLE_CREDENTIALS (service account JSON path) is not set")
            elif not Path(self.google_credentials).is_file():
                out.append(f"Google credentials file not found: {self.google_credentials}")
        elif self.source != "local":
            out.append(f"INKBRIDGE_SOURCE must be local or gdrive, not {self.source!r}")
        return out
