from inkbridge.config import PROXY_PLACEHOLDER, Settings


def test_proxy_injected_notion_auth(monkeypatch):
    monkeypatch.delenv("NOTION_TOKEN", raising=False)
    monkeypatch.setenv("INKBRIDGE_NOTION_AUTH_INJECTED", "1")
    assert Settings.from_env().notion_token == PROXY_PLACEHOLDER


def test_no_token_without_opt_in(monkeypatch):
    monkeypatch.delenv("NOTION_TOKEN", raising=False)
    monkeypatch.delenv("INKBRIDGE_NOTION_AUTH_INJECTED", raising=False)
    assert Settings.from_env().notion_token is None


def test_inkbridge_anthropic_key_wins(monkeypatch):
    monkeypatch.setenv("INKBRIDGE_ANTHROPIC_API_KEY", "prefixed")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "plain")
    assert Settings.from_env().anthropic_api_key == "prefixed"


def test_anthropic_key_fallback(monkeypatch):
    monkeypatch.delenv("INKBRIDGE_ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "plain")
    assert Settings.from_env().anthropic_api_key == "plain"
