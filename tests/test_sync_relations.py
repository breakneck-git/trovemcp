"""Completing the fields a page response cuts at 25.

A full pass reads the rest of a relation, a people list or the mentions of a text
through the property item endpoint; `version` is still taken from the query form.
Notion is the fake on 127.0.0.1. Every id and value is invented.
"""

from __future__ import annotations

import json

import pytest
from db_fixtures import host_settings
from fake_notion import FakeNotion
from support import client_for

from trove.flatten import strip_volatile
from trove.settings import Source
from trove.sync import passes, relations
from trove.sync.pages import by_id
from trove.version import page_version

DS = "00000000-0000-4000-8000-0000000000d1"
T0 = "2026-10-17T07:00:00.000Z"


def nid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def page_id(n: int) -> str:
    return nid(n)


def target_id(n: int) -> str:
    # Pages and users the fields point to: a range apart from the listed pages.
    return nid(500_000 + n)


def user(n: int) -> dict:
    return {"object": "user", "id": target_id(n), "name": f"Person {n}"}


def mention(n: int) -> dict:
    return {
        "type": "mention",
        "mention": {"type": "page", "page": {"id": target_id(n)}},
        "annotations": {},
        "plain_text": f"Note {n}",
        "href": None,
    }


def relation_prop(pid: str, count: int, has_more: bool) -> dict:
    return {
        "id": pid,
        "type": "relation",
        "relation": [{"id": target_id(n)} for n in range(count)],
        "has_more": has_more,
    }


def relation_items(pid: str, count: int) -> list[dict]:
    return [
        {"object": "property_item", "id": pid, "type": "relation",
         "relation": {"id": target_id(n)}}
        for n in range(count)
    ]


def make_page(n: int, extra: dict) -> dict:
    """A page keyed by property name, as the API sends it; `extra` maps name → property."""
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": "2026-10-16T10:00:00.000Z",
        "properties": {
            "Name": {
                "id": "title",
                "type": "title",
                "title": [{"type": "text", "text": {"content": f"Loan {n}", "link": None},
                           "annotations": {}, "plain_text": f"Loan {n}"}],
            },
            "Fee": {"id": "pts", "type": "number", "number": n},
            **extra,
        },
    }


SOURCE = Source(name="loans", data_source_id=DS)
SETTINGS = host_settings(SOURCE)


@pytest.fixture
def fake():
    with FakeNotion() as fake:
        fake.add_source(DS, {"title": [], "properties": {}})
        yield fake


def run_full(fake: FakeNotion, conn) -> None:
    passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, T0)


def stored(conn, n: int) -> tuple[dict, dict | None, str]:
    row = conn.execute(
        "SELECT props_json, incomplete_json, version FROM pages WHERE id=?", (page_id(n),)
    ).fetchone()
    incomplete = json.loads(row["incomplete_json"]) if row["incomplete_json"] else None
    return json.loads(row["props_json"]), incomplete, row["version"]


def item_requests(fake: FakeNotion) -> list[str]:
    return [path for method, path, *_ in fake.requests
            if method == "GET" and "/properties/" in path]


def last_run(conn) -> dict:
    return dict(conn.execute("SELECT * FROM sync_runs ORDER BY id DESC").fetchone())


def test_relation_at_cap_is_completed(fake, conn) -> None:
    fake.put_page(DS, make_page(1, {"Sub-loans": relation_prop("rel", 25, has_more=True)}))
    fake.put_property_items(page_id(1), "rel", relation_items("rel", 250))

    run_full(fake, conn)

    props, incomplete, _ = stored(conn, 1)
    assert [x["id"] for x in props["rel"]["relation"]] == [target_id(n) for n in range(250)]
    assert props["rel"]["has_more"] is False
    assert relations.relation_ids(props, "rel") == {target_id(n) for n in range(250)}
    assert incomplete is None
    assert len(item_requests(fake)) == 3  # 100 + 100 + 50


def test_relation_under_cap_not_fetched(fake, conn) -> None:
    fake.put_page(DS, make_page(1, {"Sub-loans": relation_prop("rel", 24, has_more=False)}))
    fake.put_property_items(page_id(1), "rel", relation_items("rel", 24))

    run_full(fake, conn)

    props, incomplete, _ = stored(conn, 1)
    assert len(props["rel"]["relation"]) == 24
    assert incomplete is None
    assert item_requests(fake) == []


def test_people_and_rich_text_at_cap_completed(fake, conn) -> None:
    people = {"id": "ppl", "type": "people", "people": [user(n) for n in range(25)]}
    notes = {"id": "nts", "type": "rich_text", "rich_text": [mention(n) for n in range(25)]}
    fake.put_page(DS, make_page(1, {"Team": people, "Notes": notes}))
    fake.put_property_items(
        page_id(1), "ppl",
        [{"object": "property_item", "id": "ppl", "type": "people", "people": user(n)}
         for n in range(31)],
    )
    fake.put_property_items(
        page_id(1), "nts",
        [{"object": "property_item", "id": "nts", "type": "rich_text", "rich_text": mention(n)}
         for n in range(27)],
    )

    run_full(fake, conn)

    props, incomplete, _ = stored(conn, 1)
    assert props["ppl"]["people"] == [user(n) for n in range(31)]
    assert props["nts"]["rich_text"] == [mention(n) for n in range(27)]
    assert incomplete is None


