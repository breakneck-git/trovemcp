"""An incremental pass of one collection.

It asks Notion for the pages edited since the start of the last successful pass,
less the overlap; a page already stored with the same `version` and
`last_edited_time` is not written again, its `synced_at` left as it was. The success mark moves only
after the whole collection was read; a pass that changed nothing adds its
counters to the hour's `incremental_idle` row. Deletions and the window's cut
belong to the full pass alone. Notion is the fake on 127.0.0.1 and the
database a fresh file per test. Every id and value is invented.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace

import pytest
from db_fixtures import host_settings
from fake_notion import FakeNotion
from interrupting import Interrupting
from support import client_for

from trove import db
from trove.notion import NotionHTTPError, NotionUnavailable
from trove.settings import Settings, Source, SyncSettings
from trove.sync import passes, write

DS = "00000000-0000-4000-8000-0000000000c1"
DS_LOG = "00000000-0000-4000-8000-0000000000c2"
DS_OTHER = "00000000-0000-4000-8000-0000000000c3"
START = "strt"
REL = "rel"

# 09:00 on 17.10 in +02:00: the window starts at 2026-10-10T00:00+02:00.
T0 = "2026-10-17T07:00:00.000Z"
T1 = "2026-10-17T07:01:00.000Z"
T2 = "2026-10-17T07:02:00.000Z"
EARLIER = "2026-10-10T07:00:00.000Z"
OLD_EDIT = "2026-10-16T10:00:00.000Z"

LOANS = Source(name="loans", data_source_id=DS)
ENTRIES = Source(name="checkins", data_source_id=DS_LOG, window_field=START, window_days=7)
OTHER = Source(name="other", data_source_id=DS_OTHER)
SETTINGS = host_settings(
    LOANS,
    ENTRIES,
    OTHER,
    sync=SyncSettings(overlap_s=120, timezone="+02:00"),
    role="primary",
)

TITLE = {"id": "title", "name": "Name", "type": "title", "title": {}}
LOG_SCHEMA = {"Name": TITLE, "Start": {"id": START, "name": "Start", "type": "date", "date": {}}}


def page_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def target_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{500_000 + n:012d}"


def title(n: int) -> dict:
    return {"id": "title", "type": "title",
            "title": [{"type": "text", "text": {"content": f"Row {n}", "link": None},
                       "annotations": {}, "plain_text": f"Row {n}"}]}


def loan(n: int, edited: str = OLD_EDIT, points: int | None = None) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": edited,
        "properties": {
            "Name": title(n),
            "Fee": {"id": "pts", "type": "number", "number": n if points is None else points},
        },
    }


def entry(n: int, start: str) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": OLD_EDIT,
        "properties": {
            "Name": title(n),
            "Start": {"id": START, "type": "date",
                      "date": {"start": start, "end": None, "time_zone": None}},
        },
    }


@pytest.fixture
def fake():
    with FakeNotion() as fake:
        fake.add_source(DS, {"title": [], "properties": {}})
        fake.add_source(DS_LOG, {"title": [], "properties": dict(LOG_SCHEMA)})
        fake.add_source(DS_OTHER, {"title": [], "properties": {}})
        yield fake


def state(conn, collection: str = "loans") -> dict:
    return dict(conn.execute(
        "SELECT * FROM sync_state WHERE collection=?", (collection,)
    ).fetchone())


def runs(conn, kind: str | None = None) -> list[dict]:
    rows = [dict(r) for r in conn.execute("SELECT * FROM sync_runs ORDER BY id")]
    return [r for r in rows if kind is None or r["kind"] == kind]


def query_filters(fake: FakeNotion, mark: int = 0) -> list[dict]:
    return [body.get("filter") for method, path, body, _ in fake.requests[mark:]
            if method == "POST" and path.endswith("/query")]


def item_requests(fake: FakeNotion, mark: int = 0) -> int:
    return sum(1 for _m, path, *_ in fake.requests[mark:] if "/properties/" in path)


def at(seconds: int) -> str:
    """T0 plus `seconds`, in the database's time format."""
    minutes, secs = divmod(seconds, 60)
    return f"2026-10-17T07:{minutes:02d}:{secs:02d}.000Z"


