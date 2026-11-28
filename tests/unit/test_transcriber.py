from types import SimpleNamespace

from inkbridge.ai.transcriber import (
    ChainTranscriber,
    ClaudeTranscriber,
    NativeTextTranscriber,
    build_transcriber,
)
from inkbridge.models import PageRecord

PAGE = PageRecord("F", "N", "N.note", "P", 0, (), (), None, "h")


class FakeMessages:
    def __init__(self, stop_reason="end_turn"):
        self.kwargs = None
        self.stop_reason = stop_reason

    def create(self, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(
            stop_reason=self.stop_reason,
            model=kwargs["model"],
            content=[SimpleNamespace(type="text", text="# Hello\n\nworld\n")],
        )


def _claude(stop_reason="end_turn"):
    msgs = FakeMessages(stop_reason)
    client = SimpleNamespace(beta=SimpleNamespace(messages=msgs))
    return ClaudeTranscriber(client=client), msgs


def test_claude_sends_png_and_returns_markdown():
    t, msgs = _claude()
    out = t.transcribe(PAGE, b"\x89PNG")
    assert out.markdown == "# Hello\n\nworld"
    assert out.source == "claude"
    assert out.title == "Hello"
    image = msgs.kwargs["messages"][0]["content"][0]
    assert image["source"]["media_type"] == "image/png"
    assert msgs.kwargs["model"] == "claude-opus-5-5"


def test_refusal_returns_none():
    t, _ = _claude("refusal")
    assert t.transcribe(PAGE, b"x") is None


def test_chain_prefers_native_text():
    t, msgs = _claude()
    native_page = PageRecord("F", "N", "N.note", "P", 0, (), (), "tablet text", "h")
    out = ChainTranscriber(NativeTextTranscriber(), t).transcribe(native_page, b"x")
    assert out.source == "native"
    assert msgs.kwargs is None


def test_auto_without_key_never_calls_claude():
    out = build_transcriber("auto", None, "m").transcribe(PAGE, b"x")
    assert out.source == "none"
