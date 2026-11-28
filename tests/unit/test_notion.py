from types import SimpleNamespace

from inkbridge.adapters.notion.blocks import markdown_to_blocks
from inkbridge.adapters.notion.publisher import SCHEMA, NotionPublisher
from inkbridge.models import PageRecord, Transcript


def test_markdown_to_blocks():
    md = "# Title\n\nline one\nline two\n\n- [ ] todo\n- [x] done\n- bullet\n1. first"
    kinds = [(b["type"], b[b["type"]].get("checked")) for b in markdown_to_blocks(md)]
    assert kinds == [
        ("heading_1", None),
        ("paragraph", None),
        ("to_do", False),
        ("to_do", True),
        ("bulleted_list_item", None),
        ("numbered_list_item", None),
    ]
    para = markdown_to_blocks("a\nb")[0]
    assert para["paragraph"]["rich_text"][0]["text"]["content"] == "a b"


def test_long_text_is_chunked():
    block = markdown_to_blocks("x" * 4500)[0]
    assert [len(r["text"]["content"]) for r in block["paragraph"]["rich_text"]] == [2000, 2000, 500]


class Recorder:
    def __init__(self, **responses):
        self.log = []
        self.responses = responses

    def __getattr__(self, name):
        def call(**kwargs):
            self.log.append((name, kwargs))
            r = self.responses.get(name)
            return r(**kwargs) if callable(r) else r

        return call


def _client():
    data_sources = Recorder(
        retrieve={"properties": {"Name": {"type": "title"}}},
        query={"results": [{"id": "p1", "in_trash": False}]},
    )
    pages = Recorder(create={"id": "new"}, retrieve={"last_edited_time": "T1"})
    file_uploads = Recorder(create={"id": "up1"}, send={})
    children = Recorder()
    blocks = SimpleNamespace(children=children, delete=Recorder())
    return SimpleNamespace(
        data_sources=data_sources, pages=pages, file_uploads=file_uploads, blocks=blocks
    )


PAGE = PageRecord("F1", "Meetings", "Work/Meetings.note", "P1", 0, (), ("inkbridge",), None, "h")


def test_ensure_schema_adds_only_missing_columns():
    c = _client()
    added = NotionPublisher(c, "ds").ensure_schema()
    assert added == sorted(SCHEMA)
    assert c.data_sources.log[-1][0] == "update"


def test_find_filters_on_sync_key():
    c = _client()
    assert NotionPublisher(c, "ds").find("F1:P1") == "p1"
    _, kwargs = c.data_sources.log[-1]
    assert kwargs["filter"] == {"property": "Sync key", "rich_text": {"equals": "F1:P1"}}


def test_create_uploads_image_and_sets_properties():
    c = _client()
    pub = NotionPublisher(c, "ds")
    pid, edited = pub.create(PAGE, Transcript("# Weekly sync\n\nhello", "claude"), b"png")
    assert (pid, edited) == ("new", "T1")
    assert c.file_uploads.log[1][1]["file"] == ("P1.png", b"png", "image/png")
    name, kwargs = c.pages.log[0]
    assert name == "create"
    assert kwargs["parent"] == {"type": "data_source_id", "data_source_id": "ds"}
    props = kwargs["properties"]
    assert props["Name"]["title"][0]["text"]["content"] == "Weekly sync"
    assert props["Sync key"]["rich_text"][0]["text"]["content"] == "F1:P1"
    assert props["Keywords"]["multi_select"] == [{"name": "inkbridge"}]
    assert kwargs["children"][-1]["image"]["file_upload"]["id"] == "up1"


def test_title_falls_back_to_notebook_and_page():
    c = _client()
    NotionPublisher(c, "ds").create(PAGE, Transcript("", "none"), b"png")
    props = c.pages.log[0][1]["properties"]
    assert props["Name"]["title"][0]["text"]["content"] == "Meetings p1"


def test_tag_columns():
    page = PageRecord(
        "F1", "Meetings", "Work/Clients/Meetings.note", "P1", 0, (),
        ("a,b", "todo", "todo"), None, "h", starred=True,
    )
    c = _client()
    NotionPublisher(c, "ds").create(page, Transcript("", "none"), b"png")
    props = c.pages.log[0][1]["properties"]
    assert props["Keywords"]["multi_select"] == [{"name": "a b"}, {"name": "todo"}]
    assert props["Folder"] == {"select": {"name": "Work/Clients"}}
    assert props["Starred"] == {"checkbox": True}


def test_top_level_notebook_has_no_folder():
    page = PageRecord("F1", "Meetings", "Meetings.note", "P1", 0, (), (), None, "h")
    c = _client()
    NotionPublisher(c, "ds").create(page, Transcript("", "none"), b"png")
    assert c.pages.log[0][1]["properties"]["Folder"] == {"select": None}


def test_update_tags_leaves_title_and_body_alone():
    c = _client()
    edited = NotionPublisher(c, "ds").update_tags("p1", PAGE)
    assert edited == "T1"
    name, kwargs = c.pages.log[0]
    assert name == "update"
    assert set(kwargs["properties"]) == {"Notebook", "Keywords", "Folder", "Starred"}
    assert c.blocks.children.log == [] and c.file_uploads.log == []