def test_filter_lower_bound_is_last_success_minus_overlap(fake, conn) -> None:
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)

    mark = len(fake.requests)
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)
    # Only the full pass has succeeded: the bound is its start less 2 minutes.
    assert query_filters(fake, mark) == [
        {"timestamp": "last_edited_time",
         "last_edited_time": {"on_or_after": "2026-10-17T06:58:00.000Z"}}
    ]
    assert state(conn)["success_at"] == T1

    mark = len(fake.requests)
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T2)
    # The later of the two marks wins: the incremental one at T1.
    assert query_filters(fake, mark) == [
        {"timestamp": "last_edited_time",
         "last_edited_time": {"on_or_after": "2026-10-17T06:59:00.000Z"}}
    ]


def test_no_baseline_raises(fake, conn) -> None:
    fake.put_page(DS, loan(1))
    with pytest.raises(passes.NoBaseline):
        passes.incremental_pass(conn, client_for(fake), SETTINGS, LOANS, T0)
    assert fake.requests == []
    assert conn.execute("SELECT count(*) FROM pages").fetchone()[0] == 0
    assert runs(conn) == []


def test_same_page_in_nine_responses_completes_once(fake, conn) -> None:
    # One edit, polled every 15 s, comes back in 9 passes running (2 min / 15 s).
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    page = loan(1, edited="2026-10-17T07:00:00.000Z")
    page["properties"]["Rel"] = {
        "id": REL, "type": "relation",
        "relation": [{"id": target_id(n)} for n in range(25)], "has_more": True,
    }
    fake.put_page(DS, page)
    fake.put_property_items(page_id(1), REL, [
        {"object": "property_item", "id": REL, "type": "relation",
         "relation": {"id": target_id(n)}}
        for n in range(250)
    ])

    mark = len(fake.requests)
    passes.incremental_pass(conn, client, SETTINGS, LOANS, at(15))
    first = item_requests(fake, mark)
    rev = state(conn)["data_rev"]

    mark = len(fake.requests)
    for k in range(2, 10):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, at(15 * k))

    assert first == 3  # 250 elements, 100 to a request
    assert item_requests(fake, mark) == 0
    assert len(query_filters(fake, mark)) == 8  # the page was listed every time
    row = conn.execute("SELECT * FROM pages WHERE id=?", (page_id(1),)).fetchone()
    assert row["synced_at"] == at(15)  # written once, listed as stored since
    assert row["incomplete_json"] is None
    assert '"has_more":false' in row["props_json"]
    assert state(conn)["data_rev"] == rev
    assert state(conn)["success_at"] == at(135)
    assert len(runs(conn, "incremental")) == 1


def test_success_mark_only_after_whole_collection(fake, conn) -> None:
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)
    for n in range(1, 151):
        fake.put_page(DS, loan(n, edited="2026-10-17T07:01:30.000Z"))
    # The second cursor answers 500 past every retry.
    fake.fail(r"/query$", 500, times=3, after=1)  # every attempt of the client

    with pytest.raises(NotionUnavailable):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, T2)

    st = state(conn)
    assert st["success_at"] == T1
    assert st["attempt_at"] == T2 and st["attempt_kind"] == "incremental"
    assert st["attempt_error"]
    # What was read before the failure stays: each page is its own transaction.
    assert conn.execute("SELECT count(*) FROM pages").fetchone()[0] == 100
    (failed,) = [r for r in runs(conn, "incremental") if r["started_at"] == T2]
    assert failed["ok"] == 0 and failed["error"]
    assert failed["pages_read"] == 100

    passes.incremental_pass(conn, client, SETTINGS, LOANS, at(180))
    st = state(conn)
    assert (st["success_at"], st["attempt_error"]) == (at(180), None)
    assert conn.execute("SELECT count(*) FROM pages").fetchone()[0] == 150


def test_pages_of_a_failed_pass_with_no_relation_are_not_marked(
    fake, conn, monkeypatch
) -> None:
    # A collection whose schema has no relation: the pages a failed pass wrote
    # have no other side, take no place under the limit and wait for nothing.
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)
    for n in range(1, 151):
        fake.put_page(DS, loan(n, edited="2026-10-17T07:01:30.000Z"))
    real = write.upsert_pages

    def failing(conn, source, rows, *args, **kwargs):
        if any(r.page["id"] == page_id(150) for r in rows):
            raise sqlite3.OperationalError("disk I/O error")
        return real(conn, source, rows, *args, **kwargs)

    monkeypatch.setattr(write, "upsert_pages", failing)
    with pytest.raises(sqlite3.OperationalError):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, T2)
    monkeypatch.undo()

    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, at(180))

    assert counters.rel_deferred == 0
    assert conn.execute("SELECT count(*) FROM pages").fetchone()[0] == 150


