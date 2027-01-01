"""The other side of a relation.

An edit of a relation on page A does not move B's `last_edited_time`, so an
incremental pass never lists B. A pass that writes A with a changed relation
reads every B of the difference (added and removed ids) by id in the same pass
and writes it; a B Notion serves as trashed, archived, missing or forbidden is
left as it is, and a failing B never fails the pass of A. Notion is the fake on
127.0.0.1 and the database a fresh file per test. Every id and value is invented.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading

import pytest
from db_fixtures import host_settings, page_id
from fake_notion import FakeNotion, database_of
from support import NOTION_VERSION, client_for

from trove.flatten import strip_volatile
from trove.notion import (
    NotionClient,
    NotionHTTPError,
    NotionUnavailable,
    RateLimited,
    Stopped,
)
from trove.settings import Settings, Source, SyncSettings
from trove.sync import passes, relations, write
from trove.sync.pages import by_id
from trove.version import page_version

DS = "00000000-0000-4000-8000-0000000000d1"
DS_OTHER = "00000000-0000-4000-8000-0000000000d2"
REL = "rel"
BACK = "back"

T0 = "2026-10-17T07:00:00.000Z"
T1 = "2026-10-17T07:01:00.000Z"
OLD_EDIT = "2026-10-16T10:00:00.000Z"
NEW_EDIT = "2026-10-17T07:00:30.000Z"
B_EDIT = "2026-10-17T07:00:40.000Z"
PRESET_GONE = "2026-10-16T12:00:00.000Z"

LOANS = Source(name="loans", data_source_id=DS)
OTHER = Source(name="other", data_source_id=DS_OTHER)
SETTINGS = host_settings(
    LOANS,
    OTHER,
    sync=SyncSettings(overlap_s=120),
)

TITLE = {"id": "title", "name": "Name", "type": "title", "title": {}}
LOANS_SCHEMA = {
    "Name": TITLE,
    "Rel": {"id": REL, "name": "Rel", "type": "relation",
            "relation": {"data_source_id": DS_OTHER, "type": "dual_property",
                         "dual_property": {"synced_property_id": BACK,
                                           "synced_property_name": "Back"}}},
}
OTHER_SCHEMA = {
    "Name": TITLE,
    "Back": {"id": BACK, "name": "Back", "type": "relation",
             "relation": {"data_source_id": DS, "type": "dual_property",
                          "dual_property": {"synced_property_id": REL,
                                            "synced_property_name": "Rel"}}},
}


def b_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{500_000 + n:012d}"


def title(text: str) -> dict:
    return {"id": "title", "type": "title",
            "title": [{"type": "text", "text": {"content": text, "link": None},
                       "annotations": {}, "plain_text": text}]}


def relation(pid: str, ids: list[str]) -> dict:
    return {"id": pid, "type": "relation",
            "relation": [{"id": i} for i in ids], "has_more": False}


def a_page(n: int, targets: list[str], edited: str = OLD_EDIT) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": edited,
        "properties": {"Name": title(f"A {n}"), "Rel": relation(REL, targets)},
    }


def b_page(n: int, back: list[str], edited: str = OLD_EDIT) -> dict:
    return {
        "id": b_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": edited,
        "properties": {"Name": title(f"B {n}"), "Back": relation(BACK, back)},
    }


@pytest.fixture
def fake():
    with FakeNotion() as fake:
        fake.add_source(DS, {"title": [], "properties": dict(LOANS_SCHEMA)})
        fake.add_source(DS_OTHER, {"title": [], "properties": dict(OTHER_SCHEMA)})
        yield fake


def baseline(fake: FakeNotion, conn, client: NotionClient) -> None:
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    passes.full_pass(conn, client, SETTINGS, OTHER, T0)


def page_gets(fake: FakeNotion, mark: int = 0) -> list[str]:
    """The ids of the pages read one by one, in request order."""
    return [path.rsplit("/", 1)[1] for method, path, *_ in fake.requests[mark:]
            if method == "GET" and path.startswith("/v1/pages/") and "/properties/" not in path]


def row(conn, pid: str) -> dict:
    return dict(conn.execute("SELECT * FROM pages WHERE id=?", (pid,)).fetchone())


def back_ids(conn, pid: str) -> list[str]:
    props = json.loads(row(conn, pid)["props_json"])
    return [x["id"] for x in props[BACK]["relation"]]


def last_run(conn) -> dict:
    return dict(conn.execute(
        "SELECT * FROM sync_runs WHERE kind='incremental' ORDER BY id DESC"
    ).fetchone())


def test_relation_change_rereads_added_and_removed(fake, conn) -> None:
    fake.put_page(DS, a_page(1, [b_id(1), b_id(2)]))
    for n, back in ((1, [page_id(1)]), (2, [page_id(1)]), (3, [])):
        fake.put_page(DS_OTHER, b_page(n, back))
    client = client_for(fake)
    baseline(fake, conn, client)

    # A drops B1 and takes B3; Notion moves the other side, not its edit time.
    fake.put_page(DS, a_page(1, [b_id(2), b_id(3)], edited=NEW_EDIT))
    fake.put_page(DS_OTHER, b_page(1, []))
    fake.put_page(DS_OTHER, b_page(3, [page_id(1)], edited=B_EDIT))
    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert sorted(page_gets(fake, mark)) == [b_id(1), b_id(3)]
    assert back_ids(conn, b_id(1)) == []
    assert back_ids(conn, b_id(3)) == [page_id(1)]
    assert row(conn, b_id(3))["last_edited_time"] == B_EDIT
    assert row(conn, b_id(3))["synced_at"] == T1
    assert (counters.rel_seen, counters.rel_reread, counters.rel_moved,
            counters.rel_deferred) == (1, 2, 1, 0)
    run = last_run(conn)
    assert (run["rel_seen"], run["rel_reread"], run["rel_moved"],
            run["rel_deferred"]) == (1, 2, 1, 0)


@pytest.mark.parametrize(("cut", "read"), [
    (json.dumps({REL: "cut"}), [b_id(1)]),
    ('{"rel": "cu', [b_id(1), b_id(3)]),
], ids=["held cut", "cannot be read"])
def test_an_id_new_against_a_list_held_cut_is_not_read_as_joined(
    fake, conn, cut: str, read: list[str]
) -> None:
    """It may have stood in the rest that was not read. Where the row does not say which lists
    were cut, it is read: one read too many leaves nothing stale."""
    fake.put_page(DS, a_page(1, [b_id(1), b_id(2)]))
    for n, back in ((1, [page_id(1)]), (2, [page_id(1)]), (3, [page_id(1)])):
        fake.put_page(DS_OTHER, b_page(n, back))
    client = client_for(fake)
    baseline(fake, conn, client)
    conn.execute("UPDATE pages SET incomplete_json = ? WHERE id = ?", (cut, page_id(1)))
    fake.put_page(DS, a_page(1, [b_id(2), b_id(3)], edited=NEW_EDIT))
    mark = len(fake.requests)

    passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert sorted(page_gets(fake, mark)) == read


def other_is_a_wiki(fake: FakeNotion) -> None:
    """B1 is a row of the wiki, B2 a page under it: Notion names the parent of neither
    by the data source."""
    fake.put_page(DS_OTHER, b_page(1, []))
    fake.make_wiki(DS_OTHER)
    fake.put_loose_page(b_page(2, []), {"type": "page_id", "page_id": b_id(1)})


def turned(fake: FakeNotion, n: int) -> None:
    """Notion moves the other side in B, and nothing else of it."""
    fake.page(b_id(n))["properties"]["Back"]["relation"] = [{"id": page_id(1)}]


def test_the_other_side_in_a_wiki_is_read_in_the_same_pass(fake, conn) -> None:
    fake.put_page(DS, a_page(1, []))
    other_is_a_wiki(fake)
    client = client_for(fake)
    baseline(fake, conn, client)
    assert back_ids(conn, b_id(1)) == back_ids(conn, b_id(2)) == []

    fake.put_page(DS, a_page(1, [b_id(1), b_id(2)], edited=NEW_EDIT))
    turned(fake, 1)
    turned(fake, 2)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert back_ids(conn, b_id(1)) == [page_id(1)]
    assert back_ids(conn, b_id(2)) == [page_id(1)]
    assert {row(conn, b_id(n))["data_source_id"] for n in (1, 2)} == {DS_OTHER}
    assert (counters.rel_reread, counters.rel_deferred) == (2, 0)


@pytest.mark.parametrize("parent", [
    {"type": "page_id", "page_id": page_id(900)},
    {"type": "database_id", "database_id": page_id(901)},
    {"type": "workspace", "workspace": True},
], ids=["another page", "another database", "the workspace"])
def test_a_page_of_a_wiki_moved_since_waits_for_the_full_pass(fake, conn, parent) -> None:
    fake.put_page(DS, a_page(1, []))
    other_is_a_wiki(fake)
    client = client_for(fake)
    baseline(fake, conn, client)
    before = row(conn, b_id(2))

    fake.put_page(DS, a_page(1, [b_id(2)], edited=NEW_EDIT))
    turned(fake, 2)
    fake.page(b_id(2))["parent"] = parent
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert row(conn, b_id(2)) == before
    assert (counters.rel_reread, counters.rel_deferred) == (0, 1)


def test_a_page_of_a_wiki_marked_gone_is_not_brought_back_by_a_relation(fake, conn) -> None:
    """The row it is under went from the wiki, and the page with it: its parent is the same."""
    fake.put_page(DS, a_page(1, []))
    other_is_a_wiki(fake)
    client = client_for(fake)
    baseline(fake, conn, client)
    conn.execute("UPDATE pages SET gone_at=? WHERE id=?", (PRESET_GONE, b_id(2)))
    before = row(conn, b_id(2))

    fake.put_page(DS, a_page(1, [b_id(2)], edited=NEW_EDIT))
    turned(fake, 2)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert row(conn, b_id(2)) == before
    assert (counters.rel_reread, counters.rel_deferred) == (0, 1)


@pytest.mark.parametrize(
    "how", ["database in the trash", "is_archived", "archived", "404", "403"])
def test_trashed_b_not_upserted_gone_untouched(fake, conn, how) -> None:
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_OTHER, b_page(1, []))
    fake.put_page(DS_OTHER, b_page(2, []))
    client = client_for(fake)
    baseline(fake, conn, client)
    # B2 was already marked gone by an earlier full pass: it stays so.
    conn.execute("UPDATE pages SET gone_at=? WHERE id=?", (PRESET_GONE, b_id(2)))
    before = {b: row(conn, b) for b in (b_id(1), b_id(2))}

    fake.put_page(DS, a_page(1, [b_id(1), b_id(2)], edited=NEW_EDIT))
    for n in (1, 2):
        fake.put_page(DS_OTHER, b_page(n, [page_id(1)], edited=B_EDIT))
        if how == "404":
            # In the relation as A was read, and not found by its id after.
            fake.fail(rf"/pages/{b_id(n)}$", 404, times=1, code="object_not_found")
        elif how == "403":
            fake.fail(rf"/pages/{b_id(n)}$", 403, times=1, code="restricted_resource")
        elif how == "database in the trash":
            # A page in the trash itself is not in the relation at all; one of these is. The
            # fake tells it of a row of a wiki alone.
            fake.make_wiki(DS_OTHER)
            fake.database(database_of(DS_OTHER))["in_trash"] = True
        else:
            fake.flag(b_id(n), how)
    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert sorted(page_gets(fake, mark)) == [b_id(1), b_id(2)]
    assert row(conn, b_id(1)) == before[b_id(1)]
    assert row(conn, b_id(2)) == before[b_id(2)]
    assert row(conn, b_id(1))["gone_at"] is None
    assert row(conn, b_id(2))["gone_at"] == PRESET_GONE
    assert counters.rel_deferred == 2 and counters.rel_reread == 0
    assert last_run(conn)["rel_deferred"] == 2


def filler(n: int) -> dict:
    """A loan edited in the pass's span that relates to nothing."""
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": "2026-10-17T07:00:35.000Z",
        "properties": {"Name": title(f"F {n}"), "Rel": relation(REL, [])},
    }


