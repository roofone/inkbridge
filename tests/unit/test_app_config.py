"""The Home Assistant app's Configuration tab: manifest, labels and defaults agree."""

import json
from pathlib import Path

import pytest
import yaml

from inkbridge.config import ADVANCED_DEFAULTS, Settings, advanced_options

APP = Path(__file__).parents[2] / "inkbridge"
CONFIG = yaml.safe_load((APP / "config.yaml").read_text())
LABELS = yaml.safe_load((APP / "translations" / "en.yaml").read_text())

# Keys people have saved values under. HA drops a saved value whose key leaves the schema.
RELEASED = {
    "notion_token", "notion_data_source_id", "anthropic_api_key", "drive_folder_id",
    "modified_after", "keyword", "include", "exclude", "split", "notify_url", "poll_seconds",
    "page_limit", "transcriber", "send_databases", "send_inbox_page", "send_notes_page",
    "send_to_notebooks", "send_clear_inbox", "handwriting", "handwriting_font", "clean_up",
    "clean_quiet_minutes", "clean_layout", "clean_notebooks", "clean_keep_original",
    "dev_replay", "clean_line_rules", "annotations", "auto_apply", "preferences",
    "todoist_token", "todoist_project", "todoist_sections", "calendar_id",
    "calendar_appointments", "weekly_day", "weekly_hour", "lan_access", "allowed_hosts",
}


def test_released_options_keep_their_keys():
    assert set(CONFIG["schema"]) >= RELEASED


def test_every_option_has_a_label_and_description():
    labels = LABELS["configuration"]
    assert set(labels) == set(CONFIG["schema"])
    assert all(entry["name"] and entry["description"] for entry in labels.values())
    assert set(LABELS["network"]) == set(CONFIG["ports"])


def test_advanced_options_are_optional_last_and_without_a_default():
    schema = CONFIG["schema"]
    hidden = [k for k in schema if k not in CONFIG["options"]]
    assert hidden == list(schema)[-len(hidden):]
    assert set(hidden) == set(ADVANCED_DEFAULTS)
    for key in hidden:  # without "?", HA refuses to start the app when the option is unset
        kind = schema[key][0] if isinstance(schema[key], list) else schema[key]
        assert kind.endswith("?"), key


@pytest.fixture
def options(tmp_path, monkeypatch):
    path = tmp_path / "options.json"
    monkeypatch.setenv("INKBRIDGE_OPTIONS_FILE", str(path))
    monkeypatch.setattr("inkbridge.config.load_dotenv", lambda: None)
    for key in RELEASED:
        name = key.upper() if key.startswith("notion_") else f"INKBRIDGE_{key.upper()}"
        # Set first, so monkeypatch restores what load_options_file writes.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    for line in (APP.parent / "Dockerfile").read_text().splitlines():
        if line.strip().startswith("INKBRIDGE_"):
            name, value = line.strip(" \\").split("=", 1)
            monkeypatch.setenv(name, value)
    return path


def test_leaving_an_advanced_option_unset_means_its_default(options):
    options.write_text(json.dumps(CONFIG["options"]))
    unset = Settings.from_env()
    options.write_text(json.dumps(CONFIG["options"] | ADVANCED_DEFAULTS))
    assert Settings.from_env() == unset
    assert unset.page_limit == 25


def test_advanced_options_lists_names_not_values(options):
    options.write_text(json.dumps({
        "notion_token": "secret", "notify_url": "http://hook/secret", "page_limit": 25,
        "split": [], "keyword": None, "dev_replay": True,
    }))
    out = advanced_options()
    assert out == {"changed": ["notify_url", "dev_replay"],
                   "at_default": ["keyword", "split", "page_limit"]}