@pytest.mark.parametrize(
    ("exc", "error"),
    [(sqlite3.OperationalError("disk I/O error"), "OperationalError: disk I/O error"),
     (KeyboardInterrupt(), "KeyboardInterrupt")],
    ids=["db_error", "interrupt"],
)
def test_pass_whose_end_fails_to_write_records_the_failure(
    fake, conn, monkeypatch, exc, error
) -> None:
    # The end did not commit: the pass is a failure, its end written again.
    # A clean pass before it leaves success_at set, so only its value, not its
    # presence, can tell whether this pass's end committed.
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    fake.put_page(DS, loan(1, edited="2026-10-17T07:00:30.000Z"))
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)
    fake.put_page(DS, loan(2, edited="2026-10-17T07:01:30.000Z"))

    real = write.write_run
    calls = []

    def fails_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise exc
        return real(*args, **kwargs)

    monkeypatch.setattr(write, "write_run", fails_once)
    with pytest.raises(type(exc)):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, T2)

    st = state(conn)
    assert (st["attempt_at"], st["attempt_error"]) == (T2, error)
    assert st["success_at"] == T1
    clean, failed = runs(conn, "incremental")
    assert (clean["started_at"], clean["ok"]) == (T1, 1)
    assert (failed["started_at"], failed["ok"], failed["error"]) == (T2, 0, error)
    assert not conn.in_transaction


def interrupt_after_the_end(monkeypatch, conn, writer: str) -> Interrupting:
    """`conn`, interrupted right after the COMMIT of the transaction in which
    the pass's end calls `write.<writer>`."""
    interrupted = Interrupting(conn, "COMMIT", nth=0)
    real = getattr(write, writer)

    def arming(*args, **kwargs):
        interrupted.arm()
        return real(*args, **kwargs)

    monkeypatch.setattr(write, writer, arming)
    return interrupted


def test_pass_interrupted_right_after_its_end_stays_as_written(fake, conn, monkeypatch) -> None:
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    fake.put_page(DS, loan(1, edited="2026-10-17T07:00:30.000Z"))
    interrupted = interrupt_after_the_end(monkeypatch, conn, "write_run")

    with pytest.raises(KeyboardInterrupt):
        passes.incremental_pass(interrupted.connection, client, SETTINGS, LOANS, T1)

    # The end committed: the pass took place as written, and nothing is written twice.
    st = state(conn)
    assert (st["attempt_at"], st["attempt_error"], st["success_at"]) == (T1, None, T1)
    (run,) = runs(conn, "incremental")
    assert (run["ok"], run["error"], run["pages_upserted"]) == (1, None, 1)
    assert not conn.in_transaction


def test_idle_pass_interrupted_right_after_its_end_counts_once(fake, conn, monkeypatch) -> None:
    fake.put_page(DS, loan(1))  # edited a day ago: no incremental pass lists it
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)
    interrupted = interrupt_after_the_end(monkeypatch, conn, "add_to_hour")

    with pytest.raises(KeyboardInterrupt):
        passes.incremental_pass(interrupted.connection, client, SETTINGS, LOANS, T2)

    st = state(conn)
    assert (st["attempt_at"], st["attempt_error"], st["success_at"]) == (T2, None, T2)
    # Two idle passes of one request each, folded into the hour's row once.
    (idle,) = runs(conn, "incremental_idle")
    assert (idle["ok"], idle["requests"]) == (1, 2)
    assert runs(conn, "incremental") == []
    assert not conn.in_transaction