def test_b_read_after_a_is_skipped(fake, conn) -> None:
    # B is a loan too. A comes in the first response of the listing, B in the
    # second, sent after A's response: B was read with the new relation.
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS, a_page(2, []))
    client = client_for(fake)
    baseline(fake, conn, client)

    fake.put_page(DS, a_page(1, [page_id(2)], edited="2026-10-17T07:00:20.000Z"))
    for n in range(10, 109):  # 99 fillers: A and they fill the first 100
        fake.put_page(DS, filler(n))
    fake.put_page(DS, a_page(2, [], edited="2026-10-17T07:00:50.000Z"))
    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert page_gets(fake, mark) == []
    assert counters.rel_seen == 1 and counters.rel_reread == 0
    assert counters.rel_deferred == 0


def test_b_read_before_a_is_reread(fake, conn) -> None:
    # B comes in the first response, A in the second: B was read with the old
    # relation, so it is read again by id.
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS, a_page(2, []))
    client = client_for(fake)
    baseline(fake, conn, client)

    fake.put_page(DS, a_page(2, [], edited="2026-10-17T07:00:20.000Z"))
    for n in range(10, 109):
        fake.put_page(DS, filler(n))
    fake.put_page(DS, a_page(1, [page_id(2)], edited="2026-10-17T07:00:50.000Z"))
    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert page_gets(fake, mark) == [page_id(2)]
    assert counters.rel_seen == 1 and counters.rel_reread == 1


