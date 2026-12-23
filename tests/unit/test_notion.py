from types import SimpleNamespace

import pytest

from inkbridge.adapters.notion.blocks import markdown_to_blocks
from inkbridge.adapters.notion.publisher import SCHEMA, NotionPublisher
from inkbridge.models import PageRecord, Transcript, first_line_title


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
    views = Recorder(
        create=lambda **kw: {"id": "v-" + kw["name"], "parent": {"database_id": "linkeddb"}},
        list={"results": []},
    )
    return SimpleNamespace(
        data_sources=data_sources,
        pages=pages,
        file_uploads=file_uploads,
        blocks=blocks,
        views=views,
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


@pytest.mark.parametrize(("markdown", "title"), [
    ("Order the new laptops", "Order the new laptops"),
    ("- [ ] **Call** the bank;", "Call the bank"),
    ("- → ⭐ Budget first [?]", "Budget first"),
    ("- ↳ Budget first", "Budget first"),
    ("1. First step", "First step"),
    ("- ? Who owns this?", "Who owns this?"),
    ("---\n-\n> Margin note: later\nReal line", "Real line"),
    ("3/14\n\nTrip to the coast. It rained all day long and we stayed in reading books.",
     "3/14 Trip to the coast"),
    ("3/14", "3/14"),
    ("3.5 hours of testing", "3.5 hours of testing"),
    ("Hm. " + "word " * 30, "Hm. word word word word word word word word word word word…"),
    ("-5 degrees outside", "-5 degrees outside"),
    ("Thinking it over...", "Thinking it over..."),
    ("<!-- blank page: no handwriting -->", None),
    ("[blank page: no handwritten content]", None),
    ("[illegible]", None),
    ("", None),
])
def test_first_line_title(markdown, title):
    assert first_line_title(markdown.splitlines()) == title


def test_page_without_heading_is_named_from_its_first_line():
    c = _client()
    NotionPublisher(c, "ds").create(PAGE, Transcript("- Budget first\n- Then dates", "claude"), b"")
    props = c.pages.log[0][1]["properties"]
    assert props["Name"]["title"][0]["text"]["content"] == "Budget first"


def _block(kind, text=""):
    return {"type": kind, kind: {"rich_text": [{"plain_text": text}] if text else []}}


@pytest.mark.parametrize(("title", "blocks", "name"), [
    ("Meetings p4", [_block("paragraph", "Budget first")], "Budget first"),
    ("Meetings p4", [_block("heading_3", "Decisions"), _block("bulleted_list_item", "Go"),
                     _block("divider"), _block("paragraph", "Budget first")], "Budget first"),
    ("Meetings p4", [_block("paragraph", "[blank page]")], None),
    ("Plan p4", [_block("heading_1", "Plan p4"), _block("paragraph", "Budget")], None),
    ("My own name", [_block("paragraph", "Budget first")], None),
])
def test_name_untitled(title, blocks, name):
    c = _client()
    c.pages.responses["retrieve"] = {"properties": {"Name": {"title": [{"plain_text": title}]}}}
    c.blocks.children.responses["list"] = {"results": [*blocks, _block("divider")]}
    assert NotionPublisher(c, "ds").name_untitled("p1") is bool(name)
    sent = [kw["properties"]["Name"]["title"][0]["text"]["content"]
            for n, kw in c.pages.log if n == "update"]
    assert sent == ([name] if name else [])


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
    assert set(kwargs["properties"]) == {
        "Notebook", "Keywords", "Folder", "Starred", "Sync key", "Page"
    }
    assert c.blocks.children.log == [] and c.file_uploads.log == []


def _client_with_parent(relation=None):
    c = _client()
    props = {"Name": {"type": "title"}}
    if relation:
        props["Notebook page"] = {"type": "relation", "relation": {"data_source_id": relation}}
    sources = {
        "ds": {"properties": props, "parent": {"type": "database_id", "database_id": "db"}},
        "nbds": {"properties": {"Title": {"type": "title"}}},
        "tkds": {"properties": {"Name": {"type": "title"}}},
    }
    c.data_sources.responses["retrieve"] = lambda data_source_id: sources[data_source_id]
    c.databases = Recorder(
        retrieve={"parent": {"type": "page_id", "page_id": "parentpage"}},
        create=lambda **kw: {
            "id": "db-" + kw["title"][0]["text"]["content"],
            "data_sources": [
                {"id": "nbds" if kw["title"][0]["text"]["content"] == "Notebooks" else "tkds"}
            ],
        },
    )
    return c


def test_creates_notebooks_database_next_to_pages():
    c = _client_with_parent()
    pub = NotionPublisher(c, "ds")
    pub.ensure_schema()
    assert (pub.notebooks_data_source_id, pub.tasks_data_source_id) == ("nbds", "tkds")
    creates = [kw for name, kw in c.databases.log if name == "create"]
    assert [kw["title"][0]["text"]["content"] for kw in creates] == ["Notebooks", "Tasks"]
    assert creates[0]["parent"] == {"type": "page_id", "page_id": "parentpage"}
    rels = {
        k: v["relation"]
        for name, kw in c.data_sources.log
        if name == "update"
        for k, v in kw["properties"].items()
        if "relation" in v
    }
    assert rels["Notebook page"]["data_source_id"] == "nbds"
    assert rels["Notebook page"]["dual_property"] == {"synced_property_name": "Pages"}
    assert rels["Tasks"]["data_source_id"] == "tkds"
    assert rels["Tasks"]["dual_property"] == {"synced_property_name": "Source page"}


def test_reuses_linked_notebooks_database():
    c = _client_with_parent(relation="nbds")
    pub = NotionPublisher(c, "ds")
    pub.ensure_schema()
    assert pub.notebooks_data_source_id == "nbds"
    # Only the Tasks database (not linked yet in this fake) is created.
    assert [kw["title"][0]["text"]["content"] for n, kw in c.databases.log if n == "create"] == [
        "Tasks"
    ]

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


def test_inline_formatting():
    from inkbridge.adapters.notion.blocks import restyle_rich_text

    rich = markdown_to_blocks("Next: **<u>Be bold.</u>** and *maybe* ~~not~~")[0]["paragraph"][
        "rich_text"
    ]
    assert [(r["text"]["content"], r.get("annotations")) for r in rich] == [
        ("Next: ", None),
        ("Be bold.", {"bold": True, "underline": True}),
        (" and ", None),
        ("maybe", {"italic": True}),
        (" ", None),
        ("not", {"strikethrough": True}),
    ]
    # Unpaired markers stay as written.
    assert markdown_to_blocks("5 * 3")[0]["paragraph"]["rich_text"][0]["text"]["content"] == "5 * 3"

    plain = [{"type": "text", "text": {"content": "**Opps**"}, "annotations": {"bold": False, "color": "default"}}]
    assert restyle_rich_text(plain)[0]["annotations"] == {"bold": True}
    assert restyle_rich_text([{"type": "text", "text": {"content": "fine"}}]) is None
    styled = [{"type": "text", "text": {"content": "**x**"}, "annotations": {"bold": True}}]
    assert restyle_rich_text(styled) is None


def test_highlights_and_tasks_from_transcript():
    t = Transcript("# T\n\n- ⭐ **Big** idea\n- [ ] Call Dana\n- [x] Send *deck*", "claude")
    assert t.highlights == ["Big idea"]
    assert t.tasks == [("Call Dana", False), ("Send deck", True)]
    c = _client()
    NotionPublisher(c, "ds").create(PAGE, t, b"png")
    props = c.pages.log[0][1]["properties"]
    assert props["Highlights"]["rich_text"][0]["text"]["content"] == "Big idea"


def test_margin_symbols_sorted_into_columns():
    md = (
        "# Weekly sync\n\nBudget review went long\n- [ ] Draft the plan\n◆ Ship in **March**\n"
        "- ? Who owns QA\n→ Dana: send the deck\n1. ◆ Keep the weekly slot\n"
        "Is this a question?\n? \n"
    )
    t = Transcript(md, "claude")
    assert t.margin_items == {
        "decisions": ["Ship in March", "Keep the weekly slot"],
        "questions": ["Who owns QA"],
        "follow_ups": ["Dana: send the deck"],
    }
    assert t.tasks == [("Draft the plan", False)]  # the margin square stays a checkbox
    c = _client()
    NotionPublisher(c, "ds").create(PAGE, t, b"png")
    props = c.pages.log[0][1]["properties"]
    assert props["Decisions"]["rich_text"][0]["text"]["content"] == "Ship in March\nKeep the weekly slot"
    assert props["Open questions"]["rich_text"][0]["text"]["content"] == "Who owns QA"
    assert props["Follow-ups"]["rich_text"][0]["text"]["content"] == "Dana: send the deck"


def test_summary_sections_at_top_of_body():
    from inkbridge.adapters.notion.publisher import summary_blocks

    t = Transcript("# Sync\n\nNotes\n- [x] Book room\n- → Dana: deck\n- ◆ Go", "claude")
    blocks = summary_blocks(t)
    text = [(b["type"], b[b["type"]]["rich_text"][0]["text"]["content"]) for b in blocks[:-1]]
    assert text == [
        ("heading_3", "Actions"), ("bulleted_list_item", "☑ Book room"),
        ("heading_3", "Decisions"), ("bulleted_list_item", "Go"),
        ("heading_3", "Follow-ups"), ("bulleted_list_item", "Dana: deck"),
    ]  # no Open questions section: it has no items
    assert blocks[-1]["type"] == "divider"
    c = _client()
    NotionPublisher(c, "ds").create(PAGE, t, b"png")
    children = c.pages.log[0][1]["children"]
    assert children[0]["type"] == "heading_3"
    body = [b["type"] for b in children[len(blocks):]]
    assert body[0] == "heading_1" and body.count("to_do") == 1  # transcript kept in full
    assert summary_blocks(Transcript("Just notes", "claude")) == []
    assert summary_blocks(Transcript("- [ ] Milk\n- [ ] Eggs", "claude")) == []  # plain to-dos


def test_no_margin_symbols_clears_columns():
    c = _client()
    NotionPublisher(c, "ds").create(PAGE, Transcript("Plain notes only", "claude"), b"png")
    props = c.pages.log[0][1]["properties"]
    assert props["Decisions"] == props["Open questions"] == props["Follow-ups"] == {"rich_text": []}


def test_reformat_blocks_rewrites_only_marked_text():
    c = _client()
    c.blocks.children.responses["list"] = {
        "results": [
            {"id": "b1", "type": "paragraph", "paragraph": {"rich_text": [
                {"type": "text", "text": {"content": "**Opps**"}, "annotations": {"bold": False}}
            ]}},
            {"id": "b2", "type": "paragraph", "paragraph": {"rich_text": [
                {"type": "text", "text": {"content": "plain"}, "annotations": {"bold": False}}
            ]}},
            {"id": "b3", "type": "divider", "divider": {}},
        ],
        "has_more": False,
    }
    updated = []
    c.blocks.update = lambda **kw: updated.append(kw)
    assert NotionPublisher(c, "ds").reformat_blocks("p1") is True
    assert [kw["block_id"] for kw in updated] == ["b1"]
    assert updated[0]["paragraph"]["rich_text"][0]["annotations"] == {"bold": True}


def test_split_by_heading_column_is_read_and_ticked():
    c = _client_with_parent(relation="nbds")
    pub = NotionPublisher(c, "ds")
    pub.ensure_schema()
    added = [kw["properties"] for n, kw in c.data_sources.log
             if n == "update" and kw["data_source_id"] == "nbds"]
    assert any(p.get("Split by heading") == {"checkbox": {}} for p in added)

    def row(file_id, trashed=False):
        return {"in_trash": trashed, "properties": {"Notebook ID": {"rich_text": [
            {"plain_text": file_id, "text": {"content": file_id}}]}}}

    pages = iter([
        {"results": [row("F1"), row("F9", trashed=True)], "has_more": True, "next_cursor": "c2"},
        {"results": [row("F2")], "has_more": False},
    ])
    c.data_sources.responses["query"] = lambda **kw: next(pages)
    assert pub.split_notebooks() == {"F1", "F2"}
    queries = [kw for n, kw in c.data_sources.log if n == "query"]
    assert queries[0]["filter"] == {"property": "Split by heading", "checkbox": {"equals": True}}
    assert queries[1]["start_cursor"] == "c2"

    pub.tick_split("nbrow")
    assert c.pages.log[-1] == (
        "update", {"page_id": "nbrow", "properties": {"Split by heading": {"checkbox": True}}}
    )


def test_split_notebooks_is_none_without_notebooks_database():
    assert NotionPublisher(_client(), "ds").split_notebooks() is None


def test_new_notebook_row_gets_a_page_list():
    c = _client_with_parent(relation="nbds")
    pub = NotionPublisher(c, "ds")
    pub.ensure_schema()
    c.data_sources.responses["query"] = {"results": []}
    c.pages.responses["create"] = {"id": "nbrow"}
    c.blocks.children.responses["list"] = {"results": [], "has_more": False}
    assert pub.upsert_notebook("F1", "My Notebook", "", "My Notebook.note") == "nbrow"
    first, second = [kw for name, kw in c.views.log if name == "create"]
    assert first["create_database"] == {"parent": {"type": "page_id", "page_id": "nbrow"}}
    assert (first["name"], first["type"], first["data_source_id"]) == ("Pages", "list", "ds")
    assert first["filter"] == {"property": "Notebook page", "relation": {"contains": "nbrow"}}
    assert first["sorts"] == [{"property": "Page", "direction": "ascending"}]
    # The gallery is a second tab on the same linked database, not a second block.
    assert second["database_id"] == "linkeddb" and "create_database" not in second
    assert second["configuration"] == {"type": "gallery", "cover": {"type": "page_content"}}


def test_page_list_is_not_added_twice():
    c = _client()
    c.blocks.children.responses["list"] = {
        "results": [{"id": "linkeddb", "type": "child_database"}],
        "has_more": False,
    }
    c.views.responses["list"] = {"results": [{"id": "v1", "data_source_id": "ds"}]}
    pub = NotionPublisher(c, "ds")
    assert pub.add_page_views("nbrow") is False
    assert not [n for n, _ in c.views.log if n == "create"]


def test_page_list_failure_does_not_stop_sync():
    c = _client_with_parent(relation="nbds")
    pub = NotionPublisher(c, "ds")
    pub.ensure_schema()
    c.data_sources.responses["query"] = {"results": []}
    c.pages.responses["create"] = {"id": "nbrow"}

    def boom(**kw):
        raise RuntimeError("views API unavailable")

    c.blocks.children.responses["list"] = boom
    assert pub.upsert_notebook("F1", "My Notebook", "", "My Notebook.note") == "nbrow"


def test_backfill_adds_page_list_to_rows_without_one():
    c = _client_with_parent(relation="nbds")
    pub = NotionPublisher(c, "ds")
    pub.ensure_schema()
    c.data_sources.responses["query"] = {
        "results": [{"id": "a"}, {"id": "b", "in_trash": True}, {"id": "c"}],
        "has_more": False,
    }
    c.blocks.children.responses["list"] = {"results": [], "has_more": False}
    assert pub.add_all_page_views() == 2
    parents = [
        kw["create_database"]["parent"]["page_id"]
        for n, kw in c.views.log
        if n == "create" and "create_database" in kw
    ]
    assert parents == ["a", "c"]


def test_list_tasks_reads_rows_and_pages():
    def row(i, done, trashed=False):
        return {
            "id": f"r{i}", "in_trash": trashed, "url": f"https://www.notion.so/r{i}",
            "properties": {
                "Name": {"title": [{"plain_text": f"Task {i}"}]},
                "Done": {"checkbox": done},
                "Source page": {"relation": [{"id": "pg"}]},
                "Notebook": {"select": {"name": "My Notebook"}},
            },
        }

    pages = iter([
        {"results": [row(1, False), row(2, True, trashed=True)], "has_more": True,
         "next_cursor": "c"},
        {"results": [row(3, True)], "has_more": False},
    ])
    c = _client()
    c.data_sources.responses["query"] = lambda **kw: next(pages)
    p = NotionPublisher(c, "ds")
    assert p.list_tasks() == {}  # no Tasks database
    p.tasks_data_source_id = "tasks"
    rows = p.list_tasks()
    assert sorted(rows) == ["r1", "r3"]
    assert rows["r3"] == {
        "title": "Task 3", "done": True, "source": "pg", "notebook": "My Notebook",
        "url": "https://www.notion.so/r3",
    }
    assert c.data_sources.log[-1][1]["start_cursor"] == "c"


def test_unsure_words_are_listed_once():
    from inkbridge.adapters.notion.publisher import unsure_words

    assert unsure_words("Met Callum (?) about the lake (?)\nCallum (?) again") == ["Callum", "lake"]
    assert unsure_words("Met Callum [?] at the lake (?)") == ["Callum", "lake"]