def test_idle_passes_fold_into_hour_row(fake, conn) -> None:
    for n in range(1, 4):
        fake.put_page(DS, loan(n))  # edited a day ago: no pass after T0 lists them
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    full = runs(conn, "full")

    for moment in (at(60), at(300), at(600), at(840)):
        passes.incremental_pass(conn, client, SETTINGS, LOANS, moment)

    assert runs(conn, "full") == full
    assert runs(conn, "incremental") == []
    (idle,) = runs(conn, "incremental_idle")
    assert (idle["collection"], idle["started_at"], idle["ok"]) == ("loans", T0, 1)
    assert idle["requests"] == 4
    assert idle["pages_read"] == 0 and idle["pages_upserted"] == 0
    assert idle["error"] is None
    assert state(conn)["success_at"] == at(840)

    # The next hour has a row of its own.
    passes.incremental_pass(conn, client, SETTINGS, LOANS, "2026-10-17T08:00:10.000Z")
    hours = [r["started_at"] for r in runs(conn, "incremental_idle")]
    assert hours == [T0, "2026-10-17T08:00:00.000Z"]


def test_entries_incremental_filter_and_window(fake, conn) -> None:
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, ENTRIES, T0)

    mark = len(fake.requests)
    passes.incremental_pass(conn, client, SETTINGS, ENTRIES, T1)

    (flt,) = query_filters(fake, mark)
    assert flt == {"and": [
        {"timestamp": "last_edited_time",
         "last_edited_time": {"on_or_after": "2026-10-17T06:58:00.000Z"}},
        {"or": [
            {"property": START, "date": {"on_or_after": "2026-10-10T00:00:00+02:00"}},
            {"property": START, "date": {"is_empty": True}},
        ]},
    ]}


def test_incremental_marks_nothing_gone_and_cuts_nothing(fake, conn) -> None:
    # Deletions and the window's cut belong to the full pass alone.
    for n in range(1, 4):
        fake.put_page(DS, loan(n))
    fake.put_page(DS_LOG, entry(11, "2026-10-12"))
    fake.put_page(DS_LOG, entry(12, "2026-10-05"))  # in the window on EARLIER only
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    passes.full_pass(conn, client, SETTINGS, ENTRIES, EARLIER)
    fake.trash(page_id(1))
    fake.delete(page_id(2))

    mark = len(fake.requests)
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)
    passes.incremental_pass(conn, client, SETTINGS, ENTRIES, T1)

    assert [m for m, path, *_ in fake.requests[mark:]
            if m == "GET" and path.startswith("/v1/pages/")] == []
    gone = conn.execute("SELECT count(*) FROM pages WHERE gone_at IS NOT NULL").fetchone()[0]
    assert gone == 0
    ids = {r[0] for r in conn.execute("SELECT id FROM pages")}
    assert {page_id(1), page_id(2), page_id(3), page_id(11), page_id(12)} <= ids
    assert state(conn, "checkins")["window_start"] == "2026-10-02T22:00:00.000Z"


def test_window_field_gone_since_the_schema_was_read(fake, conn) -> None:
    # Notion refuses the window filter: the schema is read again and the pass
    # asks by the edit time alone; the collection does not fail.
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, ENTRIES, T0)
    fake.set_schema(DS_LOG, {"Name": TITLE})

    mark = len(fake.requests)
    for moment in (T1, T2, at(180)):
        passes.incremental_pass(conn, client, SETTINGS, ENTRIES, moment)

    st = state(conn, "checkins")
    assert st["attempt_error"] is None and st["success_at"] == at(180)
    filters = query_filters(fake, mark)
    assert "and" in filters[0]  # the stored schema still had the field
    assert all("and" not in flt for flt in filters[1:])
    assert len(filters) == 4  # the refused query, its repeat, then one per pass
    schema_reads = [p for m, p, *_ in fake.requests[mark:]
                    if m == "GET" and p == f"/v1/data_sources/{DS_LOG}"]
    assert len(schema_reads) == 1


def test_validation_error_with_usable_window_field_fails_the_pass(fake, conn) -> None:
    # The field is still a date: the refusal is not the window's, and is not
    # retried for ever.
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, ENTRIES, T0)
    fake.fail(r"/query$", 400, times=5, code="validation_error")

    mark = len(fake.requests)
    with pytest.raises(NotionHTTPError):
        passes.incremental_pass(conn, client, SETTINGS, ENTRIES, T1)

    assert len(query_filters(fake, mark)) == 1
    st = state(conn, "checkins")
    assert st["attempt_error"] and st["success_at"] is None


