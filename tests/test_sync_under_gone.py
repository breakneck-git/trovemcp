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
from datetime import timedelta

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
from trove.sync import write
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