def test_b_read_between_two_as_is_reread(fake, conn) -> None:
    # A1 in the first response, B in the second, A2 in the third: B was read
    # after A1 but before A2, so it is read again for A2's change.
    for n in (1, 2, 3):
        fake.put_page(DS, a_page(n, []))
    client = client_for(fake)
    baseline(fake, conn, client)

    fake.put_page(DS, a_page(1, [page_id(2)], edited="2026-10-17T07:00:10.000Z"))
    for n in range(10, 109):
        fake.put_page(DS, {**filler(n), "last_edited_time": "2026-10-17T07:00:20.000Z"})
    fake.put_page(DS, a_page(2, [], edited="2026-10-17T07:00:30.000Z"))
    for n in range(200, 299):
        fake.put_page(DS, {**filler(n), "last_edited_time": "2026-10-17T07:00:40.000Z"})
    fake.put_page(DS, a_page(3, [page_id(2)], edited="2026-10-17T07:00:50.000Z"))
    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert page_gets(fake, mark) == [page_id(2)]
    assert counters.rel_seen == 2 and counters.rel_reread == 1


def test_diff_of_cut_field_takes_known_part() -> None:
    old = {REL: relation(REL, [b_id(1), b_id(2)])}
    new = {REL: relation(REL, [b_id(2), b_id(3)])}
    schema = {"properties": LOANS_SCHEMA}

    assert relations.diff(old, new, schema, None) == {b_id(1), b_id(3)}
    # New list cut: B1 may be in its unread rest; B3 surely joined.
    assert relations.diff(old, new, schema, {REL: {"known": 2}}) == {b_id(3)}
    # Old list cut: B3 may have been in its unread rest; B1 surely left.
    assert relations.diff(old, new, schema, None, {REL: {"known": 2}}) == {b_id(1)}
    assert relations.diff(None, new, schema, None) == set()


def test_reread_limit_defers_rest(fake, conn) -> None:
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS, a_page(2, []))
    for n in range(30):
        fake.put_page(DS_OTHER, b_page(n, []))
    client = client_for(fake)
    baseline(fake, conn, client)

    fake.put_page(DS, a_page(1, [b_id(n) for n in range(15)], edited=NEW_EDIT))
    fake.put_page(DS, a_page(2, [b_id(n) for n in range(15, 30)], edited=NEW_EDIT))
    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert len(page_gets(fake, mark)) == 25
    assert counters.rel_seen == 2
    assert counters.rel_reread == 25 and counters.rel_deferred == 5
    assert last_run(conn)["rel_deferred"] == 5


