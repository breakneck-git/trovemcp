"""A data source with more rows than one query of Notion gives (10 000).

The client asks for the rows in the order of `created_time`, and where Notion cut
the answer asks again from the last row on; the rows of the minute the two share
come once. Here Notion is the fake on 127.0.0.1 and its limit a low one. Every id
and value is invented.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fake_notion import FakeNotion
from support import NOTION_VERSION
from test_sync_full import (
    DS,
    SETTINGS,
    SOURCE,
    T0,
    T1,
    client_for,
    gone_count,
    make_page,
    page_gets,
    page_id,
    runs,
    state,
)
from test_sync_window import DS as WINDOW_DS
from test_sync_window import ENTRIES, NOW, START, WINDOW_UTC, make_entry, window_schema
from test_sync_window import SETTINGS as WINDOW_SETTINGS

from trove import db
from trove.notion import NotionClient, NotionHTTPError, NotionIncomplete
from trove.sync import passes

BASE = datetime.fromisoformat("2026-10-01T09:00:00+00:00")
BY_CREATED = [{"timestamp": "created_time", "direction": "ascending"}]


@pytest.fixture(name="fake")
def large_fake():
    with FakeNotion() as fake:
        fake.add_source(DS, {"title": [], "properties": {}})
        yield fake


@pytest.fixture(name="conn")
def large_conn(tmp_path: Path):
    conn = db.open_writer(tmp_path / "trove.db")
    yield conn
    conn.close()


def minute(n: int) -> str:
    """The time `n` minutes after `BASE`, as Notion gives a created_time."""
    return (BASE + timedelta(minutes=n)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def put(fake: FakeNotion, n: int, created: int, **kwargs) -> None:
    fake.put_page(DS, {**make_page(n, **kwargs), "created_time": minute(created)})


def queries(fake: FakeNotion) -> list[dict]:
    return [body for _method, path, body, _h in fake.requests if path.endswith("/query")]


def from_minute(n: int) -> dict:
    return {"timestamp": "created_time", "created_time": {"on_or_after": minute(n)}}


def live(conn) -> set[str]:
    return {row[0] for row in conn.execute("SELECT id FROM pages WHERE gone_at IS NULL")}


def ids(*numbers: range) -> set[str]:
    return {page_id(n) for some in numbers for n in some}


def full(conn, fake, at: str = T0):
    return passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, at)


@pytest.mark.parametrize("per_minute", [1, 7, 60, 149])
def test_every_row_comes_once(fake, conn, per_minute: int) -> None:
    for n in range(1, 1001):
        put(fake, n, n // per_minute)
    fake.limit_results(DS, 150)

    got = [page["id"] for _, page in client_for(fake).iter_query(DS, None)]
    assert len(got) == 1000 and set(got) == ids(range(1, 1001))

    counters = full(conn, fake)
    assert counters.pages_read == 1000 and live(conn) == set(got)
    assert state(conn)["full_success_at"] == T0


def test_a_listing_at_the_limit_costs_no_request_more(fake, conn) -> None:
    for n in range(1, 251):
        put(fake, n, n)
    fake.limit_results(DS, 250)

    full(conn, fake)

    assert queries(fake) == [
        {"page_size": 100, "sorts": BY_CREATED},
        {"page_size": 100, "sorts": BY_CREATED, "start_cursor": "cursor-100"},
        {"page_size": 100, "sorts": BY_CREATED, "start_cursor": "cursor-200"},
    ]


def test_a_listing_one_row_past_the_limit_takes_two_parts(fake, conn) -> None:
    for n in range(1, 252):
        put(fake, n, n)
    fake.limit_results(DS, 250)

    full(conn, fake)

    assert [q.get("filter") for q in queries(fake)] == [None] * 3 + [from_minute(250)]
    assert live(conn) == ids(range(1, 252))


def test_what_changes_between_two_parts(fake, conn) -> None:
    for n in range(1, 501):
        put(fake, n, n)
    fake.limit_results(DS, 100)
    full(conn, fake)
    assert live(conn) == ids(range(1, 501))

    before = len(queries(fake))
    done: list[bool] = []

    def meanwhile() -> None:
        if len(queries(fake)) - before == 3 and not done:
            done.append(True)
            put(fake, 501, 900)
            fake.trash(page_id(10))  # read already: stays until the next full pass
            fake.trash(page_id(450))  # not read yet: found gone by its id

    fake.slow("POST", meanwhile)
    full(conn, fake, T1)

    assert done
    assert live(conn) == ids(range(1, 502)) - {page_id(450)}
    assert page_gets(fake) == [page_id(450)]
    assert state(conn)["full_success_at"] == T1


def test_a_live_row_the_parts_missed_is_not_marked_gone(fake, conn) -> None:
    for n in range(1, 301):
        put(fake, n, n)
    fake.limit_results(DS, 100)
    full(conn, fake)

    fake.hide(page_id(150))
    full(conn, fake, T1)

    assert page_gets(fake) == [page_id(150)]
    assert gone_count(conn) == 0 and state(conn)["full_success_at"] == T1


@pytest.mark.parametrize("before", [0, 100])
def test_a_minute_with_more_rows_than_a_query_gives(fake, conn, before: int) -> None:
    """Notion gives no way to the rest of that minute: the other rows are read, and the
    pass fails for it."""
    for n in range(1, before + 1):
        put(fake, n, n % 5)
    for n in range(101, 301):
        put(fake, n, 5)
    for n in range(301, 601):
        put(fake, n, n)
    fake.limit_results(DS, 150)

    with pytest.raises(NotionIncomplete) as caught:
        full(conn, fake)

    assert str(caught.value) == (
        "Notion returned an incomplete listing: more rows than one query gives were "
        "created in the minute 2026-10-01T09:05:00.000Z")
    assert ids(range(1, before + 1), range(301, 601)) <= live(conn)
    assert len(live(conn)) >= before + 150 + 300
    st = state(conn)
    assert st["full_success_at"] is None and st["attempt_error"] == str(caught.value)
    assert [run["ok"] for run in runs(conn)] == [0]


def test_the_rows_next_to_crowded_minutes_are_read_and_the_first_of_them_named(fake) -> None:
    for n in range(1, 401):
        put(fake, n, 5 if n <= 200 else 7)
    put(fake, 401, 6)
    put(fake, 402, 8)
    fake.limit_results(DS, 150)

    got = []
    with pytest.raises(NotionIncomplete, match=r"2026-10-01T09:05:00\.000Z$"):
        for _, page in client_for(fake).iter_query(DS, None):
            got.append(page["id"])

    assert ids(range(401, 403)) <= set(got) and len(got) == len(set(got)) == 302


def test_a_minute_with_too_many_rows_marks_nothing_gone(fake, conn) -> None:
    for n in range(1, 51):
        put(fake, n, n)
    full(conn, fake)
    for n in range(101, 301):
        put(fake, n, 60)
    fake.delete(page_id(20))
    fake.limit_results(DS, 150)

    with pytest.raises(NotionIncomplete):
        full(conn, fake, T1)

    assert gone_count(conn) == 0 and page_gets(fake) == []
    assert state(conn)["full_success_at"] == T0


def test_a_pass_that_fails_in_the_third_part_is_read_whole_the_next_time(fake, conn) -> None:
    for n in range(1, 501):
        put(fake, n, n)
    fake.limit_results(DS, 100)
    fake.fail(r"/query$", 400, times=1, after=2)

    with pytest.raises(NotionHTTPError):
        full(conn, fake)

    assert live(conn) == ids(range(1, 200))  # two parts, the minute they share once
    st = state(conn)
    assert st["full_success_at"] is None and st["success_at"] is None and st["full_error"]

    full(conn, fake, T1)
    assert live(conn) == ids(range(1, 501)) and state(conn)["full_success_at"] == T1


def test_an_incremental_pass_past_the_limit(fake, conn) -> None:
    for n in range(1, 11):
        put(fake, n, n)
    full(conn, fake)
    for n in range(1, 501):
        put(fake, n, n, edited="2026-10-17T07:10:00.000Z")
    fake.limit_results(DS, 100)
    before = len(queries(fake))

    passes.incremental_pass(conn, client_for(fake), SETTINGS, SOURCE, T1)

    assert live(conn) == ids(range(1, 501)) and state(conn)["success_at"] == T1
    first, second, *_ = (q["filter"] for q in queries(fake)[before:])
    assert first["timestamp"] == "last_edited_time"
    assert second == {"and": [first, from_minute(100)]}


def test_a_windowed_source_past_the_limit(conn) -> None:
    with FakeNotion() as fake:
        fake.add_source(WINDOW_DS, {"title": [], "properties": window_schema()})
        for n in range(1, 301):
            start = None if n % 50 == 0 else "2026-10-01" if n % 3 == 0 else "2026-10-16"
            fake.put_page(WINDOW_DS, {**make_entry(n, start), "created_time": minute(n)})
        fake.limit_results(WINDOW_DS, 100)

        passes.full_pass(conn, client_for(fake), WINDOW_SETTINGS, ENTRIES, NOW)
        asked = [q["filter"] for q in queries(fake)]

    assert live(conn) == ids(range(1, 301)) - {
        page_id(n) for n in range(1, 301) if n % 3 == 0 and n % 50 != 0}
    window = asked[0]
    assert list(window) == ["or"] and window["or"][0]["property"] == START
    assert datetime.fromisoformat(window["or"][0]["date"]["on_or_after"]) == (
        datetime.fromisoformat(WINDOW_UTC))
    assert len(asked) >= 3
    for flt in asked[1:]:
        assert list(flt) == ["and"] and len(flt["and"]) == 2
        assert flt["and"][0] == window and flt["and"][1]["timestamp"] == "created_time"


def test_the_bound_goes_into_an_and_that_is_there(fake) -> None:
    """Notion takes two levels of a compound filter: an `and` inside an `and` would
    make a third over the `or` of a window (an incremental pass of such a source)."""
    for n in range(1, 151):
        put(fake, n, n)
    fake.limit_results(DS, 100)
    parts = [from_minute(1), {"or": [from_minute(2), from_minute(3)]}]

    got = [page["id"] for _, page in client_for(fake).iter_query(DS, {"and": parts})]

    assert set(got) == ids(range(2, 151)) and len(got) == 149
    assert [q["filter"] for q in queries(fake)] == [
        {"and": parts}, {"and": [*parts, from_minute(101)]}]


def test_a_cut_listing_out_of_order_is_an_error_not_a_gap(fake, conn) -> None:
    for n in range(1, 301):
        put(fake, n, n)
    fake.limit_results(DS, 150)
    fake.ignore_sorts(DS)

    with pytest.raises(NotionIncomplete):
        full(conn, fake)

    assert state(conn)["full_success_at"] is None and len(queries(fake)) == 2


# None: the key is not there. The last is a time with no zone.
@pytest.mark.parametrize("created", [None, "0000", "2026-10-01T09:00:00"])
def test_a_cut_listing_with_a_row_of_no_created_time_is_an_error(
    fake, created: str | None
) -> None:
    for n in range(1, 301):
        put(fake, n, n)
    if created is None:
        fake.drop_key(page_id(7), "created_time")
    else:
        fake.page(page_id(7))["created_time"] = created
    fake.limit_results(DS, 150)

    with pytest.raises(NotionIncomplete):
        list(client_for(fake).iter_query(DS, None))
    assert len(queries(fake)) == 2


def test_the_order_of_a_whole_listing_is_not_looked_at(fake) -> None:
    for n in range(1, 151):
        put(fake, n, n)
    fake.page(page_id(7))["created_time"] = "0000"
    fake.ignore_sorts(DS)
    got = [page["id"] for _, page in client_for(fake).iter_query(DS, None)]
    assert set(got) == ids(range(1, 151)) and len(queries(fake)) == 2


def test_a_cut_listing_without_rows_is_an_error_and_ends(fake) -> None:
    put(fake, 1, 1)
    fake.limit_results(DS, 0)
    fake.fail(r"/query$", 400, times=1, after=5)  # going on and on would end here
    with pytest.raises(NotionIncomplete):
        list(client_for(fake).iter_query(DS, None))
    assert len(queries(fake)) == 1


def test_a_bound_notion_does_not_keep_is_an_error_and_ends(fake) -> None:
    """The next query gives the rows of the first again: going on would never end."""

    class Unbounded(NotionClient):
        def query_data_source(self, ds_id, *, filter, **kwargs):
            return super().query_data_source(ds_id, filter=None, **kwargs)

    for n in range(1, 151):
        put(fake, n, n)
    fake.limit_results(DS, 100)
    fake.fail(r"/query$", 400, times=1, after=5)
    client = Unbounded("t", version=NOTION_VERSION, base_url=fake.base_url, sleep=lambda s: None)

    with pytest.raises(NotionIncomplete):
        list(client.iter_query(DS, None))
    assert len(queries(fake)) == 2