def capped(n: int, edited: str) -> dict:
    """A loan whose relation the page response cuts at 25."""
    page = loan(n, edited=edited)
    page["properties"]["Rel"] = {
        "id": REL, "type": "relation",
        "relation": [{"id": target_id(k)} for k in range(25)], "has_more": True,
    }
    return page


def rel_items(count: int) -> list[dict]:
    return [{"object": "property_item", "id": REL, "type": "relation",
             "relation": {"id": target_id(k)}} for k in range(count)]


def test_gone_page_listed_again_is_revived(fake, conn) -> None:
    fake.put_page(DS, loan(1, edited="2026-10-17T06:59:30.000Z"))
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    fake.trash(page_id(1))
    passes.full_pass(conn, client, SETTINGS, LOANS, at(30))
    assert conn.execute("SELECT gone_at FROM pages").fetchone()[0] == at(30)

    fake.restore(page_id(1))  # same version, same last_edited_time
    passes.incremental_pass(conn, client, SETTINGS, LOANS, at(60))

    assert conn.execute("SELECT gone_at FROM pages").fetchone()[0] is None
    assert state(conn)["pages_live"] == 1


def test_an_edit_read_after_the_clock_was_set_back_is_written(fake, conn, monkeypatch) -> None:
    # The full pass reads the page while the host's clock is an hour ahead;
    # the clock is then put right and the page edited in Notion.
    fake.put_page(DS, loan(1, points=1))
    client = client_for(fake)
    monkeypatch.setattr(db, "utc_now", lambda: "2026-10-17T08:00:00.000Z")
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    monkeypatch.setattr(db, "utc_now", lambda: T2)
    fake.put_page(DS, loan(1, edited="2026-10-17T07:01:00.000Z", points=7))

    passes.incremental_pass(conn, client, SETTINGS, LOANS, T2)

    row = conn.execute("SELECT last_edited_time, props_json FROM pages").fetchone()
    assert row[0] == "2026-10-17T07:01:00.000Z"
    assert json.loads(row[1])["pts"]["number"] == 7


def test_an_older_answer_does_not_bring_back_a_page_marked_gone(
    fake, conn, monkeypatch
) -> None:
    # The gone mark came from a later answer; a listing answered before it, of
    # an edit Notion dates after the stored one, does not take the mark away.
    fake.put_page(DS, loan(1))
    monkeypatch.setattr(db, "utc_now", lambda: T0)
    passes.full_pass(conn, client_for(fake), SETTINGS, LOANS, T0)
    monkeypatch.setattr(db, "utc_now", lambda: T2)
    write.mark_gone(conn, LOANS, [page_id(1)], T1, fetched_at=T2)
    edited = loan(1, edited="2026-10-17T07:01:00.000Z", points=7)

    write.upsert_page(conn, LOANS, edited, {}, "v2", None, T2, fetched_at=T1)

    assert conn.execute("SELECT gone_at FROM pages").fetchone()[0] == T1


def test_page_moved_from_another_collection_moves_here(fake, conn) -> None:
    fake.put_page(DS_OTHER, loan(1, edited="2026-10-17T06:59:30.000Z"))
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, OTHER, T0)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    fake.set_parent(page_id(1), {"type": "data_source_id", "data_source_id": DS})

    passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    row = conn.execute("SELECT data_source_id FROM pages WHERE id=?", (page_id(1),)).fetchone()
    assert row[0] == DS
    assert state(conn)["pages_live"] == 1


def test_edit_past_the_cut_with_new_edit_time_is_completed(fake, conn) -> None:
    # The slice of 25 is the same, so `version` is too; the edit time is not.
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    fake.put_page(DS, capped(1, "2026-10-17T07:00:00.000Z"))
    fake.put_property_items(page_id(1), REL, rel_items(250))
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    fake.put_page(DS, capped(1, "2026-10-17T07:01:00.000Z"))
    fake.put_property_items(page_id(1), REL, rel_items(251))
    mark = len(fake.requests)
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T2)

    assert item_requests(fake, mark) == 3  # 251 elements, 100 to a request
    row = conn.execute("SELECT props_json FROM pages WHERE id=?", (page_id(1),)).fetchone()
    assert row[0].count(target_id(250)) == 1


