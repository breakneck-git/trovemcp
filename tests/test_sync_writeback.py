"""The sync's writeback: after a whole full pass, a page closed by
its status whose completion date is empty gets that date, the page's
`last_edited_time`, by one PATCH. Off unless a source names the date in
`[sources.writeback]`; only the `primary` host writes. Every page is read by GET
first: one no longer closed, or whose date is already set, is left as it is, so a
lost answer is never written twice. A failure is the writeback's own `sync_runs`
row and stops neither the pass nor the export.

Notion is the fake on 127.0.0.1; every id and value here is invented.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import pytest
from db_fixtures import host_settings
from fake_notion import FakeNotion
from support import NOTION_VERSION, FakeClock, client_for

from trove import db, sources
from trove.catalog import Catalog
from trove.config import Scenarios
from trove.notion import REFUSALS_IN_A_ROW, NotionClient
from trove.profiles import ProfileStore
from trove.server import Tools
from trove.settings import Settings, Source, SyncSettings
from trove.sync import accounts, heartbeat, outside, passes, write, writeback
from trove.sync.pages import GONE_FLAGS
from trove.sync.runner import Runner
from trove.sync.writes import WriteService

DS = "00000000-0000-4000-8000-0000000000c1"
TOKEN = "synthetic-token-0000"
T0 = datetime(2026, 10, 17, 7, 0, tzinfo=UTC)
EDITED = "2026-10-16T10:00:00.000Z"
SCHEMA = {"title": [], "properties": {
    "Name": {"id": "title", "name": "Name", "type": "title", "title": {}},
    "Status": {"id": "wsts", "name": "Status", "type": "status", "status": {}},
    "Closed At": {"id": "wcls", "name": "Closed At", "type": "date", "date": {}},
}}
SOURCE = Source(name="example_db", data_source_id=DS, status_field="wsts",
                closed_status=("Done", "Dropped"), writeback_field="wcls")


def page_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def page(n: int, status: str, closed: str | None = None, edited: str = EDITED) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": edited,
        "properties": {
            "Name": {"id": "title", "type": "title", "title": [
                {"type": "text", "text": {"content": f"p{n}"}, "plain_text": f"p{n}"}]},
            "Status": {"id": "wsts", "type": "status", "status": {"name": status}},
            "Closed At": {"id": "wcls", "type": "date",
                          "date": {"start": closed} if closed else None},
        },
    }


def settings_for(source: Source = SOURCE, *, role: Literal["primary", "replica"] = "primary", quota: int = 50) -> Settings:
    return host_settings(
        source,
        sync=SyncSettings(writeback_max_per_pass=quota),
        role=role,
    )


class SpyExporter:
    def __init__(self) -> None:
        self.calls = 0

    def export(self) -> bool:
        self.calls += 1
        return True

    def close(self) -> None:
        pass


@pytest.fixture
def fake():
    with FakeNotion() as fake:
        fake.add_source(DS, SCHEMA)
        yield fake


def runner(conn: sqlite3.Connection, fake: FakeNotion, settings: Settings | None = None,
           exporter: SpyExporter | None = None, clock: FakeClock | None = None) -> Runner:
    clock = clock or FakeClock(T0)
    r = Runner(conn, client_for(fake), settings or settings_for(), clock=clock,
               sleep=clock.sleep, exporter=exporter)
    r.start()
    return r


def patches(fake: FakeNotion) -> list[tuple[str, dict]]:
    return [(path, body) for method, path, body, _ in fake.requests
            if method == "PATCH" and path.startswith("/v1/pages/")]


def gets(fake: FakeNotion) -> list[str]:
    return [path for method, path, _, _ in fake.requests
            if method == "GET" and path.startswith("/v1/pages/")]


def runs(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM sync_runs WHERE kind = 'writeback' ORDER BY id")]


def closed_at(fake: FakeNotion, n: int) -> dict | None:
    return fake.page(page_id(n))["properties"]["Closed At"]["date"]


def closed_start(fake: FakeNotion, n: int) -> str:
    """The start of a date the write-back set: there is one."""
    closed = closed_at(fake, n)
    assert closed is not None, n
    return closed["start"]


# -- what is written -------------------------------------------------------------


def test_a_closed_page_without_its_date_gets_its_last_edit_as_the_date(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    fake.put_page(DS, page(1, "Done"))
    fake.put_page(DS, page(2, "Dropped"))

    assert runner(conn, fake).tick() == "full"

    assert sorted(path for path, _ in patches(fake)) == [
        f"/v1/pages/{page_id(1)}", f"/v1/pages/{page_id(2)}"]
    for _, body in patches(fake):
        assert body == {"properties": {"wcls": {"date": {"start": EDITED}}}}
    assert closed_start(fake, 1) == EDITED
    (row,) = runs(conn)
    assert row["collection"] == "example_db" and row["ok"] == 1 and row["error"] is None
    assert row["pages_read"] == 2 and row["pages_upserted"] == 2
    assert row["requests"] == 6  # a check, a PATCH and a read back each


def test_an_open_page_and_one_with_its_date_are_left_alone(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    fake.put_page(DS, page(1, "In progress"))
    fake.put_page(DS, page(2, "Done", closed="2026-10-01"))

    runner(conn, fake).tick()

    assert patches(fake) == [] and gets(fake) == []
    (row,) = runs(conn)
    assert row["ok"] == 1 and row["pages_read"] == 0 and row["pages_upserted"] == 0


def test_writeback_is_off_unless_a_source_names_its_date(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    fake.put_page(DS, page(1, "Done"))

    runner(conn, fake, settings_for(replace(SOURCE, writeback_field=None))).tick()

    assert patches(fake) == [] and runs(conn) == []


def test_a_replica_does_not_write(conn: sqlite3.Connection, fake: FakeNotion) -> None:
    fake.put_page(DS, page(1, "Done"))

    runner(conn, fake, settings_for(role="replica")).tick()

    assert patches(fake) == [] and runs(conn) == []


def test_an_incremental_tick_does_not_write(conn: sqlite3.Connection, fake: FakeNotion) -> None:
    clock = FakeClock(T0)
    r = runner(conn, fake, clock=clock)
    assert r.tick() == "full"
    fake.put_page(DS, page(1, "Done", edited="2026-10-17T07:00:05.000Z"))
    clock.sleep(15)

    assert r.tick() == "incremental"

    assert patches(fake) == [] and len(runs(conn)) == 1


# -- the GET before the PATCH ----------------------------------------------------


def test_a_page_reopened_since_the_pass_is_not_written(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    fake.put_page(DS, page(1, "Done"))
    runner(conn, fake, settings_for(replace(SOURCE, writeback_field=None))).tick()
    fake.put_page(DS, page(1, "In progress", edited="2026-10-17T06:00:00.000Z"))

    writeback.run(conn, client_for(fake), settings_for(), "2026-10-17T07:01:00.000Z")

    assert gets(fake) == [f"/v1/pages/{page_id(1)}"] and patches(fake) == []
    (row,) = runs(conn)
    assert row["ok"] == 1 and row["pages_read"] == 1 and row["pages_upserted"] == 0


def test_a_page_whose_date_was_set_since_the_pass_is_not_written(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    fake.put_page(DS, page(1, "Done"))
    runner(conn, fake, settings_for(replace(SOURCE, writeback_field=None))).tick()
    fake.put_page(DS, page(1, "Done", closed="2026-10-15", edited="2026-10-17T06:00:00.000Z"))

    writeback.run(conn, client_for(fake), settings_for(), "2026-10-17T07:01:00.000Z")

    assert patches(fake) == []
    assert closed_at(fake, 1) == {"start": "2026-10-15"}


@pytest.mark.parametrize("edit", ["its date is set", "it is open again"])
def test_a_page_edited_while_a_429_is_waited_out_is_left_as_it_is(
    conn: sqlite3.Connection, fake: FakeNotion, edit: str
) -> None:
    """The client sends the PATCH again after the pause: only a page still closed
    and still without its date is written then too."""
    fake.put_page(DS, page(1, "Done"))
    ours = {"start": "2026-01-01"} if edit == "its date is set" else None

    def someone() -> None:
        props = fake.page(page_id(1))["properties"]
        props["Closed At"]["date"] = ours
        if ours is None:
            props["Status"]["status"] = {"name": "In progress"}

    fake.fail(f"^/v1/pages/{page_id(1)}$", 429, times=1, method="PATCH",
              code="rate_limited", retry_after="30", then=someone)

    runner(conn, fake).tick()

    assert closed_at(fake, 1) == ours
    assert len(patches(fake)) == 1
    (row,) = runs(conn)
    assert row["ok"] == 1 and row["pages_read"] == 1 and row["pages_upserted"] == 0


def test_a_page_untouched_while_a_429_is_waited_out_gets_its_date(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    fake.put_page(DS, page(1, "Done"))
    fake.fail(f"^/v1/pages/{page_id(1)}$", 429, times=1, method="PATCH",
              code="rate_limited", retry_after="30")

    runner(conn, fake).tick()

    assert closed_start(fake, 1) == EDITED
    (row,) = runs(conn)
    assert row["ok"] == 1 and row["pages_upserted"] == 1


def test_a_lost_answer_is_not_written_again(conn: sqlite3.Connection, fake: FakeNotion) -> None:
    """The PATCH landed and its answer was lost: the next full pass reads the date
    and the page is no candidate; even were it one, the GET would show the date."""
    fake.put_page(DS, page(1, "Done"))
    fake.fail(r"/v1/pages/", 502, times=1, method="PATCH", applied=True)
    clock = FakeClock(T0)
    r = runner(conn, fake, clock=clock)

    r.tick()
    clock.sleep(900)
    assert r.tick() == "full"

    assert len(patches(fake)) == 1
    assert closed_start(fake, 1) == EDITED
    first, second = runs(conn)
    assert first["ok"] == 0 and "did not say whether the write landed" in first["error"]
    assert second["ok"] == 1 and second["pages_upserted"] == 0


# -- failures and the quota -------------------------------------------------------


@pytest.mark.parametrize(("status", "code"), [
    (401, "unauthorized"), (429, "public_api_request_blocked"),
])
def test_a_refused_write_is_a_failed_row_and_the_export_still_goes(
    conn: sqlite3.Connection, fake: FakeNotion, status: int, code: str
) -> None:
    """401 and 429 would answer every page alike: the first ends the writeback."""
    fake.put_page(DS, page(1, "Done"))
    fake.put_page(DS, page(2, "Done"))
    fake.fail(r"/v1/pages/", status, times=100, method="PATCH", code=code)
    spy = SpyExporter()

    assert runner(conn, fake, exporter=spy).tick() == "full"

    assert spy.calls == 1
    (row,) = runs(conn)
    assert row["ok"] == 0 and "stopped at page" in row["error"], row["error"]
    assert row["pages_read"] == 1 and row["gone_unchecked"] == 1
    assert {path for path, _ in patches(fake)} == {f"/v1/pages/{page_id(1)}"}
    full = conn.execute("SELECT ok FROM sync_runs WHERE kind = 'full' AND collection = ?",
                        ("example_db",)).fetchone()
    assert full["ok"] == 1


def test_a_write_refused_403_for_one_page_does_not_stop_the_writeback(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    """A 403 may be the page's own (no permission on that object): the page is
    refused and named, and the next one is written."""
    fake.put_page(DS, page(1, "Done"))
    fake.put_page(DS, page(2, "Done"))
    fake.fail(rf"/v1/pages/{page_id(1)}$", 403, times=100, method="PATCH",
              code="restricted_resource")

    runner(conn, fake).tick()

    assert closed_start(fake, 2) == EDITED
    (row,) = runs(conn)
    assert row["pages_upserted"] == 1 and "stopped at" not in row["error"]
    assert page_id(1) in row["error"] and "403" in row["error"]


def test_the_quota_leaves_the_rest_for_the_next_full_pass(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    for n in (1, 2, 3):
        fake.put_page(DS, page(n, "Done"))
    clock = FakeClock(T0)
    r = runner(conn, fake, settings_for(quota=2), clock=clock)

    r.tick()
    assert len(patches(fake)) == 2
    first = runs(conn)[0]
    assert first["ok"] == 1 and first["pages_upserted"] == 2 and first["gone_unchecked"] == 1

    clock.sleep(900)
    r.tick()
    assert len(patches(fake)) == 3
    assert all(closed_at(fake, n) for n in (1, 2, 3))


# -- where a pass goes on from ----------------------------------------------------


LOW_DS = "00000000-0000-4000-8000-0000000000b1"
HIGH_DS = "00000000-0000-4000-8000-0000000000d1"


def two_sources(conn: sqlite3.Connection, fake: FakeNotion, *, other: str, quota: int,
                mine: int, theirs: int) -> Settings:
    """`mine` closed pages without a date in `example_db`, numbered from 1, and
    `theirs` in `other_db`, numbered from 101; the database holds them, and no
    writeback has gone yet."""
    fake.add_source(other, SCHEMA)
    for n in range(1, mine + 1):
        fake.put_page(DS, page(n, "Done"))
    for n in range(101, 101 + theirs):
        fake.put_page(other, page(n, "Done"))
    both = (SOURCE, replace(SOURCE, name="other_db", data_source_id=other))
    settings = replace(settings_for(quota=quota), sources=both)
    off = replace(settings, sources=tuple(replace(s, writeback_field=None) for s in both))
    runner(conn, fake, off).tick()
    return settings


def writeback_pass(conn: sqlite3.Connection, fake: FakeNotion, settings: Settings) -> list[str]:
    """One writeback as a process just started does it, with nothing from the one
    before but the database; the pages it looked at, in order."""
    mark = len(fake.requests)
    writeback.run(conn, client_for(fake), settings, "2026-10-17T07:01:00.000Z")
    looked = [path.rsplit("/", 1)[1] for method, path, *_ in fake.requests[mark:]
              if method == "GET" and path.startswith("/v1/pages/")]
    return list(dict.fromkeys(looked))


@pytest.mark.parametrize("other", [LOW_DS, HIGH_DS])
@pytest.mark.parametrize(("status", "code"), [
    (409, "conflict_error"), (503, "service_unavailable"),
])
def test_a_page_that_always_ends_the_writeback_does_not_keep_the_rest_from_it(
    conn: sqlite3.Connection, fake: FakeNotion, status: int, code: str, other: str
) -> None:
    settings = two_sources(conn, fake, other=other, quota=50, mine=3, theirs=2)
    fake.fail(rf"/v1/pages/{page_id(1)}$", status, times=1000, method="PATCH", code=code)

    for _ in range(2):  # it ends one pass; the next goes on past it
        writeback_pass(conn, fake, settings)

    assert all(closed_at(fake, n) for n in (2, 3, 101, 102))
    assert closed_at(fake, 1) is None
    assert page_id(1) in writeback_pass(conn, fake, settings)  # nor is it given up


@pytest.mark.parametrize("other", [LOW_DS, HIGH_DS])
def test_pages_refused_for_ever_past_the_quota_do_not_keep_the_rest_from_it(
    conn: sqlite3.Connection, fake: FakeNotion, other: str
) -> None:
    """Every page has its turn, whatever its source, within as many passes as the
    quota takes to go over them all."""
    settings = two_sources(conn, fake, other=other, quota=2, mine=5, theirs=1)
    for n in (1, 2, 3, 4):
        fake.fail(rf"/v1/pages/{page_id(n)}$", 403, times=1000, method="PATCH",
                  code="restricted_resource")

    passes_ = [writeback_pass(conn, fake, settings) for _ in range(3)]

    assert closed_at(fake, 5) and closed_at(fake, 101)
    assert [len(looked) for looked in passes_] == [2, 2, 2]  # no more than the quota
    assert len({page for looked in passes_ for page in looked}) == 6


def test_a_page_that_breaks_the_writeback_does_not_keep_the_rest_from_it(
    conn: sqlite3.Connection, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bug of ours met at one page, not a failure Notion answered."""
    settings = two_sources(conn, fake, other=HIGH_DS, quota=50, mine=2, theirs=1)
    real = writeback._fill

    def fill(conn, client, settings, source, page, counters):
        if page == page_id(1):
            raise KeyError("status")
        return real(conn, client, settings, source, page, counters)

    monkeypatch.setattr(writeback, "_fill", fill)

    for _ in range(2):
        with pytest.raises(KeyError):
            writeback_pass(conn, fake, settings)

    assert closed_at(fake, 2) and closed_at(fake, 101)