def test_title_at_cap_completed(fake, conn) -> None:
    """A title cut at 25 mentions is read whole, as a rich_text is."""
    title = {"id": "title", "type": "title", "title": [mention(n) for n in range(25)]}
    fake.put_page(DS, make_page(1, {"Name": title}))
    fake.put_property_items(
        page_id(1), "title",
        [{"object": "property_item", "id": "title", "type": "title", "title": mention(n)}
         for n in range(27)],
    )

    run_full(fake, conn)

    props, incomplete, _ = stored(conn, 1)
    assert props["title"]["title"] == [mention(n) for n in range(27)]
    assert incomplete is None
    assert item_requests(fake) == [f"/v1/pages/{page_id(1)}/properties/title"]


def test_failed_completion_marks_incomplete(fake, conn) -> None:
    fake.put_page(DS, make_page(1, {
        "Sub-loans": relation_prop("rel", 25, has_more=True),
        "Blocked by": relation_prop("blk", 25, has_more=True),
    }))
    fake.put_page(DS, make_page(2, {}))
    fake.put_property_items(page_id(1), "rel", relation_items("rel", 60))
    fake.put_property_items(page_id(1), "blk", relation_items("blk", 30))
    fake.fail(r"/properties/rel$", 500, times=4)

    run_full(fake, conn)

    props, incomplete, _ = stored(conn, 1)
    assert incomplete == {"rel": {"known": 25}}
    # The field that failed keeps the slice; the other one is completed anyway.
    assert len(props["rel"]["relation"]) == 25
    assert len(props["blk"]["relation"]) == 30
    assert props["pts"]["number"] == 1
    assert stored(conn, 2)[1] is None
    assert last_run(conn)["ok"] == 1


def test_version_from_query_form(fake, conn) -> None:
    page = make_page(1, {"Sub-loans": relation_prop("rel", 25, has_more=True)})
    fake.put_page(DS, page)
    fake.put_property_items(page_id(1), "rel", relation_items("rel", 60))

    run_full(fake, conn)

    props, _, version = stored(conn, 1)
    assert len(props["rel"]["relation"]) == 60
    assert version == page_version(strip_volatile(by_id(page["properties"])))
    assert version != page_version(props)


def test_completion_stops_at_the_request_limit(fake, conn) -> None:
    # A list longer than `limit` pages of property items is left as the slice.
    fake.put_page(DS, make_page(1, {"Sub-loans": relation_prop("rel", 25, has_more=True)}))
    fake.put_property_items(page_id(1), "rel", relation_items("rel", 250))
    client = client_for(fake)
    page = client.get_page(page_id(1))

    props, incomplete = relations.complete(client, page, limit=2)

    assert incomplete == {"rel": {"known": 25, "limit": 2}}  # cut by the limit alone
    assert len(props["rel"]["relation"]) == 25
    assert len(item_requests(fake)) == 2


def test_item_answer_without_results_marks_incomplete(fake, conn) -> None:
    # An answer with no results list is not an empty field: the slice stays.
    fake.put_page(DS, make_page(1, {"Sub-loans": relation_prop("rel", 25, has_more=True)}))
    fake.put_property_items(page_id(1), "rel", relation_items("rel", 60))
    fake.drop_item_results()

    run_full(fake, conn)

    props, incomplete, _ = stored(conn, 1)
    assert incomplete == {"rel": {"known": 25}}
    assert [x["id"] for x in props["rel"]["relation"]] == [target_id(n) for n in range(25)]


def test_a_cut_that_hid_nothing_is_taken_off_by_the_next_full_pass(fake, conn) -> None:
    """The people were 25 and no more: read whole, the value is the one held, and only
    the mark of the cut tells the rows apart."""
    people = [user(n) for n in range(25)]
    fake.put_page(DS, make_page(1, {"Team": {"id": "ppl", "type": "people", "people": people}}))
    fake.put_property_items(
        page_id(1), "ppl",
        [{"object": "property_item", "id": "ppl", "type": "people", "people": one}
         for one in people],
    )
    fake.fail(r"/properties/", 404, times=1, code="object_not_found")
    run_full(fake, conn)
    props, incomplete, version = stored(conn, 1)
    assert incomplete == {"ppl": {"known": 25}}

    passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, "2026-10-18T07:00:00.000Z")

    assert stored(conn, 1) == (props, None, version)


def test_rate_limited_field_leaves_the_rest_of_the_page_unread(fake, conn) -> None:
    # Notion asked to slow down: the page's other cut fields wait for the next pass.
    fake.put_page(DS, make_page(1, {
        "Sub-loans": relation_prop("rel", 25, has_more=True),
        "Blocked by": relation_prop("blk", 25, has_more=True),
        "Team": {"id": "ppl", "type": "people", "people": [user(n) for n in range(25)]},
    }))
    fake.put_property_items(page_id(1), "rel", relation_items("rel", 60))
    fake.put_property_items(page_id(1), "blk", relation_items("blk", 30))
    fake.put_property_items(
        page_id(1), "ppl",
        [{"object": "property_item", "id": "ppl", "type": "people", "people": user(n)}
         for n in range(31)],
    )
    fake.fail(r"/properties/rel$", 429, times=3, retry_after="0")

    run_full(fake, conn)

    props, incomplete, _ = stored(conn, 1)
    assert incomplete == {"rel": {"known": 25}, "blk": {"known": 25}, "ppl": {"known": 25}}
    assert len(props["blk"]["relation"]) == 25
    assert len(props["ppl"]["people"]) == 25
    # Only the three attempts on the first field; no request for the other two.
    assert all("/properties/rel" in path for path in item_requests(fake))
    assert len(item_requests(fake)) == 3