def test_b_error_does_not_fail_a(fake, conn) -> None:
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_OTHER, b_page(1, []))
    fake.put_page(DS_OTHER, b_page(2, []))
    client = client_for(fake)
    baseline(fake, conn, client)

    fake.put_page(DS, a_page(1, [b_id(1), b_id(2)], edited=NEW_EDIT))
    fake.put_page(DS_OTHER, b_page(2, [page_id(1)], edited=B_EDIT))
    fake.fail(rf"/pages/{b_id(1)}$", 500, times=4)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    state = conn.execute(
        "SELECT success_at, attempt_error FROM sync_state WHERE collection='loans'"
    ).fetchone()
    assert state["success_at"] == T1 and state["attempt_error"] is None
    assert last_run(conn)["ok"] == 1
    assert counters.rel_deferred == 1 and counters.rel_reread == 1
    assert back_ids(conn, b_id(2)) == [page_id(1)]
    assert back_ids(conn, b_id(1)) == []


def test_b_with_no_edit_time_is_refused_not_written(fake, conn) -> None:
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_OTHER, b_page(1, []))
    fake.put_page(DS_OTHER, b_page(2, []))
    client = client_for(fake)
    baseline(fake, conn, client)
    before = row(conn, b_id(1))

    fake.put_page(DS, a_page(1, [b_id(1), b_id(2)], edited=NEW_EDIT))
    fake.put_page(DS_OTHER, b_page(1, [page_id(1)], edited="not a time"))
    fake.put_page(DS_OTHER, b_page(2, [page_id(1)], edited=B_EDIT))
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert row(conn, b_id(1)) == before
    assert back_ids(conn, b_id(2)) == [page_id(1)]
    assert (counters.pages_refused, counters.rel_reread, counters.rel_deferred) == (1, 1, 0)
    assert last_run(conn)["ok"] == 1 and last_run(conn)["pages_refused"] == 1


def test_a_b_deferred_by_its_failure_is_logged_with_its_id(fake, conn, caplog) -> None:
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_OTHER, b_page(1, []))
    client = client_for(fake)
    baseline(fake, conn, client)

    fake.put_page(DS, a_page(1, [b_id(1)], edited=NEW_EDIT))
    fake.drop_key(b_id(1), "properties")
    with caplog.at_level(logging.WARNING, logger="trove.sync"):
        counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert counters.rel_deferred == 1
    (record,) = [r for r in caplog.records if b_id(1) in r.getMessage()]
    assert record.levelno == logging.WARNING and record.exc_info is not None


def test_unreadable_b_does_not_fail_a(fake, conn) -> None:
    # B1 comes back by id without its properties: not a Notion error, yet still
    # B's failure alone, deferred like one.
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_OTHER, b_page(1, []))
    fake.put_page(DS_OTHER, b_page(2, []))
    client = client_for(fake)
    baseline(fake, conn, client)
    before = row(conn, b_id(1))

    fake.put_page(DS, a_page(1, [b_id(1), b_id(2)], edited=NEW_EDIT))
    fake.put_page(DS_OTHER, b_page(2, [page_id(1)], edited=B_EDIT))
    fake.drop_key(b_id(1), "properties")
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    state = conn.execute(
        "SELECT success_at, attempt_error FROM sync_state WHERE collection='loans'"
    ).fetchone()
    assert state["success_at"] == T1 and state["attempt_error"] is None
    assert last_run(conn)["ok"] == 1
    assert counters.rel_deferred == 1 and counters.rel_reread == 1
    assert row(conn, b_id(1)) == before
    assert back_ids(conn, b_id(2)) == [page_id(1)]


def store_fillers(fake: FakeNotion) -> None:
    """The fillers of `a_then_fillers`, put before the baseline: a later pass lists
    them as stored, and does not write them."""
    for n in range(10, 109):
        fake.put_page(DS, filler(n))


def a_then_fillers(fake: FakeNotion) -> None:
    """A with a changed relation fills the first response with 99 fillers."""
    fake.put_page(DS, a_page(1, [b_id(1)], edited="2026-10-17T07:00:20.000Z"))
    for n in range(10, 109):
        fake.put_page(DS, filler(n))
    fake.put_page(DS, filler(300))


def test_listing_failure_after_a_still_rereads_b(fake, conn) -> None:
    # The listing fails on its second response, after A was written: A's other
    # side is read all the same, and the pass still fails.
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_OTHER, b_page(1, []))
    client = client_for(fake)
    baseline(fake, conn, client)

    a_then_fillers(fake)
    fake.put_page(DS_OTHER, b_page(1, [page_id(1)], edited=B_EDIT))
    fake.fail(r"/query$", 400, times=1, after=1, code="invalid_request")
    mark = len(fake.requests)
    with pytest.raises(NotionHTTPError):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert page_gets(fake, mark) == [b_id(1)]
    assert back_ids(conn, b_id(1)) == [page_id(1)]
    state = conn.execute(
        "SELECT success_at, attempt_error FROM sync_state WHERE collection='loans'"
    ).fetchone()
    assert state["success_at"] is None and state["attempt_error"] is not None
    run = last_run(conn)
    assert (run["ok"], run["rel_seen"], run["rel_reread"], run["rel_deferred"]) == (0, 1, 1, 0)


def test_listing_rate_limited_after_a_counts_b_deferred(fake, conn) -> None:
    # A 429 that outlasted the retries: no B is asked for under the same limit,
    # and none is lost silently — each counts in rel_deferred.
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_OTHER, b_page(1, []))
    client = client_for(fake)
    baseline(fake, conn, client)

    a_then_fillers(fake)
    fake.fail(r"/query$", 429, times=3, after=1, retry_after="0", code="rate_limited")
    mark = len(fake.requests)
    with pytest.raises(RateLimited):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert page_gets(fake, mark) == []
    run = last_run(conn)
    assert (run["ok"], run["rel_seen"], run["rel_reread"], run["rel_deferred"]) == (0, 1, 0, 1)


