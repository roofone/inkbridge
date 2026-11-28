from inkbridge.config import PROXY_PLACEHOLDER, Settings


def test_proxy_injected_notion_auth(monkeypatch):
    monkeypatch.delenv("NOTION_TOKEN", raising=False)
    monkeypatch.setenv("INKBRIDGE_NOTION_AUTH_INJECTED", "1")
    assert Settings.from_env().notion_token == PROXY_PLACEHOLDER


def test_no_token_without_opt_in(monkeypatch):
    monkeypatch.delenv("NOTION_TOKEN", raising=False)
    monkeypatch.delenv("INKBRIDGE_NOTION_AUTH_INJECTED", raising=False)
    assert Settings.from_env().notion_token is None
