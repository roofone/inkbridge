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


def test_prompt_points_at_marked_headings():
    from inkbridge.ai.transcriber import base_prompt, build_prompt
    from inkbridge.models import Heading, PageRecord

    plain = PageRecord("F", "n", "n.note", "P", 0, (), (), None, "h")
    assert build_prompt(plain) == base_prompt()
    marked = PageRecord(
        "F", "n", "n.note", "P", 0,
        (Heading(2, (10, 500, 300, 560)), Heading(1, (10, 100, 300, 160))), (), None, "h",
    )
    prompt = build_prompt(marked)
    assert prompt.index("level 1: box left=10, top=100") < prompt.index("level 2: box left=10, top=500")


def test_prompt_points_at_stars():
    from inkbridge.ai.transcriber import build_prompt
    from inkbridge.models import PageRecord

    page = PageRecord("F", "n", "n.note", "P", 0, (), (), None, "h", True, ((10, 20, 30, 40),))
    assert "star at left=10, top=20, right=30, bottom=40" in build_prompt(page)


def test_preferences_go_into_the_prompt():
    msgs = FakeMessages()
    client = SimpleNamespace(beta=SimpleNamespace(messages=msgs))
    t = ClaudeTranscriber(client=client, preferences=lambda: "- I cross my sevens.")
    t.transcribe(PAGE, b"x")
    prompt = msgs.kwargs["messages"][0]["content"][1]["text"]
    assert "<writer_preferences>\n- I cross my sevens.\n</writer_preferences>" in prompt


def test_no_preferences_leaves_prompt_alone():
    from inkbridge.ai.transcriber import base_prompt, build_prompt

    assert build_prompt(PAGE, "") == base_prompt()


def test_prompt_covers_margin_symbols():
    from inkbridge.ai.transcriber import PROMPT

    for marker in ('"- ◆ text"', '"- ? text"', '"- → text"', "left margin"):
        assert marker in PROMPT


def test_crossed_out_writing_stays_out_of_lists_and_titles():
    from inkbridge.models import Transcript, drop_crossed, first_line_title

    t = Transcript(
        "- [ ] ~~Call Sam~~\n- [ ] Call ~~Sam~~ Alex\n- → ~~ask Kim~~\n- ? when\n"
        "- ◆ ~~go~~ wait\n⭐ ~~old~~\nplain ~~one~~ two\n1. ~~gone~~", "test")
    assert t.tasks == [("Call Alex", False)]
    assert t.crossed_tasks == ["Call Sam"]
    assert t.margin_items == {"decisions": ["wait"], "questions": ["when"], "follow_ups": []}
    assert t.highlights == []
    assert drop_crossed("  - a  b\n\n~~x~~\nend") == "  - a  b\n\nend"  # the rest untouched
    assert first_line_title(["~~Old name~~", "New name"]) == "New name"


def test_the_circled_question_mark_line_is_a_request_not_text():
    from inkbridge.models import split_marks

    assert split_marks("- ? who pays\n\n[claude notes]\n[clean up]") == (
        "- ? who pays", {"[claude notes]", "[clean up]"})