class _StopAfterFirstQuery:
    """The client's opener: the stop is set once the first page of the
    listing is answered, as a SIGTERM landing while A is written."""

    def __init__(self, real, stop: threading.Event) -> None:
        self._real, self._stop = real, stop

    def open(self, request, timeout=None):
        response = self._real.open(request, timeout=timeout)
        if request.full_url.endswith("/query"):
            self._stop.set()
        return response


def test_listing_stopped_after_a_asks_for_no_b(fake, conn, monkeypatch) -> None:
    # A stop is no reason to try the other side: every B would only meet it
    # again. Each B still counts in rel_deferred, none lost silently.
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_OTHER, b_page(1, []))
    stop = threading.Event()
    client = NotionClient(
        "t", version=NOTION_VERSION, base_url=fake.base_url, sleep=lambda s: None, stop=stop
    )
    baseline(fake, conn, client)

    a_then_fillers(fake)
    client._opener = _StopAfterFirstQuery(client._opener, stop)  # type: ignore[assignment]
    asked: list[str] = []
    real_get_page = client.get_page

    def get_page(page: str) -> dict:
        asked.append(page)
        return real_get_page(page)

    monkeypatch.setattr(client, "get_page", get_page)
    with pytest.raises(Stopped):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert asked == []
    run = last_run(conn)
    assert (run["ok"], run["rel_seen"], run["rel_reread"], run["rel_deferred"]) == (0, 1, 0, 1)


DS_LOG = "00000000-0000-4000-8000-0000000000d3"
START = "strt"
ENTRIES = Source(name="checkins", data_source_id=DS_LOG, window_field=START, window_days=7)
# 09:01 on 17.10 in +02:00: the window starts at 2026-10-10T00:00+02:00.
WINDOWED = Settings(
    sync=SyncSettings(overlap_s=120, timezone="+02:00"),
    host=SETTINGS.host,
    sources=(LOANS, OTHER, ENTRIES),
)


def log_entry(n: int, start: str, edited: str = OLD_EDIT) -> dict:
    return {
        "id": b_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": edited,
        "properties": {"Name": title(f"L {n}"),
                       "Start": {"id": START, "type": "date",
                                 "date": {"start": start, "end": None, "time_zone": None}}},
    }


def test_b_before_window_is_cut_not_written(fake, conn) -> None:
    # B is an entries row whose Start moved before the window: read by id, it
    # left the window, so its row is cut as the full pass would cut it.
    fake.add_source(DS_LOG, {"title": [], "properties": {
        "Name": TITLE, "Start": {"id": START, "name": "Start", "type": "date", "date": {}}}})
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_LOG, log_entry(1, "2026-10-15"))
    fake.put_page(DS_LOG, log_entry(2, "2026-10-15"))
    client = client_for(fake)
    passes.full_pass(conn, client, WINDOWED, LOANS, T0)
    passes.full_pass(conn, client, WINDOWED, ENTRIES, T0)
    rev = conn.execute("SELECT data_rev FROM sync_state WHERE collection='checkins'").fetchone()[0]

    fake.put_page(DS, a_page(1, [b_id(1), b_id(2)], edited=NEW_EDIT))
    fake.put_page(DS_LOG, log_entry(1, "2026-10-01", edited=B_EDIT))
    fake.put_page(DS_LOG, log_entry(2, "2026-10-16", edited=B_EDIT))
    counters = passes.incremental_pass(conn, client, WINDOWED, LOANS, T1)

    assert conn.execute("SELECT 1 FROM pages WHERE id=?", (b_id(1),)).fetchone() is None
    assert row(conn, b_id(2))["last_edited_time"] == B_EDIT
    assert counters.pages_pruned == 1 and counters.rel_reread == 2
    assert counters.rel_deferred == 0
    assert last_run(conn)["pages_pruned"] == 1
    after = conn.execute("SELECT data_rev FROM sync_state WHERE collection='checkins'").fetchone()[0]
    assert after > rev


def test_b_with_an_unreadable_start_is_written_not_cut(fake, conn) -> None:
    # A Start that cannot be read has no age, as an empty one has: read by
    # id it is not cut, it is written like any other B.
    fake.add_source(DS_LOG, {"title": [], "properties": {
        "Name": TITLE, "Start": {"id": START, "name": "Start", "type": "date", "date": {}}}})
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_LOG, log_entry(1, "2026-10-15"))
    client = client_for(fake)
    passes.full_pass(conn, client, WINDOWED, LOANS, T0)
    passes.full_pass(conn, client, WINDOWED, ENTRIES, T0)

    fake.put_page(DS, a_page(1, [b_id(1)], edited=NEW_EDIT))
    fake.put_page(DS_LOG, log_entry(1, "not a date", edited=B_EDIT))
    counters = passes.incremental_pass(conn, client, WINDOWED, LOANS, T1)

    assert row(conn, b_id(1))["last_edited_time"] == B_EDIT
    assert (counters.pages_pruned, counters.rel_reread, counters.rel_deferred) == (0, 1, 0)


