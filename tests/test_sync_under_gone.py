"""A page outside databases met under a page marked gone that cannot be read now.

Whether the page above is in the trash is then not known. The page met is read by id
itself: Notion serves a page under one in the trash in the trash too, so one read live
stands under none and is written. Where that read tells nothing either, the whole list is
read again after `full_interval_s`, not a day later.

Notion is the fake on 127.0.0.1 and the database a fresh file per test. Every id and
value is invented.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from fake_notion import FakeNotion
from support import FakeClock
from test_sync_bodies import DS_B, LOANS
from test_sync_moved import (  # noqa: F401 - fixtures
    WORKSPACE,
    clock_of_all,
    in_source,
    live,
    put,
    started,
    ticks,
    two_databases,
    under,
)

from trove import db
from trove.notion import NotionUnavailable
from trove.sync import passes, write
from trove.sync.runner import Runner

A_DAY = 86400


@pytest.fixture
def top(fake: FakeNotion) -> str:
    return put(fake, 1, WORKSPACE)


@pytest.fixture
def runner(conn: sqlite3.Connection, fake: FakeNotion, clock: FakeClock, top: str) -> Runner:
    """The page above went into a database the sync leaves out, and is marked gone: it is
    no page of ours, but the pages under it are."""
    runner = started(conn, fake, clock, LOANS)
    ticks(runner, clock, 60)
    fake.set_parent(top, in_source(DS_B))
    clock.advance(A_DAY)
    ticks(runner, clock, 30)
    assert top not in live(conn)
    return runner


def minute(clock: FakeClock) -> str:
    """Now, as Notion gives an edit time: to the minute."""
    return db.stamp(clock.now.replace(second=0, microsecond=0))


def reads(fake: FakeNotion, mark: int = 0) -> list[str]:
    """The ids of the pages read by id since `mark`, in order."""
    return [path.split("?")[0].split("/")[3] for method, path, *_ in fake.requests[mark:]
            if method == "GET" and path.startswith("/v1/pages/")]


def fee(conn: sqlite3.Connection, pid: str) -> int:
    row = conn.execute("SELECT props_json FROM pages WHERE id = ?", (pid,)).fetchone()
    return json.loads(row[0])["pts"]["number"]


def sweeps(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT count(*) FROM sync_runs WHERE collection = ? AND kind = 'full'",
                        (db.PAGES,)).fetchone()[0]


@pytest.mark.parametrize("why", ["read well", "5xx once", "403 for good", "gone_check_max = 0"])
def test_a_new_page_under_one_marked_gone_comes_at_once(
    conn, fake, clock, top, runner, why: str
) -> None:
    if why == "gone_check_max = 0":
        runner = started(conn, fake, clock, LOANS, gone_check_max=0)
        ticks(runner, clock, 60)
    if why == "5xx once":
        fake.fail(rf"^/v1/pages/{top}$", 503, times=3)
    if why == "403 for good":
        fake.fail(rf"^/v1/pages/{top}$", 403, times=10**6, code="restricted_resource")
    new = put(fake, 2, under(top), edited=minute(clock))

    ticks(runner, clock, 30)

    assert live(conn) == {new: db.PAGES}


def test_a_new_page_comes_though_the_page_above_is_not_served_for_minutes(
    conn, fake, clock, top, runner
) -> None:
    fake.fail(rf"^/v1/pages/{top}$", 503, times=10**6)
    new = put(fake, 2, under(top), edited=minute(clock))

    ticks(runner, clock, 300)

    assert live(conn) == {new: db.PAGES}


def test_an_edit_of_a_live_page_comes_too_and_one_stored_as_it_came_is_not_read(
    conn, fake, clock, top, runner
) -> None:
    fake.fail(rf"^/v1/pages/{top}$", 403, times=10**6, code="restricted_resource")
    page = put(fake, 2, under(top), edited=minute(clock))
    ticks(runner, clock, 30)
    assert live(conn) == {page: db.PAGES}

    clock.advance(120)
    put(fake, 2, under(top), edited=minute(clock))
    fake.page(page)["properties"]["Fee"]["number"] = 70
    mark = len(fake.requests)
    ticks(runner, clock, 60)

    assert fee(conn, page) == 70
    assert reads(fake, mark).count(page) == 1  # listed in each pass of the overlap


def test_a_new_page_read_in_the_trash_is_not_written(
    conn, fake, clock, top, runner, monkeypatch
) -> None:
    """Search lists it live, as search may for some seconds; read by id it is in the
    trash."""
    fake.fail(rf"^/v1/pages/{top}$", 503, times=10**6)
    new = put(fake, 2, under(top), edited=minute(clock))
    read = runner._client.get_page

    def in_trash(pid: str) -> dict:
        page = read(pid)
        return {**page, "in_trash": True} if pid == new else page

    monkeypatch.setattr(runner._client, "get_page", in_trash)
    ticks(runner, clock, 60)

    assert new in reads(fake)
    assert conn.execute("SELECT 1 FROM pages WHERE id = ?", (new,)).fetchone() is None


@pytest.mark.parametrize("parent", ["a data source", "a page of ours"])
def test_a_new_page_that_moved_since_the_search_goes_by_where_it_was_read(
    conn, fake, clock, top, runner, monkeypatch, parent: str
) -> None:
    fake.fail(rf"^/v1/pages/{top}$", 503, times=10**6)
    new = put(fake, 2, under(top), edited=minute(clock))
    beside = put(fake, 3, WORKSPACE)
    moved = in_source(DS_B) if parent == "a data source" else under(beside)
    read = runner._client.get_page
    monkeypatch.setattr(runner._client, "get_page", lambda pid: (
        {**read(pid), "parent": moved} if pid == new else read(pid)))

    ticks(runner, clock, 15)

    assert (new in live(conn)) is (parent == "a page of ours")


@pytest.mark.parametrize("status", [503, 429, 401])
def test_a_new_page_that_cannot_be_read_either_has_the_list_read_again_soon(
    conn, fake, clock, top, runner, status: int
) -> None:
    clock.advance(900)
    ticks(runner, clock, 30)
    fake.fail(rf"^/v1/pages/{top}$", 503, times=10**6)
    new = put(fake, 2, under(top), edited=minute(clock))
    fake.fail(rf"^/v1/pages/{new}$", status, times=10**6)
    ticks(runner, clock, 300)
    assert new not in live(conn)
    before = sweeps(conn)
    fake.clear_failures()

    clock.advance(900)
    ticks(runner, clock, 30)

    assert sweeps(conn) == before + 1
    assert live(conn) == {new: db.PAGES}


def test_a_new_page_notion_refuses_for_itself_is_said_and_has_no_list_read(
    conn, fake, clock, top, runner, caplog
) -> None:
    """A refusal of it that lasts would have the whole list read every fifteen minutes."""
    fake.fail(rf"^/v1/pages/{top}$", 403, times=10**6, code="restricted_resource")
    new = put(fake, 2, under(top), edited=minute(clock))
    fake.fail(rf"^/v1/pages/{new}$", 403, times=10**6, code="restricted_resource")
    before = sweeps(conn)

    with caplog.at_level(logging.WARNING):
        ticks(runner, clock, 60)

    assert new in caplog.text and new not in live(conn)
    assert write.sweep_needed(conn, db.stamp(clock.now + timedelta(hours=1))) is None
    clock.advance(900)
    ticks(runner, clock, 30)
    assert sweeps(conn) == before


def test_the_new_pages_past_the_limit_of_a_pass_come_with_a_later_one(
    conn, fake, clock, top, runner
) -> None:
    """The reads have a limit of their own, not `gone_check_max`; the pages past it have
    the whole list read again."""
    fake.fail(rf"^/v1/pages/{top}$", 403, times=10**6, code="restricted_resource")
    new = {put(fake, n, under(top), edited=minute(clock)) for n in range(2, 32)}
    mark = len(fake.requests)

    ticks(runner, clock, 15)

    assert len(set(reads(fake, mark)) & new) == 25 == len(live(conn))
    assert write.sweep_needed(conn, db.stamp(clock.now + timedelta(hours=1))) is not None
    ticks(runner, clock, 15)
    assert set(live(conn)) == new


def unserved(fake: FakeNotion, clock: FakeClock, top: str, count: int, status: int) -> set[str]:
    """New pages under the one marked gone, none of them nor that one served by id."""
    fake.fail(rf"^/v1/pages/{top}$", 403, times=10**6, code="restricted_resource")
    new = {put(fake, n, under(top), edited=minute(clock)) for n in range(2, 2 + count)}
    for pid in new:
        fake.fail(rf"^/v1/pages/{pid}$", status, times=10**6, code="restricted_resource")
    return new


def swept_at(conn: sqlite3.Connection) -> datetime:
    """When the last sweep began."""
    return datetime.fromisoformat(conn.execute(
        "SELECT started_at FROM sync_runs WHERE collection = ? AND kind = 'full'"
        " ORDER BY id DESC LIMIT 1", (db.PAGES,)).fetchone()[0])


def next_sweep(conn: sqlite3.Connection, runner: Runner, clock: FakeClock) -> float:
    """Tick once in `full_interval_s` until the list is read whole again; how long after
    the last time."""
    last, count = swept_at(conn), sweeps(conn)
    while sweeps(conn) == count:
        clock.advance(900 - 15)
        ticks(runner, clock, 15)
        assert clock.now - last < timedelta(days=2)
    return (swept_at(conn) - last).total_seconds()


def pages_state(conn: sqlite3.Connection) -> sqlite3.Row:
    return conn.execute("SELECT * FROM sync_state WHERE collection = ?", (db.PAGES,)).fetchone()


# More refused for themselves than a pass reads by id, and one Notion fails to serve.
UNSERVED = pytest.mark.parametrize("count,status", [(26, 403), (1, 503)])


@UNSERVED
def test_the_list_is_read_ever_later_while_it_brings_none_of_the_pages_left_out(
    conn, fake, clock, top, runner, count: int, status: int
) -> None:
    new = unserved(fake, clock, top, count, status)
    whole_at = pages_state(conn)["full_success_at"]
    ticks(runner, clock, 30)
    # A pass of the edits that leaves them is none that failed.
    assert pages_state(conn)["attempt_error"] is None

    next_sweep(conn, runner, clock)

    assert [next_sweep(conn, runner, clock) for _ in range(8)] == [
        900, 1800, 3600, 7200, 14400, 28800, 57600, A_DAY]

    state = pages_state(conn)
    assert not new & live(conn).keys()
    assert state["full_error"].endswith("are not read, for neither they nor the page above "
                                        f"can be read by id: {count}, {min(new)} among them")
    assert state["attempt_error"] is None
    assert state["full_success_at"] == whole_at < state["success_at"]


@UNSERVED
def test_the_pages_left_out_come_with_the_next_reading_of_the_list_once_served(
    conn, fake, clock, top, runner, count: int, status: int
) -> None:
    new = unserved(fake, clock, top, count, status)
    for _ in range(4):
        next_sweep(conn, runner, clock)
    fake.clear_failures()
    fake.fail(rf"^/v1/pages/{top}$", 403, times=10**6, code="restricted_resource")

    assert next_sweep(conn, runner, clock) == 7200

    assert len(new & live(conn).keys()) == min(count, 25)
    assert pages_state(conn)["full_error"] is None
    if count > 25:  # the one past the limit
        assert next_sweep(conn, runner, clock) == 900
    assert live(conn).keys() == new

    # The row is over: another page left out has the list read soon.
    other = put(fake, 90, under(top), edited=minute(clock))
    fake.fail(rf"^/v1/pages/{other}$", 503, times=10**6)
    ticks(runner, clock, 30)  # a pass of the edits meets it
    assert next_sweep(conn, runner, clock) == 30 + 900


@UNSERVED
def test_a_restart_does_not_have_the_list_read_soon_again(
    conn, fake, clock, top, runner, tmp_path, count: int, status: int
) -> None:
    """The note goes with the process, the row of sweeps is in the journal: the daily one
    finds the pages again, and the wait goes on from there."""
    unserved(fake, clock, top, count, status)
    for _ in range(4):
        next_sweep(conn, runner, clock)

    with closing(db.open_writer(tmp_path / "trove.db")) as again:
        runner = started(again, fake, clock, LOANS)
        assert next_sweep(again, runner, clock) == A_DAY
        assert next_sweep(again, runner, clock) == 14400


@pytest.mark.parametrize("why", ["in the trash", "an edit time that is no time"])
def test_a_page_read_by_id_that_gives_no_row_is_no_page_brought(
    conn, fake, clock, top, runner, monkeypatch, why: str
) -> None:
    """One such page beside one never served: read again and again, it would have every
    sweep count as one that brought something."""
    unserved(fake, clock, top, 1, 503)
    other = put(fake, 90, under(top), edited=minute(clock))
    change = {"in_trash": True} if why == "in the trash" else {"last_edited_time": "soon"}
    read = runner._client.get_page
    monkeypatch.setattr(runner._client, "get_page", lambda pid: (
        {**read(pid), **change} if pid == other else read(pid)))
    # The one that gives no row is asked for first.
    monkeypatch.setattr(passes, "in_turn", lambda ids, now: sorted(ids, reverse=True))

    next_sweep(conn, runner, clock)

    assert [next_sweep(conn, runner, clock) for _ in range(3)] == [900, 1800, 3600]


def test_the_error_counts_only_the_pages_left_unread(
    conn, fake, clock, top, runner, monkeypatch
) -> None:
    """One read in the trash is read, and is none of those."""
    left = unserved(fake, clock, top, 1, 503)
    trashed = put(fake, 90, under(top), edited=minute(clock))
    read = runner._client.get_page
    monkeypatch.setattr(runner._client, "get_page", lambda pid: (
        {**read(pid), "in_trash": True} if pid == trashed else read(pid)))
    monkeypatch.setattr(passes, "in_turn", lambda ids, now: sorted(ids, reverse=True))

    next_sweep(conn, runner, clock)

    assert pages_state(conn)["full_error"].endswith(f"by id: 1, {min(left)} among them")


def side_by_side(
    fake: FakeNotion, clock: FakeClock, top: str, monkeypatch, count: int
) -> list[str]:
    """New pages under the one marked gone, in the order they are asked for by id."""
    fake.fail(rf"^/v1/pages/{top}$", 403, times=10**6, code="restricted_resource")
    monkeypatch.setattr(passes, "in_turn", lambda ids, now: sorted(ids))
    return sorted(put(fake, n, under(top), edited=minute(clock)) for n in range(2, 2 + count))


# What a page Notion does not serve is answered with: itself, or its block, asked for after
# a refusal that may be of a database.
OF_THE_PAGE = pytest.mark.parametrize("where", ["the page", "its block"])


def not_served(fake: FakeNotion, page_id: str, where: str) -> None:
    if where == "its block":
        fake.fail(rf"^/v1/pages/{page_id}$", 400, times=10**6, code="validation_error")
        fake.fail(rf"^/v1/blocks/{page_id}$", 503, times=10**6)
    else:
        fake.fail(rf"^/v1/pages/{page_id}$", 503, times=10**6)


@OF_THE_PAGE
@pytest.mark.parametrize("bad", [1, 4])
def test_pages_notion_does_not_serve_keep_none_after_them_from_being_read(
    conn, fake, clock, top, runner, monkeypatch, bad: int, where: str
) -> None:
    *failing, good = side_by_side(fake, clock, top, monkeypatch, bad + 1)
    for pid in failing:
        not_served(fake, pid, where)

    ticks(runner, clock, 30)

    assert live(conn) == {good: db.PAGES}


@pytest.mark.parametrize("bad", [1, 4])
def test_a_page_served_again_comes_with_the_next_sweep_beside_those_that_are_not(
    conn, fake, clock, top, runner, monkeypatch, bad: int
) -> None:
    *failing, good = side_by_side(fake, clock, top, monkeypatch, bad + 1)
    for pid in (*failing, good):
        not_served(fake, pid, "the page")
    for _ in range(4):
        next_sweep(conn, runner, clock)
    fake.clear_failures()
    fake.fail(rf"^/v1/pages/{top}$", 403, times=10**6, code="restricted_resource")
    for pid in failing:
        not_served(fake, pid, "the page")

    next_sweep(conn, runner, clock)

    assert live(conn) == {good: db.PAGES}


@OF_THE_PAGE
def test_the_fifth_page_not_served_in_a_pass_is_the_last_it_reads(
    conn, fake, clock, top, runner, monkeypatch, where: str
) -> None:
    """Each costs the tries of a request that fails."""
    *failing, good = side_by_side(fake, clock, top, monkeypatch, 6)
    for pid in failing:
        not_served(fake, pid, where)
    mark = len(fake.requests)

    ticks(runner, clock, 30)

    assert set(failing) <= set(reads(fake, mark)) and good not in reads(fake, mark)
    assert live(conn) == {}


@pytest.mark.parametrize("why", ["429", "529", "401", "no JSON", "the network"])
def test_a_failure_that_is_not_of_the_page_ends_the_reads(
    conn, fake, clock, top, runner, monkeypatch, why: str
) -> None:
    first, second = side_by_side(fake, clock, top, monkeypatch, 2)
    if why == "no JSON":
        fake.fail(rf"^/v1/pages/{first}$", 200, times=10**6, raw=b"<html>")
    elif why == "the network":
        read = runner._client.get_page

        def broken(pid: str) -> dict:
            if pid == first:
                raise NotionUnavailable("network error (connection refused)")
            return read(pid)

        monkeypatch.setattr(runner._client, "get_page", broken)
    else:
        fake.fail(rf"^/v1/pages/{first}$", int(why), times=10**6)
    mark = len(fake.requests)

    ticks(runner, clock, 30)

    assert second not in reads(fake, mark)
    assert why == "the network" or first in reads(fake, mark)


@pytest.mark.parametrize("bad", [3, 7])
def test_the_pages_not_served_in_a_sweep_are_noted_once_and_counted_all(
    conn, fake, clock, top, runner, monkeypatch, bad: int
) -> None:
    """Those past the fifth, which were not asked for, too."""
    failing = side_by_side(fake, clock, top, monkeypatch, bad)
    for pid in failing:
        not_served(fake, pid, "the page")

    next_sweep(conn, runner, clock)

    assert pages_state(conn)["full_error"].endswith(f"by id: {bad}, {failing[0]} among them")
    assert conn.execute("SELECT count(*) FROM temp.sweep_needed").fetchone()[0] == 1


def test_a_gap_in_the_list_beside_the_pages_left_out_does_not_have_it_read_soon(
    conn, fake, clock, top, runner
) -> None:
    """A list with a gap alone is read again as soon as one read whole."""
    for n in range(10, 20):
        put(fake, n, WORKSPACE, edited=f"2026-09-{n}T09:00:00.000Z")
    unserved(fake, clock, top, 1, 503)
    fake.cut_search(2)
    next_sweep(conn, runner, clock)

    assert [next_sweep(conn, runner, clock) for _ in range(3)] == [900, 1800, 3600]

    error = pages_state(conn)["full_error"]
    assert "by id: 1, " in error and "; cut at the result limit from both ends" in error


def test_a_page_written_by_the_page_above_it_is_none_of_those_read_by_id(
    conn, fake, clock, top, runner
) -> None:
    """A page above, marked gone and live again, has the one under it written with no read of
    its own: the sweep brought none of the pages left out all the same."""
    unserved(fake, clock, top, 1, 503)
    back = put(fake, 80, WORKSPACE, edited=minute(clock))
    ticks(runner, clock, 30)
    assert live(conn) == {back: db.PAGES}
    clock.advance(900 - 15)
    conn.execute("UPDATE pages SET gone_at = ? WHERE id = ?", (db.stamp(clock.now), back))
    conn.commit()
    beside = put(fake, 81, under(back), edited=minute(clock))
    count = sweeps(conn)

    ticks(runner, clock, 15)

    assert sweeps(conn) == count + 1 and live(conn).keys() == {back, beside}
    assert [next_sweep(conn, runner, clock) for _ in range(2)] == [900, 1800]


def test_what_is_above_a_page_read_live_by_id_is_not_asked_for_again(
    conn, fake, clock, top, runner
) -> None:
    fake.fail(rf"^/v1/pages/{top}$", 403, times=10**6, code="restricted_resource")
    new = put(fake, 2, under(top), edited=minute(clock))
    clock.advance(A_DAY)
    mark, count = len(fake.requests), sweeps(conn)

    ticks(runner, clock, 15)

    assert sweeps(conn) == count + 1 and live(conn) == {new: db.PAGES}
    assert sorted(reads(fake, mark)) == sorted([top, new])
