"""The data source schema in the sync, and a window field that is gone.

A full pass reads the schema first. A changed schema adds the names it gave up to
the journal of former names in `schema_prev_json` and moves `data_rev`. When a windowed collection's window field is gone
or no longer a date, the collection does not fail and nothing is cut or marked
gone: the window stands still until the field is back. Notion is the fake on
127.0.0.1. Every id and value is invented.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from db_fixtures import host_settings, page_id
from fake_notion import FakeNotion
from interrupting import Interrupting
from support import client_for, source_of

from trove import db
from trove.notion import NotionHTTPError
from trove.settings import Source, SyncSettings, load_settings
from trove.sync import passes, write

DS_LOG = "00000000-0000-4000-8000-0000000000f1"
DS_LOANS = "00000000-0000-4000-8000-0000000000f2"
START = "strt"
# 09:00 on 17.10 in +02:00: the window starts at 2026-10-10T00:00+02:00.
NOW = "2026-10-17T07:00:00.000Z"
LATER = "2026-10-17T07:15:00.000Z"
# A week earlier: the window then starts at 2026-10-03T00:00+02:00.
EARLIER = "2026-10-10T07:00:00.000Z"
EARLIER_WINDOW = "2026-10-02T22:00:00.000Z"
NOW_WINDOW = "2026-10-09T22:00:00.000Z"

ENTRIES = Source(name="checkins", data_source_id=DS_LOG, window_field=START, window_days=7)
LOANS = Source(name="loans", data_source_id=DS_LOANS)
SETTINGS = host_settings(
    ENTRIES,
    LOANS,
    sync=SyncSettings(timezone="+02:00"),
)

TITLE = {"id": "title", "name": "Name", "type": "title", "title": {}}
START_DATE = {"id": START, "name": "Start", "type": "date", "date": {}}
LOG_SCHEMA = {"Name": TITLE, "Start": START_DATE}
LOAN_SCHEMA = {"Name": TITLE, "Fee": {"id": "pts", "name": "Fee", "type": "number",
                                         "number": {"format": "number"}}}


def title(n: int) -> dict:
    return {"id": "title", "type": "title",
            "title": [{"type": "text", "text": {"content": f"Row {n}", "link": None},
                       "annotations": {}, "plain_text": f"Row {n}"}]}


def entry(n: int, start: str | None) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": "2026-10-16T10:00:00.000Z",
        "properties": {
            "Name": title(n),
            "Start": {"id": START, "type": "date",
                      "date": {"start": start, "end": None, "time_zone": None}
                      if start else None},
        },
    }


def loan(n: int) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": "2026-10-16T10:00:00.000Z",
        "properties": {"Name": title(n), "Fee": {"id": "pts", "type": "number", "number": n}},
    }


@pytest.fixture
def fake():
    with FakeNotion() as fake:
        fake.add_source(DS_LOG, {"title": [], "properties": dict(LOG_SCHEMA)})
        fake.add_source(DS_LOANS, {"title": [], "properties": dict(LOAN_SCHEMA)})
        fake.put_page(DS_LOG, entry(1, "2026-10-12"))  # inside every window here
        fake.put_page(DS_LOG, entry(2, "2026-10-05"))  # out of the window on NOW
        fake.put_page(DS_LOG, entry(3, "2026-10-13"))
        fake.put_page(DS_LOANS, loan(101))
        fake.put_page(DS_LOANS, loan(102))
        yield fake


def run_full(fake: FakeNotion, conn, source: Source, now: str):
    return passes.full_pass(conn, client_for(fake), SETTINGS, source, now)


def source_row(conn, ds_id: str) -> dict:
    return dict(conn.execute("SELECT * FROM data_sources WHERE id=?", (ds_id,)).fetchone())


def state(conn, collection: str) -> dict:
    return dict(conn.execute(
        "SELECT * FROM sync_state WHERE collection=?", (collection,)
    ).fetchone())


def rows(conn, ds_id: str) -> dict[str, tuple]:
    return {
        r["id"]: (r["props_json"], r["gone_at"], r["synced_at"])
        for r in conn.execute("SELECT * FROM pages WHERE data_source_id=?", (ds_id,))
    }


def requests_since(fake: FakeNotion, mark: int) -> list[tuple[str, str]]:
    return [(method, path) for method, path, *_ in fake.requests[mark:]]


def without_start() -> dict:
    return {"Name": TITLE}


def test_schema_stored_on_full_pass(fake, conn) -> None:
    run_full(fake, conn, LOANS, NOW)

    row = source_row(conn, DS_LOANS)
    assert json.loads(row["schema_json"])["properties"] == LOAN_SCHEMA
    assert row["schema_at"] == NOW
    assert row["schema_prev_json"] is None
    assert ("GET", f"/v1/data_sources/{DS_LOANS}") in requests_since(fake, 0)


def test_schema_change_moves_prev(fake, conn) -> None:
    run_full(fake, conn, LOANS, NOW)

    # A new column gives up no name: the journal stays empty.
    changed = {**LOAN_SCHEMA, "Due": {"id": "due", "name": "Due", "type": "date", "date": {}}}
    fake.set_schema(DS_LOANS, changed)
    run_full(fake, conn, LOANS, LATER)

    row = source_row(conn, DS_LOANS)
    assert json.loads(row["schema_json"])["properties"] == changed
    assert row["schema_prev_json"] is None
    assert row["schema_at"] == LATER

    renamed = {"Name": TITLE, "Score": {**LOAN_SCHEMA["Fee"], "name": "Score"}}
    fake.set_schema(DS_LOANS, renamed)
    run_full(fake, conn, LOANS, "2026-10-17T07:30:00.000Z")

    assert json.loads(source_row(conn, DS_LOANS)["schema_prev_json"]) == {"properties": {
        "Fee": {"id": "pts", "name": "Fee", "type": "number"},
        "Due": {"id": "due", "name": "Due", "type": "date"},
    }}


SPOILED = pytest.mark.parametrize("spoiled", ['{"properties": {"Na', "[" * 200_000, "[]"],
                                  ids=["cut short", "too deep", "no object"])


@SPOILED
def test_a_schema_kept_that_cannot_be_read_is_read_anew_by_a_full_pass(
    fake, conn, spoiled: str
) -> None:
    run_full(fake, conn, LOANS, NOW)
    rev = state(conn, "loans")["data_rev"]
    with conn:
        conn.execute("UPDATE data_sources SET schema_json = ?, schema_prev_json = ? "
                     "WHERE id = ?", (spoiled, spoiled, DS_LOANS))

    run_full(fake, conn, LOANS, LATER)

    row = source_row(conn, DS_LOANS)
    assert json.loads(row["schema_json"])["properties"] == LOAN_SCHEMA
    # What it was before is not known: it is taken for one that changed.
    assert (row["schema_at"], row["schema_prev_json"]) == (LATER, None)
    assert state(conn, "loans")["data_rev"] == rev + 1


@SPOILED
@pytest.mark.parametrize("column", ["props_json", "incomplete_json", "icon_json", "parent_json"])
def test_what_is_kept_of_a_page_and_cannot_be_read_is_read_anew_by_a_full_pass(
    fake, conn, column: str, spoiled: str
) -> None:
    fake.page(page_id(101))["icon"] = None
    run_full(fake, conn, LOANS, NOW)

    def kept() -> str | None:
        return conn.execute(f"SELECT {column} FROM pages WHERE id = ?",
                            (page_id(101),)).fetchone()[0]

    held = kept()
    with conn:
        conn.execute(f"UPDATE pages SET {column} = ? WHERE id = ?", (spoiled, page_id(101)))

    run_full(fake, conn, LOANS, LATER)

    assert kept() == held


def test_schema_change_bumps_data_rev(fake, conn) -> None:
    run_full(fake, conn, LOANS, NOW)
    rev = state(conn, "loans")["data_rev"]

    # The same schema again: nothing moves, not even schema_at.
    run_full(fake, conn, LOANS, LATER)
    assert state(conn, "loans")["data_rev"] == rev
    assert source_row(conn, DS_LOANS)["schema_at"] == NOW

    renamed = {"Title": TITLE, "Fee": LOAN_SCHEMA["Fee"]}
    fake.set_schema(DS_LOANS, renamed)
    run_full(fake, conn, LOANS, "2026-10-17T07:30:00.000Z")
    # The pages did not change; the schema alone moved data_rev.
    assert state(conn, "loans")["data_rev"] == rev + 1


@pytest.mark.parametrize(
    ("schema", "reason"),
    [
        (without_start(), "window field deleted"),
        ({"Name": TITLE, "Start": {"id": START, "name": "Start", "type": "rich_text",
                                   "rich_text": {}}}, "window field: type changed"),
    ],
    ids=["deleted", "type_changed"],
)
def test_window_field_deleted_freezes_window(fake, conn, schema, reason) -> None:
    run_full(fake, conn, ENTRIES, EARLIER)
    run_full(fake, conn, LOANS, EARLIER)
    before = rows(conn, DS_LOG)
    assert state(conn, "checkins")["window_start"] == EARLIER_WINDOW

    fake.set_schema(DS_LOG, schema)
    fake.trash(page_id(3))  # would be marked gone by a pass that compared ids
    mark = len(fake.requests)
    counters = run_full(fake, conn, ENTRIES, NOW)

    # No listing, no reads by id: only the schema.
    assert requests_since(fake, mark) == [("GET", f"/v1/data_sources/{DS_LOG}")]
    assert (counters.pages_pruned, counters.pages_gone, counters.pages_read) == (0, 0, 0)
    assert rows(conn, DS_LOG) == before  # row 2 is older than the window and stays
    st = state(conn, "checkins")
    assert st["window_start"] == EARLIER_WINDOW
    assert st["full_error"].startswith(reason)
    assert st["full_success_at"] == EARLIER
    assert st["attempt_error"] is None
    run = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC").fetchone()
    assert (run["collection"], run["ok"], run["pages_pruned"]) == ("checkins", 0, 0)
    assert run["error"].startswith(reason)

    run_full(fake, conn, LOANS, NOW)
    loans = state(conn, "loans")
    assert (loans["full_error"], loans["attempt_error"]) == (None, None)
    assert loans["full_success_at"] == NOW


def test_unusable_window_interrupted_right_after_its_end_is_recorded_once(
    fake, conn, monkeypatch
) -> None:
    # Its end records an error without moving full_success_at: only the journal
    # row tells that this end committed.
    run_full(fake, conn, ENTRIES, EARLIER)
    fake.set_schema(DS_LOG, without_start())
    interrupted = Interrupting(conn, "COMMIT", nth=0)
    real = write.write_run

    def write_run(*args, **kwargs):
        interrupted.arm()  # the end's COMMIT comes next
        return real(*args, **kwargs)

    monkeypatch.setattr(write, "write_run", write_run)
    with pytest.raises(KeyboardInterrupt):
        passes.full_pass(interrupted.connection, client_for(fake), SETTINGS, ENTRIES, NOW)

    st = state(conn, "checkins")
    assert (st["attempt_at"], st["attempt_error"]) == (NOW, None)
    assert st["full_success_at"] == EARLIER
    assert st["full_error"].startswith("window field deleted")
    (run,) = conn.execute("SELECT * FROM sync_runs WHERE started_at = ?", (NOW,)).fetchall()
    assert (run["collection"], run["ok"]) == ("checkins", 0)
    assert run["error"].startswith("window field deleted")
    assert not conn.in_transaction


def test_window_field_type_changed(fake, conn) -> None:
    run_full(fake, conn, ENTRIES, EARLIER)
    fake.set_schema(DS_LOG, {"Name": TITLE, "Start": {"id": START, "name": "Start",
                                                       "type": "number", "number": {}}})

    counters = run_full(fake, conn, ENTRIES, NOW)

    assert state(conn, "checkins")["full_error"].startswith("window field: type changed")
    assert counters.pages_pruned == 0
    assert set(rows(conn, DS_LOG)) == {page_id(1), page_id(2), page_id(3)}


def test_validation_error_triggers_schema_reread(fake, conn) -> None:
    run_full(fake, conn, ENTRIES, EARLIER)
    before = rows(conn, DS_LOG)

    # The schema was read just before the field went; the query then meets
    # the schema without it and Notion refuses the filter.
    fake.set_schema(DS_LOG, without_start())
    fake.stale_schema(DS_LOG, LOG_SCHEMA, times=1)
    mark = len(fake.requests)
    counters = run_full(fake, conn, ENTRIES, NOW)

    assert requests_since(fake, mark) == [
        ("GET", f"/v1/data_sources/{DS_LOG}"),
        ("POST", f"/v1/data_sources/{DS_LOG}/query"),
        ("GET", f"/v1/data_sources/{DS_LOG}"),
    ]
    st = state(conn, "checkins")
    assert st["full_error"].startswith("window field deleted")
    assert st["window_start"] == EARLIER_WINDOW
    assert (counters.pages_pruned, counters.pages_gone) == (0, 0)
    assert rows(conn, DS_LOG) == before
    stored = json.loads(source_row(conn, DS_LOG)["schema_json"])["properties"]
    assert stored == without_start()


def test_validation_error_with_usable_field_fails_the_pass(fake, conn) -> None:
    # The schema read again still has the field: the 400 is some other fault.
    run_full(fake, conn, ENTRIES, EARLIER)
    before = rows(conn, DS_LOG)
    fake.fail(r"/query$", 400, times=1, code="validation_error")

    with pytest.raises(NotionHTTPError):
        run_full(fake, conn, ENTRIES, NOW)

    st = state(conn, "checkins")
    assert st["full_error"] is not None and not st["full_error"].startswith("window field")
    assert st["window_start"] == EARLIER_WINDOW
    assert rows(conn, DS_LOG) == before


def test_window_field_back_resumes(fake, conn) -> None:
    run_full(fake, conn, ENTRIES, EARLIER)
    fake.set_schema(DS_LOG, without_start())
    run_full(fake, conn, ENTRIES, NOW)
    assert page_id(2) in rows(conn, DS_LOG)

    fake.set_schema(DS_LOG, dict(LOG_SCHEMA))  # the same id is back
    counters = run_full(fake, conn, ENTRIES, LATER)

    assert set(rows(conn, DS_LOG)) == {page_id(1), page_id(3)}
    assert counters.pages_pruned == 1
    st = state(conn, "checkins")
    assert st["window_start"] == NOW_WINDOW
    assert st["full_error"] is None
    assert st["full_success_at"] == LATER


@pytest.mark.parametrize("status", [404, 403])
def test_source_gone_is_attempt_error_only(fake, conn, status) -> None:
    run_full(fake, conn, LOANS, EARLIER)
    run_full(fake, conn, ENTRIES, EARLIER)
    before = rows(conn, DS_LOANS)
    rev = state(conn, "loans")["data_rev"]

    fake.fail(rf"/data_sources/{DS_LOANS}$", status, times=1, code="object_not_found")
    mark = len(fake.requests)
    # A loop over the collections catches the failure and goes on (Runner.tick later).
    failed = []
    for source in (LOANS, ENTRIES):
        try:
            run_full(fake, conn, source, NOW)
        except NotionHTTPError as exc:
            failed.append((source.name, exc.status))

    assert failed == [("loans", status)]
    assert requests_since(fake, mark)[0] == ("GET", f"/v1/data_sources/{DS_LOANS}")
    assert not any(DS_LOANS in path for _, path in requests_since(fake, mark)[1:])
    loans = state(conn, "loans")
    assert str(status) in loans["attempt_error"]
    assert loans["full_error"] == loans["attempt_error"]
    assert loans["full_success_at"] == EARLIER
    assert loans["data_rev"] == rev
    assert rows(conn, DS_LOANS) == before
    checkins = state(conn, "checkins")
    assert (checkins["attempt_error"], checkins["full_error"]) == (None, None)
    assert checkins["full_success_at"] == NOW


def test_incremental_filter_shapes() -> None:
    since = "2026-10-17T06:58:00.000Z"
    edited = {"timestamp": "last_edited_time", "last_edited_time": {"on_or_after": since}}
    start = datetime(2026, 10, 10, tzinfo=timezone(timedelta(hours=2)))
    log_schema = {"properties": LOG_SCHEMA}

    assert passes.incremental_filter(LOANS, {"properties": LOAN_SCHEMA}, since, None) == edited
    assert passes.incremental_filter(ENTRIES, log_schema, since, start) == {
        "and": [edited, passes.window_filter(START, start)]
    }
    # The field is gone: the window cannot be asked for, the edits still can.
    gone = {"properties": without_start()}
    assert passes.incremental_filter(ENTRIES, gone, since, start) == edited
    with pytest.raises(ValueError):
        passes.incremental_filter(ENTRIES, log_schema, since, None)


@pytest.mark.parametrize("spelling", [":UPp", "%3AUPp"])
def test_window_cuts_with_either_spelling_of_its_field(tmp_path: Path, spelling: str) -> None:
    # The API sends the id encoded; trove.toml may hold it decoded. Both must cut.
    path = tmp_path / "trove.toml"
    path.write_text(
        f"""