def test_b_before_window_without_edit_time_is_kept(fake, conn) -> None:
    # B's answer lacks last_edited_time: it is refused whole, not cut.
    fake.add_source(DS_LOG, {"title": [], "properties": {
        "Name": TITLE, "Start": {"id": START, "name": "Start", "type": "date", "date": {}}}})
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_LOG, log_entry(1, "2026-10-15"))
    client = client_for(fake)
    passes.full_pass(conn, client, WINDOWED, LOANS, T0)
    passes.full_pass(conn, client, WINDOWED, ENTRIES, T0)
    before = row(conn, b_id(1))

    fake.put_page(DS, a_page(1, [b_id(1)], edited=NEW_EDIT))
    fake.put_page(DS_LOG, log_entry(1, "2026-10-01", edited=B_EDIT))
    fake.drop_key(b_id(1), "last_edited_time")
    counters = passes.incremental_pass(conn, client, WINDOWED, LOANS, T1)

    assert row(conn, b_id(1)) == before
    assert (counters.pages_pruned, counters.rel_reread, counters.rel_deferred) == (0, 0, 0)
    assert counters.pages_refused == 1


def test_b_put_back_into_the_window_while_it_is_read_is_not_cut(fake, conn, monkeypatch) -> None:
    """Read by id before the window, then given a date in it through the daemon, which
    writes the row: the answer that would cut it is older than the row."""
    fake.add_source(DS_LOG, {"title": [], "properties": {
        "Name": TITLE, "Start": {"id": START, "name": "Start", "type": "date", "date": {}}}})
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_LOG, log_entry(1, "2026-10-15"))
    client, daemon = client_for(fake), client_for(fake)
    passes.full_pass(conn, client, WINDOWED, LOANS, T0)
    passes.full_pass(conn, client, WINDOWED, ENTRIES, T0)
    fake.put_page(DS, a_page(1, [b_id(1)], edited=NEW_EDIT))
    fake.put_page(DS_LOG, log_entry(1, "2026-10-01", edited=B_EDIT))
    read = client.get_page

    def put_back(page: str) -> dict:
        found = read(page)
        fake.put_page(DS_LOG, log_entry(1, "2026-10-16", edited=B_EDIT))
        passes.write_through(conn, daemon, WINDOWED, ENTRIES, {}, daemon.get_page(page),
                             daemon.received_at(), None)
        return found

    monkeypatch.setattr(client, "get_page", put_back)
    counters = passes.incremental_pass(conn, client, WINDOWED, LOANS, T1)

    assert '"2026-10-16"' in row(conn, b_id(1))["props_json"]
    assert counters.pages_pruned == 0


T2 = "2026-10-17T07:02:00.000Z"
T3 = "2026-10-17T07:03:00.000Z"


def fail_after_a(how: str, fake: FakeNotion, client: NotionClient, monkeypatch) -> type:
    """The pass that writes A fails before A's other side is read, as `how` says:
    the database fails writing the second answer, the listing is rate limited, or
    the sync is stopped; the exception the pass raises."""
    if how == "database":
        real = write.upsert_pages

        def failing(conn, source, rows, *args, **kwargs):
            if any(r.page["id"] == page_id(300) for r in rows):
                raise sqlite3.OperationalError("disk I/O error")
            return real(conn, source, rows, *args, **kwargs)

        monkeypatch.setattr(write, "upsert_pages", failing)
        return sqlite3.OperationalError
    if how == "rate_limited":
        fake.fail(r"/query$", 429, times=3, after=1, retry_after="0", code="rate_limited")
        return RateLimited
    stop = threading.Event()
    client._stop = stop
    client._opener = _StopAfterFirstQuery(client._opener, stop)  # type: ignore[assignment]
    return Stopped


@pytest.mark.parametrize("how", ["database", "rate_limited", "stopped"])
def test_a_written_by_a_failed_pass_has_its_other_side_read_by_the_next(
    fake, conn, monkeypatch, how
) -> None:
    # A, written before its pass failed, is listed again by the next pass as it is
    # stored: no difference to show, yet its other side was never read. The next
    # pass reads every B that points at A or that A points at, added or removed.
    fake.put_page(DS, a_page(1, [b_id(2)]))
    fake.put_page(DS_OTHER, b_page(1, []))
    fake.put_page(DS_OTHER, b_page(2, [page_id(1)]))
    store_fillers(fake)
    client = client_for(fake)
    baseline(fake, conn, client)

    a_then_fillers(fake)  # A drops B2 and takes B1
    fake.put_page(DS_OTHER, b_page(1, [page_id(1)], edited=B_EDIT))
    fake.put_page(DS_OTHER, b_page(2, []))
    failing = client_for(fake)
    raised = fail_after_a(how, fake, failing, monkeypatch)
    mark = len(fake.requests)
    with pytest.raises(raised):
        passes.incremental_pass(conn, failing, SETTINGS, LOANS, T1)
    assert page_gets(fake, mark) == []
    assert back_ids(conn, b_id(1)) == [] and back_ids(conn, b_id(2)) == [page_id(1)]
    monkeypatch.undo()

    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T2)

    assert sorted(page_gets(fake, mark)) == [b_id(1), b_id(2)]
    assert back_ids(conn, b_id(1)) == [page_id(1)] and back_ids(conn, b_id(2)) == []
    assert (counters.rel_reread, counters.rel_deferred) == (2, 0)

    # Once a pass has ended well, A is a repeat again: no B is asked for, and
    # the state stays as it is.
    before = {b: row(conn, b)["props_json"] for b in (b_id(1), b_id(2))}
    mark = len(fake.requests)
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T3)
    assert page_gets(fake, mark) == []
    assert {b: row(conn, b)["props_json"] for b in (b_id(1), b_id(2))} == before


