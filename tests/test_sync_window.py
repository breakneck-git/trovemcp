"""The entries window: a full pass reads only the last days and cuts older rows.

The window starts at local midnight `window_days` ago in the configured zone,
today's unfinished day included. A row older than the window is deleted,
not marked gone; a row without `Start` is always in. Notion is the fake on
127.0.0.1. Every id and value is invented.
"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest
from db_fixtures import host_settings, upsert_one
from fake_notion import FakeNotion
from support import client_for

from trove import db
from trove.settings import Source, SyncSettings
from trove.sync import passes, write
from trove.sync.pages import by_id

DS = "00000000-0000-4000-8000-0000000000e1"
START = "strt"
PLUS2 = timezone(timedelta(hours=2))
# 09:00 on 17.10 in +02:00: the window starts at 2026-10-10T00:00+02:00.
NOW = "2026-10-17T07:00:00.000Z"
WINDOW_UTC = "2026-10-09T22:00:00.000Z"
# A week earlier: the window then starts at 2026-10-03T00:00+02:00.
EARLIER = "2026-10-10T07:00:00.000Z"

ENTRIES = Source(name="checkins", data_source_id=DS, window_field=START, window_days=7)
SETTINGS = host_settings(ENTRIES, sync=SyncSettings(timezone="+02:00"))


def page_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def make_entry(n: int, start: str | None) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": "2026-10-16T10:00:00.000Z",
        "properties": {
            "Name": {
                "id": "title",
                "type": "title",
                "title": [{"type": "text", "text": {"content": f"Entry {n}", "link": None},
                           "annotations": {}, "plain_text": f"Entry {n}"}],
            },
            "Start": {
                "id": START,
                "type": "date",
                "date": {"start": start, "end": None, "time_zone": None} if start else None,
            },
        },
    }


def window_schema() -> dict:
    return {
        "Name": {"id": "title", "name": "Name", "type": "title", "title": {}},
        "Start": {"id": START, "name": "Start", "type": "date", "date": {}},
    }


@pytest.fixture
def fake():
    with FakeNotion() as fake:
        # The window field must be in the schema as a date, or nothing is cut.
        fake.add_source(DS, {"title": [], "properties": window_schema()})
        yield fake


def run_full(fake: FakeNotion, conn, now: str) -> write.RunCounters:
    return passes.full_pass(conn, client_for(fake), SETTINGS, ENTRIES, now)


def stored_ids(conn) -> set[str]:
    return {row[0] for row in conn.execute("SELECT id FROM pages")}


def state(conn) -> dict:
    return dict(conn.execute("SELECT * FROM sync_state WHERE collection='checkins'").fetchone())


def last_run(conn) -> dict:
    return dict(conn.execute("SELECT * FROM sync_runs ORDER BY id DESC").fetchone())


def query_filters(fake: FakeNotion) -> list[dict | None]:
    return [body.get("filter") for method, path, body, _ in fake.requests
            if method == "POST" and path.endswith("/query")]


def page_gets(fake: FakeNotion) -> list[str]:
    return [path.rsplit("/", 1)[1] for method, path, *_ in fake.requests
            if method == "GET" and path.startswith("/v1/pages/")]


def test_window_start_includes_today() -> None:
    now = datetime(2026, 10, 17, 10, 0, tzinfo=PLUS2)

    assert passes.window_start(now, PLUS2, 7) == datetime(2026, 10, 10, tzinfo=PLUS2)


def test_window_start_uses_config_tz_not_host(fake, conn, monkeypatch) -> None:
    # The host is on UTC, as a server often is: 22:30 on 16.10 there is 00:30 on 17.10
    # in +02:00, so the window still starts on 10.10 by the configured zone.
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        now = datetime(2026, 10, 16, 22, 30, tzinfo=UTC)
        assert passes.window_start(now, PLUS2, 7) == datetime(2026, 10, 10, tzinfo=PLUS2)

        fake.put_page(DS, make_entry(1, "2026-10-12"))
        run_full(fake, conn, "2026-10-16T22:30:00.000Z")
    finally:
        monkeypatch.undo()
        time.tzset()

    (flt,) = query_filters(fake)
    assert flt == passes.window_filter(START, datetime(2026, 10, 10, tzinfo=PLUS2))
    assert flt["or"][0]["date"]["on_or_after"] == "2026-10-10T00:00:00+02:00"
    assert state(conn)["window_start"] == WINDOW_UTC


def test_old_rows_pruned_not_gone(fake, conn) -> None:
    fake.put_page(DS, make_entry(1, "2026-10-05"))
    fake.put_page(DS, make_entry(2, "2026-10-12T09:30:00.000+02:00"))
    run_full(fake, conn, EARLIER)
    assert stored_ids(conn) == {page_id(1), page_id(2)}
    rev = state(conn)["data_rev"]

    counters = run_full(fake, conn, NOW)

    assert stored_ids(conn) == {page_id(2)}
    assert counters.pages_pruned == 1 and counters.pages_gone == 0
    run = last_run(conn)
    assert (run["pages_pruned"], run["pages_gone"], run["ok"]) == (1, 0, 1)
    # Out of the window is not deleted: nobody asked Notion about it.
    assert page_gets(fake) == []
    st = state(conn)
    assert st["data_rev"] == rev + 1
    assert st["pages_live"] == 1
    assert st["window_start"] == WINDOW_UTC


def test_each_collection_is_cut_by_its_own_days(fake, conn) -> None:
    other_ds = "00000000-0000-4000-8000-0000000000e2"
    fake.add_source(other_ds, {"title": [], "properties": {
        "Start": {"id": START, "name": "Start", "type": "date", "date": {}}}})
    longer = Source(name="visits", data_source_id=other_ds, window_field=START, window_days=30)
    settings = replace(SETTINGS, sources=(ENTRIES, longer))
    for n, ds in ((1, DS), (11, other_ds)):
        fake.put_page(ds, make_entry(n, "2026-10-12"))
        fake.put_page(ds, make_entry(n + 1, "2026-09-20"))
        fake.put_page(ds, make_entry(n + 2, "2026-08-01"))

    for source in settings.sources:
        passes.full_pass(conn, client_for(fake), settings, source, NOW)

    assert stored_ids(conn) == {page_id(1), page_id(11), page_id(12)}
    starts = dict(conn.execute("SELECT collection, window_start FROM sync_state").fetchall())
    assert starts["checkins"] == WINDOW_UTC
    assert starts["visits"] == "2026-09-16T22:00:00.000Z"


@pytest.mark.parametrize("at", ["clear_window", "write_run"])
def test_the_window_is_cleared_with_the_success_or_not_at_all(
    fake, conn, monkeypatch, at: str
) -> None:
    """An interrupt at clearing the window of a source now kept whole, or at the
    journal's row, the last of the transaction: the mark of the pass and the cleared
    window are there together or not at all."""
    fake.put_page(DS, make_entry(1, "2026-10-12"))
    run_full(fake, conn, EARLIER)
    before = state(conn)
    assert before["window_start"] is not None

    def interrupted(*args) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(write, at, interrupted)
    whole = replace(ENTRIES, window_field=None, window_days=None)
    with pytest.raises(KeyboardInterrupt):
        passes.full_pass(
            conn, client_for(fake), replace(SETTINGS, sources=(whole,)), whole, NOW)

    after = state(conn)
    assert after["full_success_at"] == before["full_success_at"] == EARLIER
    assert after["window_start"] == before["window_start"]


def test_rows_without_start_never_pruned(fake, conn) -> None:
    fake.put_page(DS, make_entry(1, None))
    fake.put_page(DS, make_entry(2, "2026-10-12"))
    run_full(fake, conn, EARLIER)

    counters = run_full(fake, conn, "2026-11-30T07:00:00.000Z")

    # Asked for in every listing, and kept even when everything else ages out.
    for flt in query_filters(fake):
        assert flt is not None
        assert {"property": START, "date": {"is_empty": True}} in flt["or"]
    assert stored_ids(conn) == {page_id(1)}
    assert counters.pages_pruned == 1 and counters.pages_gone == 0


def test_date_only_start_compared_in_local_tz(fake, conn) -> None:
    def props(start: str | None) -> dict:
        return by_id(make_entry(0, start)["properties"])

    # A bare date is local midnight of that date, not UTC midnight.
    assert write.start_of(props("2026-10-10"), START, PLUS2) == datetime(
        2026, 10, 10, tzinfo=PLUS2
    )
    moment = write.start_of(props("2026-10-09T23:30:00.000+00:00"), START, PLUS2)
    assert moment == datetime(2026, 10, 9, 23, 30, tzinfo=UTC)
    assert write.start_of(props(None), START, PLUS2) is None

    fake.put_page(DS, make_entry(1, "2026-10-10"))
    fake.put_page(DS, make_entry(2, "2026-10-09"))
    run_full(fake, conn, EARLIER)

    counters = run_full(fake, conn, NOW)

    assert stored_ids(conn) == {page_id(1)}
    assert counters.pages_pruned == 1


def test_window_gone_only_inside_window(fake, conn) -> None:
    fake.put_page(DS, make_entry(1, "2026-10-12"))  # stays
    fake.put_page(DS, make_entry(2, "2026-10-13"))  # deleted in Notion
    fake.put_page(DS, make_entry(3, "2026-10-05"))  # ages out of the window
    fake.put_page(DS, make_entry(4, None))  # never ages
    run_full(fake, conn, EARLIER)

    fake.trash(page_id(2))
    counters = run_full(fake, conn, NOW)

    gone = {row[0] for row in conn.execute("SELECT id FROM pages WHERE gone_at IS NOT NULL")}
    assert gone == {page_id(2)}
    assert stored_ids(conn) == {page_id(1), page_id(2), page_id(4)}
    # Only the row inside the window was a candidate; the old one was never read.
    assert page_gets(fake) == [page_id(2)]
    assert (counters.pages_gone, counters.pages_pruned) == (1, 1)


def test_unreadable_start_is_kept(fake, conn) -> None:
    # A date that cannot be read has no known age: it is never cut.
    fake.put_page(DS, make_entry(1, "2026-10-12"))
    run_full(fake, conn, EARLIER)
    row = conn.execute("SELECT props_json FROM pages").fetchone()
    props = json.loads(row["props_json"])
    props[START]["date"]["start"] = "not a date"
    conn.execute("UPDATE pages SET props_json=?", (json.dumps(props),))

    assert write.prune_window(
        conn, ENTRIES, START, datetime(2026, 11, 1, tzinfo=PLUS2), PLUS2, NOW
    ) == 0
    assert stored_ids(conn) == {page_id(1)}


def test_start_moved_before_window_is_pruned_via_get(fake, conn) -> None:
    # Stored with a Start in the window; in Notion it was moved before it, so the
    # listing leaves it out and reading it by id shows it left the window.
    fake.put_page(DS, make_entry(1, "2026-10-12"))
    fake.put_page(DS, make_entry(2, "2026-10-13"))
    run_full(fake, conn, EARLIER)
    rev = state(conn)["data_rev"]

    fake.put_page(DS, make_entry(1, "2026-10-05"))
    counters = run_full(fake, conn, NOW)

    assert stored_ids(conn) == {page_id(2)}
    assert page_gets(fake) == [page_id(1)]
    assert (counters.pages_pruned, counters.pages_gone) == (1, 0)
    assert (counters.gone_refuted, counters.gone_unchecked) == (0, 0)
    run = last_run(conn)
    assert (run["pages_pruned"], run["pages_gone"], run["gone_refuted"]) == (1, 0, 0)
    st = state(conn)
    assert st["data_rev"] == rev + 1
    assert st["pages_live"] == 1


@pytest.mark.parametrize("start", ["2026-10-12", None, ""])
def test_start_still_in_window_is_refuted(fake, conn, start) -> None:
    fake.put_page(DS, make_entry(1, start))
    run_full(fake, conn, EARLIER)

    fake.hide(page_id(1))  # out of the listing, live and in the window by id
    counters = run_full(fake, conn, NOW)

    assert stored_ids(conn) == {page_id(1)}
    assert conn.execute("SELECT gone_at FROM pages").fetchone()[0] is None
    assert (counters.gone_refuted, counters.pages_pruned, counters.pages_gone) == (1, 0, 0)


def test_unreadable_start_read_by_id_is_refuted_not_cut(fake, conn) -> None:
    # A Start nobody can read has no age, as an empty one has: it counts as inside
    # the window, so the page out of the listing is kept.
    fake.put_page(DS, make_entry(1, "2026-10-12"))
    fake.put_page(DS, make_entry(2, "2026-10-13"))
    run_full(fake, conn, EARLIER)

    fake.put_page(DS, make_entry(1, "not a date"))
    fake.hide(page_id(1))
    counters = run_full(fake, conn, NOW)

    assert stored_ids(conn) == {page_id(1), page_id(2)}
    assert page_gets(fake) == [page_id(1)]
    assert (counters.gone_refuted, counters.pages_pruned, counters.pages_gone) == (1, 0, 0)


def test_start_on_the_window_edge_read_by_id_is_refuted(fake, conn) -> None:
    # The window opens at 2026-10-10T00:00+02:00: a Start at that moment is inside.
    fake.put_page(DS, make_entry(1, "2026-10-12"))
    run_full(fake, conn, EARLIER)

    fake.put_page(DS, make_entry(1, "2026-10-10"))
    fake.hide(page_id(1))
    counters = run_full(fake, conn, NOW)

    assert stored_ids(conn) == {page_id(1)}
    assert (counters.gone_refuted, counters.pages_pruned, counters.pages_gone) == (1, 0, 0)


def test_trashed_page_with_start_before_window_is_gone_not_cut(fake, conn) -> None:
    fake.put_page(DS, make_entry(1, "2026-10-12"))
    run_full(fake, conn, EARLIER)

    fake.put_page(DS, make_entry(1, "2026-10-05"))
    fake.trash(page_id(1))
    counters = run_full(fake, conn, NOW)

    gone = {row[0] for row in conn.execute("SELECT id FROM pages WHERE gone_at IS NOT NULL")}
    assert gone == {page_id(1)}
    assert (counters.pages_gone, counters.pages_pruned, counters.gone_refuted) == (1, 0, 0)


def test_a_page_put_back_into_the_window_while_it_is_checked_is_not_cut(
    fake, conn, monkeypatch
) -> None:
    """The check reads the page before the window, the daemon gives it a date in the window
    and writes the row: what the check read is older than the row. The page beside it, which
    nobody wrote, is cut."""
    for n in (1, 2):
        fake.put_page(DS, make_entry(n, "2026-10-12"))
    run_full(fake, conn, EARLIER)
    for n in (1, 2):
        fake.put_page(DS, make_entry(n, "2026-10-05"))
    client, daemon = client_for(fake), client_for(fake)
    read = client.get_page

    def put_back(page: str) -> dict:
        found = read(page)
        if page == page_id(1):
            fake.put_page(DS, make_entry(1, "2026-10-16"))
            passes.write_through(conn, daemon, SETTINGS, ENTRIES, {}, daemon.get_page(page),
                                 daemon.received_at(), None)
        return found

    monkeypatch.setattr(client, "get_page", put_back)
    counters = passes.full_pass(conn, client, SETTINGS, ENTRIES, NOW)

    assert stored_ids(conn) == {page_id(1)}
    assert counters.pages_pruned == 1


def test_a_page_the_check_did_not_know_is_not_cut_by_it(conn) -> None:
    """`held` names the rows as they were when the check began: one it lacks was written
    since."""
    write.ensure_source(conn, ENTRIES, None)
    page = make_entry(1, "2026-10-16")
    upsert_one(conn, ENTRIES, page, by_id(page["properties"]), "v", None, NOW)

    assert write.prune_ids(conn, ENTRIES, [page_id(1)], NOW, held={}) == 0
    assert write.mark_gone(conn, ENTRIES, [page_id(1)], NOW, held={}) == 0
    held = {page_id(1): db.stamp(datetime.fromisoformat(NOW))}
    assert write.prune_ids(conn, ENTRIES, [page_id(1)], NOW, held=held) == 1
