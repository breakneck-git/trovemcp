"""The fake Notion refuses a page request as Notion does (API 2026-03-11).

The fake stands in for Notion in every write test, so what it lets through is
what those tests cannot catch: a body key Notion refuses, a page kept after the
request that made it was refused, more blocks in one request than Notion takes.
"""

from __future__ import annotations

from typing import Any

import pytest
from fake_notion import FakeNotion
from test_write_daemon import DS_MAIN, P1

from trove.notion import NotionClient, NotionHTTPError

FIRST_MADE = "00000000-0000-4000-9000-000000000001"
NAME = {"Name": {"title": [{"type": "text", "text": {"content": "New"}}]}}


@pytest.fixture(name="client")
def notion_client(fake: FakeNotion) -> NotionClient:
    return NotionClient("secret-xyz", version="2026-03-11", base_url=fake.base_url)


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
    made = create(client, properties=NAME, icon={"type": "emoji", "emoji": "🌱"},
                  notifications={"mode": "silent"})
    client.patch_page(made["id"], {"is_locked": True, "notifications": {"mode": "silent"}})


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


def test_the_time_a_page_was_made_is_to_the_minute(client: NotionClient) -> None:
    page = client.create_page(
        {"parent": {"data_source_id": DS_MAIN}, "properties": NAME})

    assert page["created_time"].endswith(":00.000Z")


def test_the_time_a_page_was_edited_is_to_the_minute(client: NotionClient) -> None:
    made = create(client, properties=NAME)
    patched = client.patch_page(made["id"], {"properties": NAME})

    assert made["last_edited_time"].endswith(":00.000Z")
    assert patched["last_edited_time"].endswith(":00.000Z")