def test_a_written_by_a_pass_that_ended_well_is_a_repeat(fake, conn) -> None:
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_OTHER, b_page(1, []))
    client = client_for(fake)
    baseline(fake, conn, client)
    a_then_fillers(fake)
    fake.put_page(DS_OTHER, b_page(1, [page_id(1)], edited=B_EDIT))
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T2)

    assert page_gets(fake, mark) == []
    assert (counters.rel_seen, counters.rel_reread) == (0, 0)


def test_failed_pass_other_sides_past_the_limit_wait_for_the_full_pass(
    fake, conn, monkeypatch
) -> None:
    fake.put_page(DS, a_page(1, []))
    for n in (1, 2, 3):
        fake.put_page(DS_OTHER, b_page(n, []))
    store_fillers(fake)
    client = client_for(fake)
    baseline(fake, conn, client)
    fake.put_page(DS, a_page(1, [b_id(1), b_id(2), b_id(3)], edited=NEW_EDIT))
    fake.put_page(DS, filler(300))
    fail_after_a("database", fake, client, monkeypatch)
    with pytest.raises(sqlite3.OperationalError):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)
    monkeypatch.undo()

    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, limited(2), LOANS, T2)

    assert len(page_gets(fake, mark)) == 2
    assert (counters.rel_reread, counters.rel_deferred) == (2, 1)


def limited(n: int) -> Settings:
    return Settings(sync=SyncSettings(overlap_s=120, reverse_reread_max=n),
                    host=SETTINGS.host, sources=SETTINGS.sources)


def test_a_failed_pass_of_repeats_alone_marks_nothing(fake, conn) -> None:
    # Every page the failed pass listed was stored as listed: nothing was written,
    # so the next pass asks for no B.
    a_then_fillers(fake)
    fake.put_page(DS_OTHER, b_page(1, [page_id(1)]))
    client = client_for(fake)
    baseline(fake, conn, client)
    fake.fail(r"/query$", 429, times=3, after=1, retry_after="0", code="rate_limited")
    with pytest.raises(RateLimited):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    mark = len(fake.requests)
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T2)

    assert page_gets(fake, mark) == []


def test_the_bs_of_this_passs_own_changes_come_before_those_of_a_failed_pass(
    fake, conn, monkeypatch
) -> None:
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS, a_page(2, []))
    fake.put_page(DS_OTHER, b_page(1, []))
    fake.put_page(DS_OTHER, b_page(9, []))
    store_fillers(fake)
    client = client_for(fake)
    baseline(fake, conn, client)
    a_then_fillers(fake)  # A1 takes B1
    fail_after_a("database", fake, client, monkeypatch)
    with pytest.raises(sqlite3.OperationalError):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)
    monkeypatch.undo()

    fake.put_page(DS, a_page(2, [b_id(9)], edited="2026-10-17T07:01:30.000Z"))
    fake.put_page(DS_OTHER, b_page(9, [page_id(2)]))
    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, limited(1), LOANS, T2)

    assert page_gets(fake, mark) == [b_id(9)]
    assert back_ids(conn, b_id(9)) == [page_id(2)]
    assert counters.rel_deferred == 1


def test_pages_of_a_failed_pass_past_the_limit_wait_for_the_full_pass(
    fake, conn, monkeypatch
) -> None:
    # Each page of a failed pass costs a look through the database for the pages
    # pointing at it: at most `reverse_reread_max` are taken a pass, each one
    # past it counts deferred, and its Bs are not looked for.
    for n in (1, 2, 3):
        fake.put_page(DS, a_page(n, []))
    for n in range(1, 7):
        fake.put_page(DS_OTHER, b_page(n, []))
    for n in range(10, 107):
        fake.put_page(DS, filler(n))
    client = client_for(fake)
    baseline(fake, conn, client)
    for n in (1, 2, 3):
        fake.put_page(DS, a_page(n, [b_id(2 * n - 1), b_id(2 * n)], edited=NEW_EDIT))
    fake.put_page(DS, filler(300))
    fail_after_a("database", fake, client, monkeypatch)
    with pytest.raises(sqlite3.OperationalError):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)
    monkeypatch.undo()

    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, limited(1), LOANS, T2)

    assert len(page_gets(fake, mark)) == 1
    # One B of the page taken waits, and so do the two pages past the limit.
    assert counters.rel_deferred == 1 + 2


def test_b_not_stored_is_not_read(fake, conn) -> None:
    # Notion has B, the database does not (out of the window, out of the
    # collections): nothing to bring in line, so B is not asked for at all.
    fake.put_page(DS, a_page(1, []))
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)

    fake.put_page(DS_OTHER, b_page(1, [page_id(1)]))
    fake.put_page(DS, a_page(1, [b_id(1)], edited=NEW_EDIT))
    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert page_gets(fake, mark) == []
    assert conn.execute("SELECT 1 FROM pages WHERE id=?", (b_id(1),)).fetchone() is None
    assert counters.rel_seen == 1
    assert (counters.rel_reread, counters.rel_deferred) == (0, 0)


def test_rate_limited_b_defers_the_rest(fake, conn) -> None:
    # A 429 that outlasted the retries on the first B: the others would meet
    # the same limit, so none is asked for and all wait.
    fake.put_page(DS, a_page(1, []))
    for n in (1, 2, 3):
        fake.put_page(DS_OTHER, b_page(n, []))
    client = client_for(fake)
    baseline(fake, conn, client)

    fake.put_page(DS, a_page(1, [b_id(1), b_id(2), b_id(3)], edited=NEW_EDIT))
    fake.fail(rf"/pages/{b_id(1)}$", 429, times=3, retry_after="0", code="rate_limited")
    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert set(page_gets(fake, mark)) == {b_id(1)}
    assert (counters.rel_reread, counters.rel_deferred) == (0, 3)
    assert last_run(conn)["ok"] == 1