[sync]
timezone = "+02:00"

[hosts.test]
db_path = "{tmp_path / 'unused.db'}"
incremental_interval_s = 30

[[sources]]
name = "checkins"
data_source_id = "{DS_LOG}"
window_field = "{spelling}"
window_days = 7
""",
        encoding="utf-8",
    )
    loaded = load_settings(path)
    source = source_of(loaded, "checkins")
    encoded = "%3AUPp"

    def dated(n: int, start: str) -> dict:
        page = entry(n, start)
        page["properties"]["Start"]["id"] = encoded
        return page

    conn = db.open_writer(tmp_path / "trove.db")
    with FakeNotion() as fake:
        fake.add_source(DS_LOG, {"title": [], "properties": {
            "Name": TITLE, "Start": {**START_DATE, "id": encoded}}})
        fake.put_page(DS_LOG, dated(1, "2026-10-12"))
        fake.put_page(DS_LOG, dated(2, "2026-10-05"))  # in the window on EARLIER only
        passes.full_pass(conn, client_for(fake), loaded, source, EARLIER)
        assert page_id(2) in rows(conn, DS_LOG)

        passes.full_pass(conn, client_for(fake), loaded, source, NOW)

    st = state(conn, "checkins")
    left = set(rows(conn, DS_LOG))
    conn.close()
    assert st["full_error"] is None and st["full_success_at"] == NOW
    assert st["window_start"] == NOW_WINDOW
    assert left == {page_id(1)}


def test_window_degraded_keeps_attempt_clean(fake, conn) -> None:
    # The collection does not fail: only the full pass stands still.
    run_full(fake, conn, ENTRIES, EARLIER)
    fake.set_schema(DS_LOG, without_start())

    run_full(fake, conn, ENTRIES, NOW)

    st = state(conn, "checkins")
    assert st["attempt_error"] is None
    assert st["attempt_at"] == NOW
    assert st["full_error"].startswith("window field")
    assert st["full_success_at"] == EARLIER
    run = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC").fetchone()
    assert run["ok"] == 0 and run["error"].startswith("window field")


def test_a_change_of_title_alone_is_stored_but_moves_nothing(fake, conn) -> None:
    run_full(fake, conn, LOANS, NOW)
    # A journal that is not empty, so that its staying put says something.
    scored = write.stored_schema(conn, LOANS)
    scored["properties"] = {"Name": TITLE, "Score": {**LOAN_SCHEMA["Fee"], "name": "Score"}}
    assert write.store_schema(conn, LOANS, scored, NOW)
    before = source_row(conn, DS_LOANS)
    assert before["schema_prev_json"] is not None
    rev = state(conn, "loans")["data_rev"]
    renamed = {**json.loads(before["schema_json"]),
               "title": [{"type": "text", "plain_text": "Renamed"}],
               "description": [{"type": "text", "plain_text": "About it"}]}

    assert write.store_schema(conn, LOANS, renamed, LATER) is False

    row = source_row(conn, DS_LOANS)
    assert json.loads(row["schema_json"]) == renamed
    assert row["schema_prev_json"] == before["schema_prev_json"]
    assert row["schema_at"] == NOW
    assert state(conn, "loans")["data_rev"] == rev


def test_a_pass_that_stops_on_the_window_field_still_prunes_the_journal(fake, conn) -> None:
    """All but the last full pass that passed, which stays for its count (`prune_runs`)."""
    first, last = "2026-08-31T07:00:00.000Z", "2026-09-01T07:00:00.000Z"
    run_full(fake, conn, ENTRIES, first)
    run_full(fake, conn, ENTRIES, last)
    fake.set_schema(DS_LOG, without_start())

    run_full(fake, conn, ENTRIES, NOW)

    assert state(conn, "checkins")["full_error"].startswith("window field deleted")
    assert [r["started_at"] for r in conn.execute(
        "SELECT started_at FROM sync_runs ORDER BY started_at")] == [last, NOW]


def former_names(conn) -> dict[str, str] | None:
    """The journal of former names of loans: each entry's key and the name it holds."""
    text = source_row(conn, DS_LOANS)["schema_prev_json"]
    if text is None:
        return None
    return {key: entry["name"] for key, entry in json.loads(text)["properties"].items()}