def test_incomplete_page_is_completed_by_the_next_listing(fake, conn) -> None:
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    fake.put_page(DS, capped(1, "2026-10-17T07:00:00.000Z"))
    fake.put_property_items(page_id(1), REL, rel_items(30))
    fake.fail(r"/properties/", 404, times=1, code="object_not_found")
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)
    assert conn.execute("SELECT incomplete_json FROM pages").fetchone()[0] is not None

    passes.incremental_pass(conn, client, SETTINGS, LOANS, T2)

    row = conn.execute("SELECT incomplete_json, props_json FROM pages").fetchone()
    assert row["incomplete_json"] is None
    assert row["props_json"].count(target_id(29)) == 1


def test_pages_read_before_the_window_filter_was_refused_are_not_counted_twice(
    fake, conn, monkeypatch
) -> None:
    # The refusal comes on the second page of the listing, after 100 pages were
    # read; the repeat asks by the edit time alone and lists all 150 again.
    for n in range(1, 151):
        page = entry(n, "2026-10-12")
        page["last_edited_time"] = "2026-10-17T06:59:30.000Z"
        fake.put_page(DS_LOG, page)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, ENTRIES, T0)

    fake.fail(r"/query$", 400, times=1, after=1, code="validation_error")
    real_refresh = passes.refresh_schema

    def field_gone(*args, **kwargs):
        fake.set_schema(DS_LOG, {"Name": TITLE})
        return real_refresh(*args, **kwargs)

    monkeypatch.setattr(passes, "refresh_schema", field_gone)

    counters = passes.incremental_pass(conn, client, SETTINGS, ENTRIES, T1)

    assert counters.pages_read == 150
    assert state(conn, "checkins")["attempt_error"] is None


def with_limit(limit: int) -> Settings:
    return replace(SETTINGS, sync=replace(SETTINGS.sync, relation_page_limit=limit))


def test_a_page_cut_by_the_request_limit_is_not_read_again_while_unchanged(fake, conn) -> None:
    # Cut by the limit, not by a failure: another try would meet the same limit.
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    fake.put_page(DS, capped(1, T0))
    fake.put_property_items(page_id(1), REL, rel_items(250))
    passes.incremental_pass(conn, client, with_limit(1), LOANS, at(15))
    assert conn.execute("SELECT incomplete_json FROM pages").fetchone()[0] is not None

    mark = len(fake.requests)
    for k in range(2, 6):
        passes.incremental_pass(conn, client, with_limit(1), LOANS, at(15 * k))

    assert item_requests(fake, mark) == 0
    assert len(query_filters(fake, mark)) == 4  # the page was listed every time
    assert conn.execute("SELECT incomplete_json FROM pages").fetchone()[0] is not None


def test_a_page_cut_by_the_limit_is_read_again_when_the_limit_is_raised(fake, conn) -> None:
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    fake.put_page(DS, capped(1, T0))
    fake.put_property_items(page_id(1), REL, rel_items(250))
    passes.incremental_pass(conn, client, with_limit(1), LOANS, at(15))

    passes.incremental_pass(conn, client, with_limit(5), LOANS, at(30))

    row = conn.execute("SELECT incomplete_json, props_json FROM pages").fetchone()
    assert row["incomplete_json"] is None
    assert row["props_json"].count(target_id(249)) == 1


def test_a_new_signed_link_of_a_hosted_file_is_no_change(fake, conn) -> None:
    # Notion signs the link of a file it hosts anew for every read. The page's
    # version leaves that link out (`version.normalize_writable`): what this test
    # holds. That `props_json` drops it too (`flatten.strip_volatile`) it does not.
    def with_file(signature: str) -> dict:
        page = loan(1, T0)
        page["properties"]["Scan"] = {"id": "scan", "type": "files", "files": [
            {"name": "a.png", "type": "file",
             "file": {"url": f"https://files.example.com/a.png?sig={signature}",
                      "expiry_time": "2026-10-17T10:00:00.000Z"}}]}
        return page

    client = client_for(fake)
    fake.put_page(DS, with_file("first"))
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)
    row = conn.execute("SELECT version, synced_at FROM pages").fetchone()
    fake.put_page(DS, with_file("second"))

    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1)

    assert (counters.pages_read, counters.pages_upserted) == (1, 0)
    assert tuple(conn.execute("SELECT version, synced_at FROM pages").fetchone()) == tuple(row)
