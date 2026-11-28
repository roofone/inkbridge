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


def _client_with_parent(relation=None):
    c = _client()
    props = {"Name": {"type": "title"}}
    if relation:
        props["Notebook page"] = {"type": "relation", "relation": {"data_source_id": relation}}
    sources = {
        "ds": {"properties": props, "parent": {"type": "database_id", "database_id": "db"}},
        "nbds": {"properties": {"Title": {"type": "title"}}},
    }
    c.data_sources.responses["retrieve"] = lambda data_source_id: sources[data_source_id]
    c.databases = Recorder(
        retrieve={"parent": {"type": "page_id", "page_id": "parentpage"}},
        create={"id": "nbdb", "data_sources": [{"id": "nbds"}]},
    )
    return c


def test_creates_notebooks_database_next_to_pages():
    c = _client_with_parent()
    pub = NotionPublisher(c, "ds")
    pub.ensure_schema()
    assert pub.notebooks_data_source_id == "nbds"
    name, kwargs = c.databases.log[-1]
    assert name == "create" and kwargs["parent"] == {"type": "page_id", "page_id": "parentpage"}
    rel = c.data_sources.log[-1][1]["properties"]["Notebook page"]["relation"]
    assert rel["data_source_id"] == "nbds"
    assert rel["dual_property"] == {"synced_property_name": "Pages"}


def test_reuses_linked_notebooks_database():
    c = _client_with_parent(relation="nbds")
    pub = NotionPublisher(c, "ds")
    pub.ensure_schema()
    assert pub.notebooks_data_source_id == "nbds"
    assert not [x for x in c.databases.log if x[0] == "create"]

    c.data_sources.responses["query"] = {"results": []}
    c.pages.responses["create"] = {"id": "nbrow"}
    assert pub.upsert_notebook("F1", "Meetings", "Work", "Work/Meetings.note") == "nbrow"
    props = c.pages.log[-1][1]["properties"]
    assert props["Title"]["title"][0]["text"]["content"] == "Meetings"
    assert props["Folder"] == {"select": {"name": "Work"}}

    pub.create(PAGE, Transcript("", "none"), b"png", notebook="nbrow")
    page_props = [x for x in c.pages.log if x[0] == "create"][-1][1]["properties"]
    assert page_props["Notebook page"] == {"relation": [{"id": "nbrow"}]}


def test_known_notebook_row_is_updated_in_place():
    c = _client_with_parent(relation="nbds")
    pub = NotionPublisher(c, "ds")
    pub.ensure_schema()
    c.pages.responses["retrieve"] = {"last_edited_time": "T1", "in_trash": False}
    assert pub.upsert_notebook("F1", "Renamed", "", "Renamed.note", known_id="nbrow") == "nbrow"
    name, kwargs = c.pages.log[-1]
    assert name == "update" and kwargs["properties"]["Folder"] == {"select": None}


def test_no_notebooks_database_when_parent_is_not_a_page():
    c = _client()  # data source without a parent page
    pub = NotionPublisher(c, "ds")
    pub.ensure_schema()
    assert pub.notebooks_data_source_id is None
    assert pub.upsert_notebook("F1", "n", "", "n.note") is None
    pub.create(PAGE, Transcript("", "none"), b"png")
    created = [kw for name, kw in c.pages.log if name == "create"][-1]
    assert "Notebook page" not in created["properties"]
