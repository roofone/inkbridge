"""Web UI access gate, Drive sign-in hardening, and SSRF guards (security review 2026-12-01)."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import ClassVar

import pytest

from inkbridge.adapters.gdrive import writer as w
from inkbridge.api.app import INGRESS_PROXY, check_request
from inkbridge.config import Settings
from inkbridge.rendering import pdf


def _settings(**kw) -> Settings:
    base = Settings(
        source_dir=".", db_path=".", page_limit=0, notion_token=None, notion_data_source_id=None,
        transcriber="off", anthropic_api_key=None, claude_model="m",
    )
    return replace(base, **kw)


LAN = "192.168.1.20"


def test_ingress_is_always_let_through():
    s = _settings(lan_access=False)
    assert check_request(INGRESS_PROXY, "anything.example.com", None, "POST", s) is None


def test_direct_access_needs_lan_access():
    off, on = _settings(lan_access=False), _settings(lan_access=True)
    assert "sidebar" in check_request(LAN, "homeassistant.local:8765", None, "GET", off)
    assert check_request(LAN, "homeassistant.local:8765", None, "GET", on) is None
    # The container's own healthcheck works either way.
    assert check_request("127.0.0.1", "127.0.0.1:8080", None, "GET", off) is None


@pytest.mark.parametrize(
    "host",
    ["homeassistant.local:8765", "homeassistant:8765", "192.168.1.5:8765", "[::1]:8080",
     "localhost", "nas.home.arpa"],
)
def test_hosts_a_rebinding_page_cannot_use(host):
    assert check_request(LAN, host, None, "GET", _settings()) is None


def test_dns_rebinding_host_refused():
    s = _settings()
    assert "Unknown host" in check_request(LAN, "rebind.attacker.example:8765", None, "GET", s)
    s = _settings(allowed_hosts=("inkbridge.mydomain.net",))
    assert check_request(LAN, "inkbridge.mydomain.net", None, "GET", s) is None


def test_cross_site_post_refused():
    s, host = _settings(), "homeassistant.local:8765"
    assert "Cross-site" in check_request(LAN, host, "https://evil.example", "POST", s)
    assert check_request(LAN, host, f"http://{host}", "POST", s) is None
    assert check_request(LAN, host, None, "POST", s) is None  # curl
    assert check_request(LAN, host, "https://evil.example", "GET", s) is None


def test_middleware_refuses(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from inkbridge.api.app import app

    monkeypatch.setenv("INKBRIDGE_DB_PATH", str(tmp_path / "s.db"))
    monkeypatch.setenv("INKBRIDGE_OPTIONS_FILE", str(tmp_path / "none.json"))
    monkeypatch.setenv("INKBRIDGE_LAN_ACCESS", "true")
    c = TestClient(app)
    assert c.get("/health").status_code == 200
    assert c.get("/health", headers={"host": "evil.example.com"}).status_code == 403
    assert c.post("/sync", headers={"origin": "https://evil.example"}).status_code == 403
    assert c.get("/docs").status_code == 404
    monkeypatch.setenv("INKBRIDGE_LAN_ACCESS", "false")
    assert c.get("/health").status_code == 403


def test_pasted_address_must_carry_state():
    with pytest.raises(ValueError):
        w.parse_pasted("4/0AbCdEf", "s1")  # a bare code: no state to check
    with pytest.raises(ValueError, match="older attempt"):
        w.parse_pasted("http://127.0.0.1:8765/inkbridge?code=4/abc", "s1")
    with pytest.raises(ValueError, match="older attempt"):
        w.parse_pasted("http://127.0.0.1:8765/inkbridge?state=s1&code=4/abc", None)
    assert w.parse_pasted("http://127.0.0.1:8765/inkbridge?state=s1&code=4/abc", "s1") == "4/abc"


def test_drive_connect_records_account_and_alerts(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from inkbridge.api.app import app
    from inkbridge.storage.state import StateStore
    from inkbridge.sync import watcher

    monkeypatch.setenv("INKBRIDGE_DB_PATH", str(tmp_path / "s.db"))
    monkeypatch.setenv("INKBRIDGE_OPTIONS_FILE", str(tmp_path / "none.json"))
    monkeypatch.setenv("INKBRIDGE_NOTIFY_URL", "http://hook")
    monkeypatch.setenv("INKBRIDGE_GOOGLE_OAUTH_CLIENT_JSON",
                       json.dumps({"installed": {"client_id": "c", "client_secret": "s"}}))
    StateStore(tmp_path / "s.db").set_meta(
        send_oauth_pending=json.dumps({"state": "s1", "verifier": "v"})
    )
    (tmp_path / "google-oauth-token.json").write_text(json.dumps({"account": "me@example.com"}))
    monkeypatch.setattr(w, "finish_auth", lambda client, code, verifier: {"refresh_token": "r"})
    monkeypatch.setattr(w, "account_email", lambda client, token: "other@example.com")
    sent = []
    monkeypatch.setattr(watcher.Notifier, "send", lambda self, t, m, e: sent.append(m))

    page = TestClient(app).post(
        "/drive/finish", data={"url": "http://127.0.0.1:8765/inkbridge?state=s1&code=x"}
    ).text
    assert "other@example.com" in page
    saved = json.loads((tmp_path / "google-oauth-token.json").read_text())
    assert saved["account"] == "other@example.com"
    assert sent and "other@example.com" in sent[0] and "was me@example.com" in sent[0]


def test_image_links_into_the_home_network_refused():
    public = lambda h, p: ["151.101.1.1"]
    pdf.check_public_url("https://images.example.com/a.png", public)
    with pytest.raises(ValueError, match="https"):
        pdf.check_public_url("http://images.example.com/a.png", public)
    for addr in ("192.168.1.10", "127.0.0.1", "169.254.169.254", "172.30.32.1", "::1", "fd00::1"):
        with pytest.raises(ValueError, match="private"):
            pdf.check_public_url("https://x.example.com/a.png", lambda h, p, a=addr: [a])


def test_redirect_into_the_home_network_refused(monkeypatch):
    import contextlib

    class Resp:
        is_redirect = True
        headers: ClassVar[dict] = {"location": "https://router.lan/admin.png"}

    monkeypatch.setattr("httpx.stream", lambda *a, **k: contextlib.nullcontext(Resp()))
    resolve = lambda h, p: ["192.168.1.1"] if h == "router.lan" else ["151.101.1.1"]
    with pytest.raises(ValueError, match="private"):
        pdf._download("https://images.example.com/a.png", 5, resolve)


def test_pdf_renderer_loads_only_data_uris():
    f = pdf._data_only_fetcher()
    fetch = getattr(f, "fetch", f)
    with pytest.raises(ValueError):
        fetch("file:///etc/hostname")
    with pytest.raises(ValueError):
        fetch("http://homeassistant:8123/")


def test_links_work_under_the_ingress_prefix(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from inkbridge.api.app import app

    monkeypatch.setenv("INKBRIDGE_DB_PATH", str(tmp_path / "s.db"))
    monkeypatch.setenv("INKBRIDGE_OPTIONS_FILE", str(tmp_path / "none.json"))
    monkeypatch.setenv("INKBRIDGE_LAN_ACCESS", "false")
    monkeypatch.setenv("INKBRIDGE_GOOGLE_OAUTH_CLIENT_JSON",
                       json.dumps({"installed": {"client_id": "c", "client_secret": "s"}}))
    c = TestClient(app, client=(INGRESS_PROXY, 50000))
    prefix = {"x-ingress-path": "/api/hassio_ingress/abc"}
    assert 'href="/api/hassio_ingress/abc/status"' in c.get("/", headers=prefix).text
    assert 'action="/api/hassio_ingress/abc/drive/finish"' in c.get("/drive", headers=prefix).text