def _breaks_at(monkeypatch: pytest.MonkeyPatch, broken: str, exc: Exception) -> None:
    """The page `broken` is read, then our code raises `exc`."""
    real = writeback._fill

    def fill(conn, client, settings, source, page, counters):
        if page == broken:
            client.get_page(page)
            raise exc
        return real(conn, client, settings, source, page, counters)

    monkeypatch.setattr(writeback, "_fill", fill)


def test_a_source_begun_keeps_its_row_when_our_code_breaks_at_a_later_page(
    conn: sqlite3.Connection, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three dates written, the fourth page breaks the pass, a fifth is not come to;
    nor is the other source, which has no row. The one done before has its own alone."""
    done_ds = "00000000-0000-4000-8000-0000000000a1"
    settings = two_sources(conn, fake, other=HIGH_DS, quota=50, mine=5, theirs=1)
    settings = replace(settings, sources=(
        *settings.sources, replace(SOURCE, name="done_db", data_source_id=done_ds)))
    fake.add_source(done_ds, SCHEMA)
    fake.put_page(done_ds, page(201, "Done"))
    off = replace(settings, sources=tuple(
        replace(s, writeback_field=None) for s in settings.sources))
    runner(conn, fake, off).tick()
    _breaks_at(monkeypatch, page_id(4), KeyError("status"))
    mark = len(fake.requests)

    with pytest.raises(KeyError):
        writeback_pass(conn, fake, settings)

    assert all(closed_at(fake, n) for n in (1, 2, 3, 201))
    rows = {r["collection"]: r for r in runs(conn)}
    assert len(runs(conn)) == 2 and set(rows) == {"done_db", "example_db"}
    row = rows["example_db"]
    assert (row["pages_read"], row["pages_upserted"], row["gone_unchecked"]) == (4, 3, 1)
    assert row["ok"] == 0 and row["error"] == f"stopped at page {page_id(4)}: KeyError: 'status'"
    assert row["requests"] + rows["done_db"]["requests"] == len(fake.requests) - mark


@pytest.mark.parametrize("first", [KeyError("status"), sqlite3.OperationalError("disk I/O error"),
                                   MemoryError("first")])
def test_a_row_that_cannot_be_written_does_not_hide_what_broke_the_writeback(
    conn: sqlite3.Connection, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    first: Exception,
) -> None:
    settings = two_sources(conn, fake, other=HIGH_DS, quota=50, mine=2, theirs=1)
    _breaks_at(monkeypatch, page_id(2), first)
    tried: list[str] = []

    def no_row(_conn, _kind, collection, *_args):
        tried.append(collection)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(write, "write_run", no_row)

    with pytest.raises(type(first)) as caught:
        writeback_pass(conn, fake, settings)

    assert caught.value is first and tried == ["example_db"]


def test_a_pass_that_goes_on_midway_leaves_one_row_a_source(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    """It begins past page 1 of `example_db` and comes back to it after `other_db`:
    one row still counts all of a source."""
    settings = two_sources(conn, fake, other=HIGH_DS, quota=50, mine=3, theirs=2)
    fake.fail(rf"/v1/pages/{page_id(1)}$", 409, times=1000, method="PATCH",
              code="conflict_error")
    writeback_pass(conn, fake, settings)
    first = {r["collection"]: r for r in runs(conn)}
    mark = len(fake.requests)

    writeback_pass(conn, fake, settings)

    second = {r["collection"]: r for r in runs(conn)[len(first):]}
    assert len(runs(conn)) == 4 and set(first) == set(second) == {"example_db", "other_db"}
    mine, theirs = first["example_db"], first["other_db"]
    assert (mine["ok"], mine["pages_read"], mine["gone_unchecked"]) == (0, 1, 2)
    assert (theirs["ok"], theirs["pages_read"], theirs["gone_unchecked"]) == (1, 0, 2)
    mine, theirs = second["example_db"], second["other_db"]
    assert (mine["pages_read"], mine["pages_upserted"], mine["gone_unchecked"]) == (3, 2, 0)
    assert mine["ok"] == 0 and mine["error"].startswith(f"stopped at page {page_id(1)}")
    assert (theirs["ok"], theirs["pages_read"], theirs["pages_upserted"]) == (1, 2, 2)
    assert mine["requests"] + theirs["requests"] == len(fake.requests) - mark


def test_a_pass_with_every_date_written_sends_and_keeps_nothing_new(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    settings = two_sources(conn, fake, other=HIGH_DS, quota=50, mine=2, theirs=1)
    writeback_pass(conn, fake, settings)
    kept = [tuple(r) for r in conn.execute("SELECT * FROM sync_meta ORDER BY key")]
    mark = len(fake.requests)

    assert writeback_pass(conn, fake, settings) == []

    assert len(fake.requests) == mark
    assert [tuple(r) for r in conn.execute("SELECT * FROM sync_meta ORDER BY key")] == kept


def test_a_stop_during_the_last_collection_writes_nothing(
    conn: sqlite3.Connection, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass went over every collection, but the stop came while the last was
    read: the process is ending, and the writeback is not started."""
    fake.put_page(DS, page(1, "Done"))
    r = runner(conn, fake)
    real = outside.outside_pass  # the pages outside databases come last

    def then_stop(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            r._stop.set()

    monkeypatch.setattr(outside, "outside_pass", then_stop)
    r.tick()

    assert patches(fake) == [] and gets(fake) == [] and runs(conn) == []


def test_a_page_gone_from_notion_is_not_read(conn: sqlite3.Connection, fake: FakeNotion) -> None:
    fake.put_page(DS, page(1, "Done"))
    clock = FakeClock(T0)
    r = runner(conn, fake, settings_for(replace(SOURCE, writeback_field=None)), clock=clock)
    r.tick()
    fake.trash(page_id(1))

    r2 = runner(conn, fake, clock=clock)  # a restart: incremental first, then full
    r2.tick()
    clock.sleep(900)
    assert r2.tick() == "full"

    assert conn.execute("SELECT gone_at FROM pages WHERE id = ?", (page_id(1),)).fetchone()[0]
    assert patches(fake) == []
    (row,) = runs(conn)  # the pass's own GET found it gone; the writeback reads none
    assert row["ok"] == 1 and row["pages_read"] == 0


# -- the pages written are read back ------------------------------------------------


def stored_date(conn: sqlite3.Connection, n: int) -> dict | None:
    import json

    row = conn.execute("SELECT props_json FROM pages WHERE id = ?", (page_id(n),)).fetchone()
    return json.loads(row["props_json"])["wcls"]["date"]


def test_a_page_written_is_read_back_into_the_database_before_the_export(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    fake.put_page(DS, page(1, "Done"))
    seen: list[dict | None] = []

    class Looking(SpyExporter):
        def export(self) -> bool:
            seen.append(stored_date(conn, 1))
            return super().export()

    runner(conn, fake, exporter=Looking()).tick()

    assert seen == [{"start": EDITED, "end": None, "time_zone": None}]
    assert gets(fake) == [f"/v1/pages/{page_id(1)}"] * 2  # the check, then the read back


def test_a_page_written_but_not_read_back_waits_for_the_next_pass(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    fake.put_page(DS, page(1, "Done"))
    fake.fail(rf"/v1/pages/{page_id(1)}$", 400, times=1, method="GET", after=1)

    runner(conn, fake).tick()

    assert closed_start(fake, 1) == EDITED
    assert stored_date(conn, 1) is None
    (row,) = runs(conn)
    assert row["ok"] == 1 and row["pages_upserted"] == 1


def test_a_page_read_back_with_no_edit_time_counts_refused_and_keeps_its_row(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    fake.put_page(DS, page(1, "Done"))
    broken = {"object": "page", **page(1, "Done", closed=EDITED, edited="not a time")}
    fake.fail(rf"/v1/pages/{page_id(1)}$", 200, times=1, method="GET", after=1,
              raw=json.dumps(broken).encode())

    runner(conn, fake).tick()

    assert closed_start(fake, 1) == EDITED
    assert stored_date(conn, 1) is None
    (row,) = runs(conn)
    assert (row["ok"], row["pages_upserted"], row["pages_refused"]) == (1, 1, 1)


# -- one page refused ---------------------------------------------------------------


def test_a_page_notion_refuses_is_passed_over_and_the_rest_are_written(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    for n in (1, 2, 3):
        fake.put_page(DS, page(n, "Done"))
    fake.fail(rf"/v1/pages/{page_id(1)}$", 400, times=100, method="PATCH",
              code="validation_error")

    runner(conn, fake).tick()

    assert closed_at(fake, 1) is None
    assert closed_start(fake, 2) == closed_start(fake, 3) == EDITED
    (row,) = runs(conn)
    assert row["ok"] == 0 and row["pages_upserted"] == 2 and row["gone_unchecked"] == 1
    assert page_id(1) in row["error"] and "HTTP 400 validation_error" in row["error"]


@pytest.mark.parametrize(("status", "code"),
                         [(400, "validation_error"), (403, "restricted_resource")])
def test_reads_refused_alike_for_every_page_stop_the_writeback(
    conn: sqlite3.Connection, fake: FakeNotion, status: int, code: str
) -> None:
    # A 400 that answers every GET: past REFUSALS_IN_A_ROW, the live page read
    # to tell is refused as well, and the rest are not asked for.
    count = REFUSALS_IN_A_ROW + 3
    for n in range(1, count + 1):
        fake.put_page(DS, page(n, "Done"))
    fake.put_page(DS, page(30, "In progress"))  # no candidate: the page read to tell
    fake.fail(r"^/v1/pages/[^/]+$", status, times=1000, method="GET", code=code)

    runner(conn, fake).tick()

    gets = [path for method, path, _b, _h in fake.requests
            if method == "GET" and path.startswith("/v1/pages/")]
    assert len(gets) == REFUSALS_IN_A_ROW + 1
    (row,) = runs(conn)
    assert row["ok"] == 0 and "stopped at" in row["error"]
    assert row["gone_unchecked"] == count - 1  # and the one it stopped at, named in error


def test_pages_written_between_refusals_start_their_count_anew(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    # Refused and written candidates alternate, every page a candidate: no live
    # page to read, and none needed, the refusals never REFUSALS_IN_A_ROW in a row.
    count = 2 * REFUSALS_IN_A_ROW + 2
    for n in range(1, count + 1):
        fake.put_page(DS, page(n, "Done"))
    for n in range(1, count + 1, 2):
        fake.fail(rf"^/v1/pages/{page_id(n)}$", 400, times=100, method="GET",
                  code="validation_error")

    runner(conn, fake).tick()

    (row,) = runs(conn)
    assert row["pages_upserted"] == count // 2 and "stopped at" not in row["error"]


@pytest.mark.parametrize(("status", "code"),
                         [(400, "validation_error"), (403, "restricted_resource")])
def test_reads_refused_for_the_pages_own_do_not_stop_the_writeback(
    conn: sqlite3.Connection, fake: FakeNotion, status: int, code: str
) -> None:
    refused = range(1, REFUSALS_IN_A_ROW + 2)
    for n in [*refused, 20]:
        fake.put_page(DS, page(n, "Done"))
    fake.put_page(DS, page(30, "In progress"))  # no candidate: the page read to tell
    for n in refused:
        fake.fail(rf"^/v1/pages/{page_id(n)}$", status, times=100, method="GET",
                  code=code)

    runner(conn, fake).tick()

    assert closed_start(fake, 20) == EDITED
    (row,) = runs(conn)
    assert row["pages_upserted"] == 1 and "stopped at" not in row["error"]


def test_a_page_read_with_no_edit_time_is_refused_before_any_write(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    for n in (1, 2):
        fake.put_page(DS, page(n, "Done"))
    broken = {"object": "page", **page(1, "Done", edited="not a time")}
    fake.fail(rf"/v1/pages/{page_id(1)}$", 200, times=1, method="GET",
              raw=json.dumps(broken).encode())

    runner(conn, fake).tick()

    assert [path for path, _ in patches(fake)] == [f"/v1/pages/{page_id(2)}"]
    assert closed_at(fake, 1) is None
    (row,) = runs(conn)
    assert (row["ok"], row["pages_read"], row["pages_upserted"]) == (1, 2, 1)
    assert (row["pages_refused"], row["gone_unchecked"]) == (1, 0)


def test_a_page_refused_does_not_hold_back_another_source(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    other_ds = "00000000-0000-4000-8000-0000000000c2"
    fake.add_source(other_ds, SCHEMA)
    fake.put_page(DS, page(1, "Done"))
    fake.put_page(other_ds, page(2, "Done"))
    fake.fail(rf"/v1/pages/{page_id(1)}$", 404, times=100, method="PATCH")
    other = replace(SOURCE, name="other_db", data_source_id=other_ds)
    settings = replace(settings_for(), sources=(SOURCE, other))

    runner(conn, fake, settings).tick()

    assert closed_start(fake, 2) == EDITED


@pytest.mark.parametrize("flag", GONE_FLAGS)
def test_a_page_moved_to_the_trash_since_the_pass_is_not_written(
    conn: sqlite3.Connection, fake: FakeNotion, flag: str
) -> None:
    """Whichever deletion flag Notion serves it with, as the sync reads one."""
    fake.put_page(DS, page(1, "Done"))
    runner(conn, fake, settings_for(replace(SOURCE, writeback_field=None))).tick()
    fake.flag(page_id(1), flag)

    writeback.run(conn, client_for(fake), settings_for(), "2026-10-17T07:01:00.000Z")

    assert gets(fake) == [f"/v1/pages/{page_id(1)}"] and patches(fake) == []
    (row,) = runs(conn)
    assert row["ok"] == 1 and row["pages_read"] == 1 and row["pages_upserted"] == 0


def test_a_stop_midway_leaves_the_rest_unread(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    import threading

    for n in (1, 2, 3):
        fake.put_page(DS, page(n, "Done"))
    runner(conn, fake, settings_for(replace(SOURCE, writeback_field=None))).tick()
    client = client_for(fake)
    stop = threading.Event()
    real = client.patch_page

    def patch_then_stop(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            stop.set()

    client.patch_page = patch_then_stop  # type: ignore[method-assign]

    writeback.run(conn, client, settings_for(), "2026-10-17T07:01:00.000Z", stop)

    assert len(patches(fake)) == 1
    (row,) = runs(conn)
    assert row["pages_upserted"] == 1 and row["gone_unchecked"] == 2


def test_a_page_written_that_fails_on_its_way_into_the_database_counts_as_written(
    conn: sqlite3.Connection, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    from trove.notion import NotionUnavailable

    for n in (1, 2):
        fake.put_page(DS, page(n, "Done"))

    def broken(*args, **kwargs):
        raise NotionUnavailable("relations could not be read")

    monkeypatch.setattr(passes, "write_through", broken)

    runner(conn, fake).tick()

    assert closed_start(fake, 1) == closed_start(fake, 2) == EDITED
    (row,) = runs(conn)
    assert row["ok"] == 1 and row["pages_upserted"] == 2 and row["gone_unchecked"] == 0


def test_a_failure_of_ours_in_the_writeback_shows_in_status_and_heartbeat(
    conn: sqlite3.Connection, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, caplog,
    tmp_path: Path,
) -> None:
    """A bug of ours or an answer of a shape we do not expect, not a TroveError:
    the tick ends and the export goes, the traceback in the log, and the
    failure is where a failed pass is: a `sync_runs` row that `status` shows
    and the heartbeat's down."""
    fake.put_page(DS, page(1, "Done"))

    def unexpected(*args, **kwargs):
        raise KeyError("status")

    monkeypatch.setattr(writeback, "_closed_without_date", unexpected)
    beats: list[tuple[bool, str]] = []

    def send(url: str | None, up: bool, why: str = "") -> bool:
        beats.append((up, why))
        return True

    monkeypatch.setattr(heartbeat, "send", send)
    spy = SpyExporter()
    clock = FakeClock(T0)
    r = Runner(conn, client_for(fake), settings_for(), clock=clock, sleep=clock.sleep,
               exporter=spy, heartbeat_url="http://127.0.0.1:9/beat")
    r.start()

    with caplog.at_level(logging.ERROR, logger="trove.sync"):
        assert r.tick() == "full"

    assert spy.calls == 1
    assert patches(fake) == []
    (record,) = [rec for rec in caplog.records if "writeback" in rec.getMessage()]
    assert record.exc_info is not None and record.exc_info[0] is KeyError
    assert beats == [(False, "writeback: KeyError: 'status'")]
    settings = replace(settings_for(), host=replace(settings_for().host,
                                                    db_path=tmp_path / "trove.db"))
    catalog = Catalog(settings, now=lambda: T0)
    try:
        runs_shown = Tools(catalog, Scenarios()).status()["sync_runs"]
    finally:
        catalog.close()
    (shown,) = [run for run in runs_shown if run["kind"] == "writeback"]
    assert shown["ok"] == 0 and shown["error"] == "KeyError: 'status'", shown


def test_a_database_error_on_the_way_in_is_not_swallowed(
    conn: sqlite3.Connection, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken database is no failure of Notion: it goes out and ends the process,
    as in every pass."""
    fake.put_page(DS, page(1, "Done"))
    runner(conn, fake, settings_for(replace(SOURCE, writeback_field=None))).tick()

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(passes, "write_through", broken)

    with pytest.raises(sqlite3.OperationalError):
        writeback.run(conn, client_for(fake), settings_for(), "2026-10-17T07:01:00.000Z")


def test_a_write_through_the_daemon_waits_for_the_page_the_write_back_fills(
    conn: sqlite3.Connection, fake: FakeNotion, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The write-back has read the page and not yet written its date: a write of that
    date through the daemon must not land in between and be overwritten."""
    fake.put_page(DS, page(1, "Done"))
    client = client_for(fake)
    settings = settings_for()
    passes.full_pass(conn, client, settings, SOURCE, db.stamp(T0))
    service = a_write_service(conn, client, settings, tmp_path)
    version = conn.execute("SELECT version FROM pages WHERE id = ?", (page_id(1),)).fetchone()[0]
    answers: list[dict] = []
    other = threading.Thread(target=lambda: answers.append(service.handle(
        {"op": "update_page", "profile": "editor", "caller": "test", "page_id": page_id(1),
         "expected_version": version, "properties": {"Closed At": {"start": "2026-10-10"}}},
        os.getuid())))
    send = client.patch_page

    def patch_page(pid: str, body: dict) -> dict:
        if threading.current_thread() is not other and other.ident is None:
            other.start()
            other.join(timeout=1)
        return send(pid, body)

    monkeypatch.setattr(client, "patch_page", patch_page)
    writeback.run(conn, client, settings, db.stamp(T0))
    other.join(timeout=30)

    (answer,) = answers
    # Its turn came after: the page had changed, and it is told so. Never "written"
    # and then overwritten.
    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert closed_start(fake, 1) == EDITED


def a_write_service(conn: sqlite3.Connection, client: NotionClient, settings: Settings,
                    tmp_path: Path, **more) -> WriteService:
    profiles = tmp_path / "profiles.toml"
    profiles.write_text('[profiles.editor]\nwrite = ["example_db"]\n')
    return WriteService(conn, client, settings,
                        ProfileStore(profiles, lambda: sources.names(conn, settings)),
                        accounts=accounts.Accounts(None), **more)


def test_the_write_back_takes_the_turn_of_writes_a_page_at_a_time(
    conn: sqlite3.Connection, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between two pages the turn is free: a write waiting for it is not kept out
    for the whole write-back."""
    for n in (1, 2, 3):
        fake.put_page(DS, page(n, "Done"))
    client = client_for(fake)
    settings = settings_for()
    passes.full_pass(conn, client, settings, SOURCE, db.stamp(T0))
    seen: list[str] = []
    fill, write_date = writeback._fill, writeback._write_date

    def free() -> bool:
        if not client.write_turn.acquire(0):
            return False
        client.write_turn.release()
        return True

    def each_page(*args, **kwargs) -> int:
        seen.append("free" if free() else "held")
        return fill(*args, **kwargs)

    def the_page(*args, **kwargs) -> int:
        seen.append(client.write_turn.holder or "")
        return write_date(*args, **kwargs)

    monkeypatch.setattr(writeback, "_fill", each_page)
    monkeypatch.setattr(writeback, "_write_date", the_page)
    writeback.run(conn, client, settings, db.stamp(T0))

    assert seen == ["free", writeback.WRITING_BACK] * 3
    assert [closed_start(fake, n) for n in (1, 2, 3)] == [EDITED] * 3


def test_a_write_kept_waiting_by_the_write_back_says_so(
    conn: sqlite3.Connection, fake: FakeNotion, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.put_page(DS, page(1, "Done"))
    fake.put_page(DS, page(2, "Done"))
    client = client_for(fake)
    settings = settings_for()
    passes.full_pass(conn, client, settings, SOURCE, db.stamp(T0))
    service = a_write_service(conn, client, settings, tmp_path, write_wait_s=0.05)
    version = conn.execute("SELECT version FROM pages WHERE id = ?", (page_id(2),)).fetchone()[0]
    answers: list[dict] = []
    send = client.patch_page

    def patch_page(pid: str, body: dict) -> dict:
        if not answers:
            answers.append(service.handle(
                {"op": "update_page", "profile": "editor", "caller": "test",
                 "page_id": page_id(2), "expected_version": version,
                 "properties": {"Closed At": {"start": "2026-10-10"}}}, os.getuid()))
        return send(pid, body)

    monkeypatch.setattr(client, "patch_page", patch_page)
    writeback.run(conn, client, settings, db.stamp(T0))

    (answer,) = answers
    assert answer["ok"] is False and answer["code"] == "busy", answer
    assert answer["error"] == ("busy: waited 0.05 s for the writes before it, the last of "
                               "them the sync's write-back of a page; nothing was written: "
                               "call again"), answer


# -- a write through the daemon goes before the write-back's next page --------------


def dates_written(fake: FakeNotion) -> list[tuple[str, str]]:
    """(page, date) of every PATCH of a date, in the order they came."""
    return [(path.rsplit("/", 1)[1], body["properties"]["wcls"]["date"]["start"])
            for path, body in patches(fake)]


def test_a_write_waiting_goes_right_after_the_page_the_write_back_is_on(
    conn: sqlite3.Connection, fake: FakeNotion, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in (1, 2, 3):
        fake.put_page(DS, page(n, "Done"))
    client = client_for(fake)
    settings = settings_for()
    passes.full_pass(conn, client, settings, SOURCE, db.stamp(T0))
    service = a_write_service(conn, client, settings, tmp_path)
    version = conn.execute("SELECT version FROM pages WHERE id = ?", (page_id(3),)).fetchone()[0]
    answers: list[dict] = []
    other = threading.Thread(target=lambda: answers.append(service.handle(
        {"op": "update_page", "profile": "editor", "caller": "test", "page_id": page_id(3),
         "expected_version": version, "properties": {"Closed At": {"start": "2026-10-10"}}},
        os.getuid())))
    send = client.patch_page

    def patch_page(pid: str, body: dict) -> dict:
        if threading.current_thread() is not other and other.ident is None:
            other.start()
            deadline = time.monotonic() + 5
            while client.write_turn.writes_waiting() == 0 and time.monotonic() < deadline:
                time.sleep(0.01)
        return send(pid, body)

    monkeypatch.setattr(client, "patch_page", patch_page)
    writeback.run(conn, client, settings, db.stamp(T0))
    other.join(timeout=30)

    assert answers[0]["ok"] is True, answers
    assert dates_written(fake) == [(page_id(1), EDITED), (page_id(3), "2026-10-10"),
                                   (page_id(2), EDITED)]


def test_with_no_write_waiting_the_write_back_writes_every_page_in_a_row(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    for n in (1, 2, 3):
        fake.put_page(DS, page(n, "Done"))
    client = client_for(fake)
    settings = settings_for()
    passes.full_pass(conn, client, settings, SOURCE, db.stamp(T0))

    writeback.run(conn, client, settings, db.stamp(T0))

    assert dates_written(fake) == [(page_id(n), EDITED) for n in (1, 2, 3)]


def test_the_write_back_does_not_wait_for_the_write_of_a_body(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    fake.put_page(DS, page(1, "Done"))
    client = client_for(fake)
    settings = settings_for()
    passes.full_pass(conn, client, settings, SOURCE, db.stamp(T0))
    assert client.body_turn.acquire(0)  # a write of a body, under way
    try:
        writeback.run(conn, client, settings, db.stamp(T0))
    finally:
        client.body_turn.release()

    assert dates_written(fake) == [(page_id(1), EDITED)]


def test_the_write_back_goes_before_a_trash_that_waits_for_the_write_of_a_body(
    conn: sqlite3.Connection, fake: FakeNotion, tmp_path: Path
) -> None:
    """A write that takes both turns stands in the line of the write-back only once it
    has the turn of bodies."""
    fake.put_page(DS, page(1, "Done"))
    client = client_for(fake)
    settings = settings_for()
    passes.full_pass(conn, client, settings, SOURCE, db.stamp(T0))
    service = a_write_service(conn, client, settings, tmp_path)
    trash = threading.Thread(target=lambda: service.handle(
        {"op": "trash_page", "profile": "editor", "caller": "test", "page_id": page_id(1)},
        os.getuid()))
    assert client.body_turn.acquire(0)  # a write of a body, under way
    try:
        trash.start()
        deadline = time.monotonic() + 5
        while client.body_turn.writes_waiting() == 0:
            assert time.monotonic() < deadline, "the trash never waited"
            time.sleep(0.01)
        writeback.run(conn, client, settings, db.stamp(T0))
        assert trash.is_alive()
    finally:
        client.body_turn.release()
        trash.join(timeout=30)

    assert dates_written(fake) == [(page_id(1), EDITED)]


def test_a_stop_while_the_write_back_waits_for_its_turn_ends_it_at_once(
    conn: sqlite3.Connection, fake: FakeNotion
) -> None:
    fake.put_page(DS, page(1, "Done"))
    stop = threading.Event()
    client = NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url,
                          sleep=lambda s: None, stop=stop)
    settings = settings_for()
    passes.full_pass(conn, client, settings, SOURCE, db.stamp(T0))
    assert client.write_turn.acquire(1)  # a write through the daemon, under way
    timer = threading.Timer(0.3, stop.set)
    timer.start()
    began = time.monotonic()
    try:
        writeback.run(conn, client, settings, db.stamp(T0))
    finally:
        timer.cancel()
        client.write_turn.release()

    assert time.monotonic() - began < 2
    assert patches(fake) == []
