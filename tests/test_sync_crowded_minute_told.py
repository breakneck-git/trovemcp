"""What the README says of a database with more rows created in one minute than a query gives:
edits come with the full passes alone, a row past the limit stays as it was, and the answers
say `stale` for as long, through a refusal of Notion and a restart too."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from fake_notion import FakeNotion
from support import FakeClock
from test_sync_runner import DS_A, DS_B, LOANS, T0, loan, make_runner, settings_for

from trove import db
from trove.catalog import Catalog
from trove.server import Tools
from trove.sync import write

CROWDED = db.stamp(T0)
BEFORE = db.stamp(T0 - timedelta(days=9))
FIELDS = {"Name": {"id": "title", "name": "Name", "type": "title", "title": {}},
          "Fee": {"id": "pts", "name": "Fee", "type": "number", "number": {}}}


def put(fake, n, fee, *, created, edited):
    fake.put_page(DS_A, {**loan(n, edited=edited), "created_time": created, "properties": {
        "Fee": {"id": "pts", "type": "number", "number": fee}}})


def fee(conn, n):
    row = conn.execute("SELECT props_json FROM pages WHERE id = ?", (loan(n)["id"],)).fetchone()
    return None if row is None else json.loads(row[0])["pts"]["number"]


def freshness(conn, clock):
    path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    settings = settings_for(LOANS)
    catalog = Catalog(
        replace(settings, host=replace(settings.host, db_path=path)), now=lambda: clock.now)
    try:
        return Tools(catalog).query("loans")["freshness"]
    finally:
        catalog.close()


@pytest.mark.parametrize("then", ["nothing", "a refusal", "a restart"])
def test_a_crowded_minute_keeps_the_answers_stale(conn, then):
    with FakeNotion() as fake:
        fake.add_source(DS_A, {"title": [], "properties": FIELDS})
        fake.add_source(DS_B, {"title": [], "properties": {}})
        clock = FakeClock(T0)
        put(fake, 1, 0, created=BEFORE, edited=BEFORE)
        put(fake, 19, 0, created=CROWDED, edited=CROWDED)
        runner = make_runner(conn, fake, clock, settings_for(LOANS))
        runner.start()
        runner.tick()  # read whole, before the import

        def ticks(seconds):
            for _ in range(seconds // 15):
                clock.advance(15)
                runner.tick()
                assert freshness(conn, clock)["stale"]

        for n in range(10, 18):
            put(fake, n, 0, created=CROWDED, edited=CROWDED)
        fake.limit_results(DS_A, 3)
        ticks(1200)
        edited = db.stamp(clock.now.replace(second=0))
        put(fake, 1, 5, created=BEFORE, edited=edited)
        put(fake, 19, 7, created=CROWDED, edited=edited)
        if then == "a refusal":
            fake.fail(r"/query$", 403, times=1)
        if then == "a restart":
            with write.transaction(conn):
                write.record_process_stop(conn, db.stamp(clock.now))
            runner = make_runner(conn, fake, clock, settings_for(LOANS))
            runner.start()
            assert freshness(conn, clock)["stale"]
        ticks(2100)

        assert fee(conn, 1) == 5  # with a full pass
        assert fee(conn, 19) == 0  # past the limit: as it was
        assert fee(conn, 17) is None  # past the limit: not there
        assert "created in the minute" in freshness(conn, clock)["warning"]