def test_the_journal_names_a_property_whose_name_is_null_by_its_key(fake, conn) -> None:
    def with_fee_as(key: str) -> dict:
        return {"Name": TITLE, key: {**LOAN_SCHEMA["Fee"], "name": None}}

    fake.set_schema(DS_LOANS, with_fee_as("Fee"))
    run_full(fake, conn, LOANS, NOW)
    # Another column comes: no name was given up.
    due = {"id": "due", "name": "Due", "type": "date", "date": {}}
    fake.set_schema(DS_LOANS, {**with_fee_as("Fee"), "Due": due})
    run_full(fake, conn, LOANS, LATER)
    assert former_names(conn) is None

    fake.set_schema(DS_LOANS, {**with_fee_as("Score"), "Due": due})
    run_full(fake, conn, LOANS, "2026-10-17T07:30:00.000Z")
    assert former_names(conn) == {"Fee": "Fee"}

    # The first name is in use again, and leaves the journal.
    fake.set_schema(DS_LOANS, {**with_fee_as("Fee"), "Due": due})
    run_full(fake, conn, LOANS, "2026-10-17T07:45:00.000Z")
    assert former_names(conn) == {"Score": "Score"}


def test_a_journal_entry_whose_name_is_null_is_read_by_its_key(fake, conn) -> None:
    run_full(fake, conn, LOANS, NOW)
    kept = {"properties": {"Old": {"id": "old", "name": None, "type": "number"}}}
    conn.execute("UPDATE data_sources SET schema_prev_json = ? WHERE id = ?",
                 (json.dumps(kept), DS_LOANS))

    fake.set_schema(DS_LOANS, {"Name": TITLE})
    run_full(fake, conn, LOANS, LATER)

    assert former_names(conn) == {"Old": "Old", "Fee": "Fee"}


def test_a_pass_that_finds_nothing_changed_writes_no_schema(fake, conn) -> None:
    # What Notion makes anew for each answer: its `request_id`, and the links of the
    # files it hosts.
    def signed(n: int) -> None:
        for key in ("icon", "cover"):
            fake.source(DS_LOANS)[key] = {"type": "file", "file": {
                "url": f"https://files.example.com/{key}.png?signature={n}",
                "expiry_time": f"2026-10-17T0{n}:00:00.000Z"}}

    signed(7)
    run_full(fake, conn, LOANS, NOW)
    conn.execute("CREATE TEMP TABLE written(id TEXT)")
    conn.execute("CREATE TEMP TRIGGER noted AFTER UPDATE ON main.data_sources "
                 "BEGIN INSERT INTO written VALUES (NEW.id); END")
    signed(8)

    run_full(fake, conn, LOANS, LATER)

    assert conn.execute("SELECT count(*) FROM written").fetchone()[0] == 0
    held = write.stored_schema(conn, LOANS)
    assert "request_id" not in held
    assert held["icon"] == held["cover"] == {"type": "file", "file": {}}