def test_moved_counts_only_bs_whose_edit_time_moved(fake, conn) -> None:
    fake.put_page(DS, a_page(1, []))
    for n in (1, 2, 3):
        fake.put_page(DS_OTHER, b_page(n, []))
    client = client_for(fake)
    baseline(fake, conn, client)

    fake.put_page(DS, a_page(1, [b_id(1), b_id(2), b_id(3)], edited=NEW_EDIT))
    # Notion moved B2's edit time with its side of the relation; not B1's, B3's.
    fake.put_page(DS_OTHER, b_page(1, [page_id(1)]))
    fake.put_page(DS_OTHER, b_page(2, [page_id(1)], edited=B_EDIT))
    fake.put_page(DS_OTHER, b_page(3, [page_id(1)]))
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert (counters.rel_reread, counters.rel_moved) == (3, 1)
    assert last_run(conn)["rel_moved"] == 1


def test_b_in_the_same_response_as_a_is_reread(fake, conn) -> None:
    # A and B come in one response: nothing says Notion answered B after A's
    # change, so B is read again by id.
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS, a_page(2, []))
    client = client_for(fake)
    baseline(fake, conn, client)

    fake.put_page(DS, a_page(1, [page_id(2)], edited="2026-10-17T07:00:20.000Z"))
    fake.put_page(DS, a_page(2, [], edited="2026-10-17T07:00:50.000Z"))
    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert page_gets(fake, mark) == [page_id(2)]
    assert counters.rel_reread == 1


def test_b_version_is_the_listing_form(fake, conn) -> None:
    # B's Back is cut at 25 in a page answer and completed to 60: its version
    # is taken from the page as Notion sends it, the same a listing gives.
    listed = {
        **b_page(1, []),
        "properties": {"Name": title("B 1"),
                       "Back": {"id": BACK, "type": "relation",
                                "relation": [{"id": page_id(n)} for n in range(100, 125)],
                                "has_more": True}},
    }
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_OTHER, listed)
    fake.put_property_items(b_id(1), BACK, [
        {"object": "property_item", "id": BACK, "type": "relation",
         "relation": {"id": page_id(n)}}
        for n in range(100, 160)
    ])
    client = client_for(fake)
    baseline(fake, conn, client)

    fake.put_page(DS, a_page(1, [b_id(1)], edited=NEW_EDIT))
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert counters.rel_reread == 1
    stored = row(conn, b_id(1))
    assert len(json.loads(stored["props_json"])[BACK]["relation"]) == 60
    assert stored["version"] == page_version(strip_volatile(by_id(listed["properties"])))


def test_one_b_reread_once_per_pass(fake, conn) -> None:
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS, a_page(2, []))
    fake.put_page(DS_OTHER, b_page(1, []))
    client = client_for(fake)
    baseline(fake, conn, client)

    fake.put_page(DS, a_page(1, [b_id(1)], edited=NEW_EDIT))
    fake.put_page(DS, a_page(2, [b_id(1)], edited=NEW_EDIT))
    fake.put_page(DS_OTHER, b_page(1, [page_id(1), page_id(2)]))
    mark = len(fake.requests)
    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert page_gets(fake, mark) == [b_id(1)]
    assert counters.rel_seen == 2 and counters.rel_reread == 1
    assert back_ids(conn, b_id(1)) == [page_id(1), page_id(2)]


def test_listing_unavailable_after_a_counts_b_deferred(fake, conn) -> None:
    # Notion out of reach after A was written: no B is asked for, and none is
    # lost silently — each counts in rel_deferred.
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_OTHER, b_page(1, []))
    client = client_for(fake)
    baseline(fake, conn, client)

    a_then_fillers(fake)
    fake.fail(r"/query$", 503, times=3, after=1, code="service_unavailable")
    mark = len(fake.requests)
    with pytest.raises(NotionUnavailable):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert page_gets(fake, mark) == []
    run = last_run(conn)
    assert (run["ok"], run["rel_seen"], run["rel_reread"], run["rel_deferred"]) == (0, 1, 0, 1)


def test_database_failure_writing_b_is_raised_and_the_pass_is_not_a_success(
    fake, conn, monkeypatch
) -> None:
    # The listing was read whole; the database fails writing the other side.
    # It is not a B that merely gets deferred: it is raised, and the success
    # mark stays where it was.
    fake.put_page(DS, a_page(1, []))
    fake.put_page(DS_OTHER, b_page(1, []))
    client = client_for(fake)
    baseline(fake, conn, client)
    before = conn.execute(
        "SELECT success_at FROM sync_state WHERE collection='loans'"
    ).fetchone()["success_at"]

    fake.put_page(DS, a_page(1, [b_id(1)], edited=NEW_EDIT))
    fake.put_page(DS_OTHER, b_page(1, [page_id(1)], edited=B_EDIT))

    def failing(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(relations, "upsert_pages", failing)
    with pytest.raises(sqlite3.OperationalError):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    state = conn.execute(
        "SELECT success_at, attempt_error FROM sync_state WHERE collection='loans'"
    ).fetchone()
    assert state["success_at"] == before != T1
    assert state["attempt_error"] is not None
    assert last_run(conn)["ok"] == 0
