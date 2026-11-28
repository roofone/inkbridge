from inkbridge.adapters.supernote.parser import parse_notebook
from inkbridge.rendering.png import render_page_png


def test_extracts_ids_headings_keywords(notebook_v1):
    parsed = parse_notebook(notebook_v1.data, "Work/Meetings.note")
    assert parsed.file_id == notebook_v1.file_id
    assert parsed.name == "Meetings"
    assert [p.page_id for p in parsed.pages] == [p.page_id for p in notebook_v1.pages]
    assert len(parsed.pages[0].headings) == 1
    assert parsed.pages[0].headings[0].level == 1
    assert parsed.pages[0].keywords == ("inkbridge",)
    assert parsed.pages[1].keywords == ("ideas",)


def test_hash_is_stable_and_changes_with_ink(notebook_v1, notebook_v2):
    a = parse_notebook(notebook_v1.data, "x.note")
    b = parse_notebook(notebook_v1.data, "x.note")
    c = parse_notebook(notebook_v2.data, "x.note")
    assert [p.content_hash for p in a.pages] == [p.content_hash for p in b.pages]
    # Same page identity, different ink on page 1 only.
    assert [p.sync_key for p in a.pages] == [p.sync_key for p in c.pages]
    assert a.pages[0].content_hash != c.pages[0].content_hash
    assert a.pages[1].content_hash == c.pages[1].content_hash


def test_render_png(notebook_v1):
    parsed = parse_notebook(notebook_v1.data, "x.note")
    png = render_page_png(parsed.notebook, 0)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    from io import BytesIO

    from PIL import Image

    assert Image.open(BytesIO(png)).size == (parsed.notebook.width, parsed.notebook.height)


def test_star_and_folder(notebook_v1):
    from types import SimpleNamespace

    from inkbridge.adapters.supernote.parser import _has_star

    parsed = parse_notebook(notebook_v1.data, "Work/Meetings.note")
    assert parsed.pages[0].starred is False
    assert parsed.pages[0].folder == "Work"
    assert _has_star(SimpleNamespace(metadata=SimpleNamespace(five_star=["1,2,3,4,5,6,7,8,9,10,0"])))
    assert not _has_star(SimpleNamespace())


def test_tag_hash_ignores_ink_but_tracks_tags(notebook_v1, notebook_v2):
    a = parse_notebook(notebook_v1.data, "Work/Meetings.note").pages[1]
    moved = parse_notebook(notebook_v1.data, "Projects/Meetings.note").pages[1]
    assert a.content_hash == moved.content_hash
    assert a.meta_hash != moved.meta_hash


def test_star_boxes():
    from types import SimpleNamespace

    from inkbridge.adapters.supernote.parser import _star_boxes

    page = SimpleNamespace(
        metadata=SimpleNamespace(five_star=["1100,1700,1150,1650,1200,1700,1180,1760,1120,1760,0"])
    )
    assert _star_boxes(page) == ((1100, 1650, 1200, 1760),)
    assert _star_boxes(SimpleNamespace(metadata=SimpleNamespace(five_star=["junk"]))) == ()
