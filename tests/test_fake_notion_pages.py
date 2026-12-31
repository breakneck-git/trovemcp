"""The fake Notion refuses a page request as Notion does (API 2026-03-11).

The fake stands in for Notion in every write test, so what it lets through is
what those tests cannot catch: a body key Notion refuses, a page kept after the
request that made it was refused, more blocks in one request than Notion takes.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from daemon import DS_MAIN, DS_OTHER, O21, P1
from fake_notion import FakeNotion, database_of
from support import NOTION_VERSION
from test_body import block
from test_read_body import _put
from test_write_synced_copy import ORIGINAL, _copy, _original_on_o21

from trove.notion import NotionClient, NotionHTTPError

FIRST_MADE = "00000000-0000-4000-9000-000000000001"
NAME = {"Name": {"title": [{"type": "text", "text": {"content": "New"}}]}}


@pytest.fixture(name="client")
def notion_client(fake: FakeNotion) -> NotionClient:
    return NotionClient("secret-xyz", version=NOTION_VERSION, base_url=fake.base_url)


def refused(call: Any) -> NotionHTTPError:
    with pytest.raises(NotionHTTPError) as caught:
        call()
    return caught.value


def create(client: NotionClient, **body: Any) -> dict:
    return client.create_page({"parent": {"data_source_id": DS_MAIN}, **body})


def test_a_key_notion_does_not_take_when_a_page_is_made_is_a_validation_error(
    client: NotionClient,
) -> None:
    error = refused(lambda: create(client, properties=NAME, is_locked=True))

    assert (error.status, error.code) == (400, "validation_error")
    assert "is_locked" in str(error.message)


def test_a_key_notion_does_not_take_when_a_page_is_patched_is_a_validation_error(
    client: NotionClient,
) -> None:
    error = refused(lambda: client.patch_page(P1, {"parent": {"page_id": P1}}))

    assert (error.status, error.code) == (400, "validation_error")
    assert "parent" in str(error.message)


def test_the_keys_notion_takes_are_taken(client: NotionClient) -> None:
    icon = {"type": "emoji", "emoji": "🌱"}
    made = create(client, properties=NAME, icon=icon, notifications={"mode": "silent"})
    assert (made["id"], made["icon"]) == (FIRST_MADE, icon)

    patched = client.patch_page(made["id"], {"is_locked": True,
                                             "notifications": {"mode": "silent"}})
    assert patched["id"] == FIRST_MADE
    assert client.get_page(FIRST_MADE)["icon"] == icon


def test_a_page_made_by_a_request_notion_refuses_is_not_kept(
    fake: FakeNotion, client: NotionClient
) -> None:
    error = refused(lambda: create(client, properties={"No such property": NAME["Name"]}))
    assert error.status == 400

    assert refused(lambda: client.get_page(FIRST_MADE)).status == 404
    assert create(client, properties=NAME)["id"] == FIRST_MADE
    assert len(fake.posts()) == 2


@pytest.mark.parametrize(("per_block", "ok"), [(9, True), (10, False)])
def test_a_request_of_more_than_1000_blocks_is_a_validation_error(
    client: NotionClient, per_block: int, ok: bool
) -> None:
    """100 blocks, each with `per_block` under it: 1000 blocks are the most."""
    def block() -> dict:
        text = [{"type": "text", "text": {"content": "x"}}]
        return {"type": "bulleted_list_item", "bulleted_list_item": {
            "rich_text": text, "children": [
                {"type": "paragraph", "paragraph": {"rich_text": text}}
                for _ in range(per_block)]}}

    blocks = [block() for _ in range(100)]
    if ok:
        create(client, properties=NAME, children=blocks)
        client.append_block_children(P1, {"children": blocks})
        return
    created = refused(lambda: create(client, properties=NAME, children=blocks))
    appended = refused(lambda: client.append_block_children(P1, {"children": blocks}))
    for error in (created, appended):
        assert (error.status, error.code) == (400, "validation_error")
        assert "1000" in str(error.message)


@pytest.mark.parametrize(("size", "ok"), [(512_000, True), (513_234, False)])
def test_a_request_of_more_bytes_than_notion_takes_is_a_413(
    fake: FakeNotion, client: NotionClient, size: int, ok: bool
) -> None:
    fake.takes_longer = True

    def blocks_of(signs: int) -> dict:
        """Three paragraphs of 100 texts each, of so many signs in all."""
        lengths = [signs // 300 + (n < signs % 300) for n in range(300)]
        return {"children": [{"type": "paragraph", "paragraph": {"rich_text": [
            {"type": "text", "text": {"content": "x" * length}} for length in lengths[at::3]]}}
            for at in range(3)]}

    blocks = blocks_of(size - len(json.dumps(blocks_of(0))))
    assert len(json.dumps(blocks)) == size
    if ok:
        client.append_block_children(P1, blocks)
        return
    error = refused(lambda: client.append_block_children(P1, blocks))
    assert (error.status, error.code, error.message) == (413, None, "Request body too large.")
    assert fake.block_ids(P1) == []


def test_the_time_a_page_was_made_is_to_the_minute(client: NotionClient) -> None:
    page = client.create_page(
        {"parent": {"data_source_id": DS_MAIN}, "properties": NAME})

    assert page["created_time"].endswith(":00.000Z")


def test_the_time_a_page_was_edited_is_to_the_minute(client: NotionClient) -> None:
    made = create(client, properties=NAME)
    patched = client.patch_page(made["id"], {"properties": NAME})

    assert made["last_edited_time"].endswith(":00.000Z")
    assert patched["last_edited_time"].endswith(":00.000Z")


# -- a page under one in the trash ---------------------------------------------------

TOP, CHILD, GRANDCHILD = (f"00000000-0000-4000-9000-0000000000{n}" for n in (51, 52, 53))


def _loose(fake: FakeNotion, page_id: str, parent_id: str) -> None:
    fake.put_loose_page(
        {"id": page_id, "last_edited_time": "2026-01-01T00:00:00.000Z",
         "properties": {"title": {"id": "title", "type": "title", "title": []}}},
        {"type": "page_id", "page_id": parent_id})
    fake.put_children(page_id, [{"object": "block", "id": f"{page_id[:-2]}99",
                                 "type": "paragraph", "has_children": False,
                                 "paragraph": {"rich_text": []}}])


def test_a_page_under_a_page_in_the_trash_is_served_in_the_trash_at_any_depth(
    fake: FakeNotion, client: NotionClient,
) -> None:
    """As live Notion answered a child and a grandchild: in the trash themselves,
    their parent as it was, their bodies listed empty; back once the top is."""
    _loose(fake, TOP, P1)
    _loose(fake, CHILD, TOP)
    _loose(fake, GRANDCHILD, CHILD)
    fake.trash(TOP)

    for page_id in (CHILD, GRANDCHILD):
        page = client.get_page(page_id)
        assert page["in_trash"] is True
        assert page["parent"]["page_id"] == (TOP if page_id == CHILD else CHILD)
        assert client.block_children(page_id)["results"] == []
    fake.restore(TOP)
    assert client.get_page(GRANDCHILD)["in_trash"] is False
    assert len(client.block_children(GRANDCHILD)["results"]) == 1


def test_a_page_in_the_trash_takes_no_write_until_it_is_out_of_it(
    fake: FakeNotion, client: NotionClient,
) -> None:
    """As seen live (probe T13): blocks, a files property and a title are refused in the same
    words, and nothing of them lands."""
    fake.put_page(DS_MAIN, {**fake.page(P1), "properties": {
        **fake.page(P1)["properties"], "Files": {"id": "file", "type": "files", "files": []}}})
    before = copy.deepcopy(fake.page(P1)["properties"])
    fake.trash(P1)
    link = {"name": "a", "type": "external", "external": {"url": "https://example.com/a"}}

    for write in (
        lambda: client.append_block_children(P1, {"children": [
            {"type": "paragraph", "paragraph": {"rich_text": []}}]}),
        lambda: client.patch_page(P1, {"properties": {"Files": {"files": [link]}}}),
        lambda: client.patch_page(P1, {"properties": NAME}),
    ):
        error = refused(write)
        assert (error.status, error.code) == (400, "validation_error")
        assert error.message == ("Can't edit block that is archived. You must unarchive the "
                                 "block before editing.")

    client.patch_page(P1, {"in_trash": False})
    assert fake.page(P1)["properties"] == before
    assert fake.block_ids(P1) == []
    client.patch_page(P1, {"properties": NAME})


@pytest.mark.parametrize("above", ["a page", "a page further up", "its database"])
def test_a_page_under_one_in_the_trash_takes_no_write_until_that_is_back(
    fake: FakeNotion, client: NotionClient, above: str,
) -> None:
    """As seen live (probe p21): its body, its title, a comment and its own way to the trash
    are refused in the same words, and nothing of them lands."""
    _loose(fake, TOP, P1)
    _loose(fake, CHILD, TOP)
    _loose(fake, GRANDCHILD, CHILD)
    page = {"a page": CHILD, "a page further up": GRANDCHILD, "its database": P1}[above]
    _put(fake, page, [block("bulleted_list_item", "item",
                            children=[block("paragraph", "inside")])])
    (item,) = fake.block_ids(page)
    (inside,) = fake.block_ids(item)
    flags = fake.database(database_of(DS_MAIN)) if above == "its database" else None
    fake.trash(TOP) if flags is None else flags.update(in_trash=True)
    words = {"rich_text": [{"type": "text", "text": {"content": "more"}}]}
    more = {"children": [{"type": "paragraph", "paragraph": words}]}
    title = NAME if page == P1 else {"title": {"title": words["rich_text"]}}
    writes = [
        lambda: client.append_block_children(page, more),
        lambda: client.append_block_children(item, more),
        lambda: client.update_block(inside, {"paragraph": words}),
        lambda: client.delete_block(inside),
        lambda: client.patch_page(page, {"properties": title}),
        lambda: client.patch_page(page, {"in_trash": True}),
        lambda: client.create_comment({"parent": {"page_id": page}, **words}),
    ]

    for write in writes:
        error = refused(write)
        assert (error.status, error.code) == (400, "validation_error")
        assert error.message == ("Can't edit page on block with an archived ancestor. You must "
                                 "unarchive the ancestor before editing page.")

    fake.restore(TOP) if flags is None else flags.update(in_trash=False)
    assert (fake.block_ids(page), fake.block_ids(item)) == ([item], [inside])
    assert fake.comments() == [] and fake.page(page)["in_trash"] is False
    for write in writes:
        write()


def test_the_first_item_of_a_list_keeps_its_start_and_format_and_the_next_takes_neither(
    fake: FakeNotion, client: NotionClient,
) -> None:
    """As live Notion answered: an update of its text, its trash and its return."""
    number: dict[str, Any] = {"list_start_index": 5, "list_format": "roman"}
    first, second = block("numbered_list_item", "one", **number), block("numbered_list_item", "two")
    _put(fake, P1, [first, second])

    def listed() -> list[dict]:
        return [{k: b["numbered_list_item"][k] for k in number if k in b["numbered_list_item"]}
                for b in client.block_children(P1)["results"]]

    edited = client.update_block(first["id"], {"numbered_list_item": {"rich_text": [
        {"type": "text", "text": {"content": "ONE"}}]}})
    assert number.items() <= edited["numbered_list_item"].items()
    assert listed() == [number, {}]
    client.delete_block(first["id"])
    assert listed() == [{}]
    client.update_block(first["id"], {"in_trash": False})
    assert listed() == [{}, number]


def test_a_page_under_a_row_in_the_trash_is_served_in_the_trash(
    fake: FakeNotion, client: NotionClient,
) -> None:
    """As live Notion answered a page under a row of a database read by id: in the
    trash itself while the row is, back once the row is. Its body listed empty was
    not measured there: the fake lists it as it is."""
    _loose(fake, CHILD, P1)
    fake.trash(P1)

    assert client.get_page(P1)["in_trash"] is True
    assert client.get_page(CHILD)["in_trash"] is True
    assert client.get_page(CHILD)["parent"]["page_id"] == P1
    assert len(client.block_children(CHILD)["results"]) == 1
    fake.restore(P1)
    assert client.get_page(CHILD)["in_trash"] is False


@pytest.mark.parametrize("taken", ["the original", "a block round it"])
def test_a_copy_of_a_synced_block_whose_original_went_to_the_trash(
    client: NotionClient, fake: FakeNotion, taken: str
) -> None:
    """Not found where the original itself was deleted, an empty list where a block round it
    was; what it held once that is back (seen live)."""
    original, copy = _original_on_o21(), _copy()
    round_it = block("toggle", "around", children=[original])
    copy["children"] = original["children"]
    _put(fake, O21, [round_it])
    _put(fake, P1, [copy])
    gone = ORIGINAL if taken == "the original" else round_it["id"]
    held = client.block_children(copy["id"])["results"]

    client.delete_block(gone)

    if taken == "the original":
        error = refused(lambda: client.block_children(copy["id"]))
        assert (error.status, error.code) == (404, "object_not_found")
        assert ORIGINAL in str(error.message)
    else:
        assert client.block_children(copy["id"])["results"] == []
    client.update_block(gone, {"in_trash": False})
    assert client.block_children(copy["id"])["results"] == held != []


@pytest.mark.parametrize("config", [
    {}, {"type": "dual_property", "dual_property": {}}, {"database_id": DS_OTHER},
], ids=["nothing", "a mode", "a database"])
def test_a_relation_that_names_no_data_source_is_a_validation_error(
    client: NotionClient, config: dict
) -> None:
    """In Notion's own words (seen live), of a property held as of a new one."""
    asked = {"relation": config}
    said = "Link.relation.data_source_id should be defined, instead was `undefined`."

    new = refused(lambda: client.patch_data_source(DS_MAIN, {"properties": {"Link": asked}}))
    held = refused(lambda: client.patch_data_source(DS_MAIN, {"properties": {"eown": asked}}))
    made = refused(lambda: client.create_database({
        "parent": {"type": "page_id", "page_id": P1},
        "initial_data_source": {"properties": {"Name": {"title": {}}, "Link": asked}}}))

    assert [(e.status, e.code) for e in (new, held, made)] == [(400, "validation_error")] * 3
    assert new.message == f"body failed validation: body.properties.{said}"
    assert made.message == \
        f"body failed validation: body.initial_data_source.properties.{said}"
    assert "eown.relation.data_source_id should be defined" in str(held.message)


@pytest.mark.parametrize("group", [None, "", "Nope"], ids=repr)
def test_a_group_that_a_status_does_not_hold_is_a_validation_error(
    client: NotionClient, fake: FakeNotion, group: str | None
) -> None:
    """Of an option held and of a new one alike, and the schema stays as it was (seen live)."""
    def patch(*options: dict) -> dict:
        return client.patch_data_source(DS_MAIN, {"properties": {"Phase": {"status": {
            "options": list(options)}}}})

    made = patch({"name": "A", "group": "Complete"})["properties"]["Phase"]["status"]
    first = {"id": made["options"][0]["id"]}

    errors = [refused(lambda: patch({**first, "group": group})),
              refused(lambda: patch(first, {"name": "B", "group": group}))]

    assert [(e.status, e.code) for e in errors] == [(400, "validation_error")] * 2
    assert fake.source(DS_MAIN)["properties"]["Phase"]["status"] == made
