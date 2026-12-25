"""The parts under the daemon's writes: the
`[write]` table, the client's PATCH and its priority, the one writer connection
shared by two threads, the `writes` and `fetched_at` migration. Every id and
value is invented.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from db_fixtures import upsert_one
from fake_notion import FakeNotion
from support import NOTION_VERSION, REFUSED_PORT

from trove import db
from trove.errors import ConfigInvalid
from trove.notion import (
    NotionClient,
    NotionHTTPError,
    NotionUnavailable,
    RateLimited,
    WriteUncertain,
)
from trove.settings import Settings, load_settings
from trove.sync import write
from trove.write_base import (
    Refused,
)
from trove.write_values import (
    landed,
    plan,
)

DS = "00000000-0000-4000-8000-0000000000e1"
PAGE = "00000000-0000-4000-8000-000000000001"
TOKEN = "synthetic-token-0000"

BASE = f"""
[hosts.example-host]
db_path = "unused.db"
incremental_interval_s = 30

[[sources]]
name = "example_db"
data_source_id = "{DS}"
"""


def load(tmp_path: Path, extra: str) -> Settings:
    path = tmp_path / "trove.toml"
    path.write_text(BASE + extra)
    return load_settings(path, host="example-host")


# -- [write] ------------------------------------------------------------------


def test_write_table_is_read(tmp_path: Path) -> None:
    settings = load(tmp_path, '\n[write]\nsocket = "/tmp/x.sock"\nprofiles = "/tmp/p.toml"\n')
    assert settings.write is not None
    assert settings.write.socket == Path("/tmp/x.sock")
    assert settings.write.profiles == Path("/tmp/p.toml")


def test_without_write_table_there_is_no_write_side(tmp_path: Path) -> None:
    assert load(tmp_path, "").write is None


@pytest.mark.parametrize("extra, said", [
    ('\n[write]\nsocket = "/tmp/x.sock"\nprofiles = "/tmp/p.toml"\nqueue = 1\n', "queue"),
    ('\n[write]\nsocket = "/tmp/x.sock"\n', "profiles"),
    ('\n[write]\nprofiles = "/tmp/p.toml"\n', "socket"),
    ('\n[write]\nsocket = 3\nprofiles = "/tmp/p.toml"\n', "socket"),
    ('\n[write]\nsocket = "/tmp/' + "s" * 120 + '.sock"\nprofiles = "/tmp/p.toml"\n', "long"),
    ('\n[wirte]\nsocket = "/tmp/x.sock"\n', "wirte"),
    ('\nstray = 1\n', "stray"),
])
def test_write_table_and_top_level_mistakes_are_config_invalid(
    tmp_path: Path, extra: str, said: str
) -> None:
    with pytest.raises(ConfigInvalid, match=said):
        load(tmp_path, extra)


def test_the_known_top_level_tables_pass(tmp_path: Path) -> None:
    settings = load(tmp_path, "\n[sync]\n\n[bodies]\n")

    assert [s.name for s in settings.sources] == ["example_db"]
    assert settings.write is None


# -- the client's PATCH ---------------------------------------------------------


@pytest.fixture
def fake():
    with FakeNotion() as fake:
        fake.add_source(DS, {"title": [], "properties": {
            "Amount": {"id": "eamt", "name": "Amount", "type": "number", "number": {}}}})
        fake.put_page(DS, {"id": PAGE, "last_edited_time": "2026-10-16T10:00:00.000Z",
                           "properties": {"Amount": {"id": "eamt", "type": "number",
                                                     "number": 1}}})
        yield fake


def client(fake: FakeNotion, **kwargs) -> NotionClient:
    return NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url,
                        sleep=lambda s: None, **kwargs)


BODY = {"properties": {"eamt": {"number": 2}}}


def test_patch_page_answers_the_page(fake: FakeNotion) -> None:
    page = client(fake).patch_page(PAGE, BODY)
    assert page["properties"]["Amount"]["number"] == 2
    assert fake.patches() == [(f"/v1/pages/{PAGE}", BODY)]


@pytest.mark.parametrize("status", [500, 502, 503, 504, 529])
def test_patch_is_not_retried_on_5xx(fake: FakeNotion, status: int) -> None:
    fake.fail(f"/v1/pages/{PAGE}$", status, times=3, method="PATCH")
    with pytest.raises(WriteUncertain) as info:
        client(fake).patch_page(PAGE, BODY)
    assert len(fake.patches()) == 1
    assert info.value.status == status


def test_patch_is_not_retried_on_a_connection_refused_and_was_not_sent() -> None:
    paused: list[float] = []
    c = NotionClient(TOKEN, version=NOTION_VERSION,
                     base_url=f"http://127.0.0.1:{REFUSED_PORT}/v1", sleep=paused.append)
    with pytest.raises(NotionUnavailable, match="not sent"):
        c.patch_page(PAGE, BODY)
    assert c.stats().requests == 1 and paused == []


def test_patch_is_not_retried_on_an_answer_that_is_not_json(fake: FakeNotion) -> None:
    fake.fail(f"/v1/pages/{PAGE}$", 200, times=3, method="PATCH", raw=b"<html>",
              applied=True)
    with pytest.raises(WriteUncertain):
        client(fake).patch_page(PAGE, BODY)
    assert len(fake.patches()) == 1


@pytest.mark.parametrize("raw", [b"[]", b'"done"'])
def test_patch_is_not_retried_on_a_json_answer_that_is_no_object(
    fake: FakeNotion, raw: bytes
) -> None:
    fake.fail(f"/v1/pages/{PAGE}$", 200, times=3, method="PATCH", raw=raw, applied=True)
    with pytest.raises(WriteUncertain):
        client(fake).patch_page(PAGE, BODY)
    assert len(fake.patches()) == 1


@pytest.mark.parametrize("raw", [b"[]", b'"done"'])
def test_a_read_answered_with_json_that_is_no_object_is_retried(
    fake: FakeNotion, raw: bytes
) -> None:
    fake.fail(f"/v1/pages/{PAGE}$", 200, times=1, method="GET", raw=raw)
    assert client(fake).get_page(PAGE)["id"] == PAGE


def test_patch_is_retried_on_429(fake: FakeNotion) -> None:
    fake.fail(f"/v1/pages/{PAGE}$", 429, times=1, method="PATCH", retry_after="1",
              code="rate_limited")
    c = client(fake)
    with c.before_repeat(lambda: None):
        page = c.patch_page(PAGE, BODY)
    assert page["properties"]["Amount"]["number"] == 2
    assert len(fake.patches()) == 2


def test_patch_429_past_the_retries_is_rate_limited(fake: FakeNotion) -> None:
    fake.fail(f"/v1/pages/{PAGE}$", 429, times=5, method="PATCH", retry_after="1",
              code="rate_limited")
    c = client(fake)
    with pytest.raises(RateLimited), c.before_repeat(lambda: None):
        c.patch_page(PAGE, BODY)
    assert len(fake.patches()) == 3


def test_reads_are_still_retried_on_5xx(fake: FakeNotion) -> None:
    fake.fail(f"/v1/pages/{PAGE}$", 503, times=1, method="GET")
    assert client(fake).get_page(PAGE)["id"] == PAGE


def test_a_refusal_keeps_notion_s_message(fake: FakeNotion) -> None:
    fake.fail(f"/v1/pages/{PAGE}$", 400, times=1, method="PATCH", code="validation_error")
    with pytest.raises(NotionHTTPError) as info:
        client(fake).patch_page(PAGE, BODY)
    assert info.value.status == 400
    assert info.value.code == "validation_error"
    assert info.value.message == "scripted failure"


def test_received_at_is_the_time_of_the_answer(fake: FakeNotion) -> None:
    c = client(fake)
    before = db.utc_now()
    c.get_page(PAGE)
    at = c.received_at()
    assert at is not None and before <= at <= db.utc_now()
    listed = list(c.iter_query_at(DS, None))
    assert [p["id"] for _seq, _at, p in listed] == [PAGE]
    assert listed[0][1] >= at


def test_a_waiting_write_goes_before_the_waiting_reads(fake: FakeNotion) -> None:
    """The slot after the one in use goes to the write, however many reads of the
    sync queued for it first."""
    gate = threading.Event()
    held = threading.Event()
    first = [True]
    # Who waited out the throttle, in turn: the order the slots went in.
    turns: list[str] = []

    def sleep(seconds: float) -> None:
        turns.append(threading.current_thread().name)
        if first[0]:
            first[0] = False
            held.set()
            gate.wait(10)

    # One request in 100 s: every request after the first waits in `sleep`,
    # which returns at once except the first time.
    c = NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url, sleep=sleep,
                     rps=0.01)
    c.get_page(PAGE)  # the next request waits for its slot in `sleep`
    threads = [threading.Thread(target=c.get_page, args=(PAGE,), name="read-0")]
    threads[0].start()
    assert held.wait(10)
    for _ in range(5):
        t = threading.Thread(target=c.get_page, args=(PAGE,), name="read")
        t.start()
        threads.append(t)
    time.sleep(0.2)

    def patch() -> None:
        with c.priority():
            c.patch_page(PAGE, BODY)

    writer = threading.Thread(target=patch, name="write")
    writer.start()
    threads.append(writer)
    deadline = time.monotonic() + 10
    while c._priority_waiting == 0:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    gate.set()
    for t in threads:
        t.join(10)
    # The read held in its slot, then the write, though five reads queued first.
    # (Past these two the order is the reads', retries of a refused connection
    # among them: the fake's listen backlog is 5.)
    assert turns[:2] == ["read-0", "write"], turns
    assert len(fake.patches()) == 1


def test_the_calls_under_way_are_counted_until_each_is_over() -> None:
    c = NotionClient(TOKEN, version=NOTION_VERSION, base_url=f"http://127.0.0.1:{REFUSED_PORT}")
    assert c.calls_under_way() == 0

    with c.priority():
        with pytest.raises(ZeroDivisionError), c.priority():
            assert c.calls_under_way() == 2
            raise ZeroDivisionError
        assert c.calls_under_way() == 1
        seen: list[int] = []
        # The sync asks from a thread of its own.
        other = threading.Thread(target=lambda: seen.append(c.calls_under_way()))
        other.start()
        other.join(10)
        assert seen == [1]

    assert c.calls_under_way() == 0


# -- one writer connection, two threads -----------------------------------------


def test_the_writer_connection_serves_another_thread(tmp_path: Path) -> None:
    conn = db.open_writer(tmp_path / "t.db")
    out: list[object] = []
    t = threading.Thread(target=lambda: out.append(
        conn.execute("SELECT count(*) FROM writes").fetchone()[0]))
    t.start()
    t.join()
    assert out == [0]
    conn.close()


def test_a_statement_of_another_thread_waits_for_the_open_transaction(tmp_path: Path) -> None:
    """A statement run on the shared connection while another thread's transaction
    is open would land inside it and go with its rollback; it waits instead."""
    conn = db.open_writer(tmp_path / "t.db")
    inside = threading.Event()

    def rolled_back() -> None:
        try:
            with write.transaction(conn):
                db.set_meta(conn, "host", "first", db.utc_now())
                inside.set()
                time.sleep(0.3)
                raise RuntimeError("roll back")
        except RuntimeError:
            pass

    first = threading.Thread(target=rolled_back)
    first.start()
    assert inside.wait(10)
    db.set_meta(conn, "timezone", "second", db.utc_now())  # autocommit, from this thread
    first.join()
    keys = {row[0] for row in conn.execute("SELECT key FROM sync_meta")}
    assert "timezone" in keys and "host" not in keys
    conn.close()


# -- the migration ------------------------------------------------------------


def test_migration_adds_writes_and_fetched_at_and_repeats_harmlessly(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    db.open_writer(path).close()
    conn = db.open_writer(path)  # again: nothing to do, nothing fails
    columns = {row[1] for row in conn.execute("PRAGMA table_info(writes)")}
    assert columns == {
        "id", "created_at", "finished_at", "profile", "profiles_sha", "caller", "op",
        "target_kind", "target_id", "collection", "idempotency_key", "request_hash",
        "state", "reason", "before_json", "after_json", "version_before", "version_after",
        "notion_request_id", "reverted_by", "reverts", "peer_uid",
    }
    assert "fetched_at" in {row[1] for row in conn.execute("PRAGMA table_info(pages)")}
    assert conn.execute("SELECT value FROM sync_meta WHERE key='db_schema'").fetchone()[0] == str(
        db.SCHEMA_VERSION)
    conn.close()


def test_a_v2_file_with_pages_migrates(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    raw = sqlite3.connect(path)
    for script in (db._V1, db._V2):
        for statement in db._statements(script):
            raw.execute(statement)
    raw.execute("INSERT INTO sync_meta VALUES ('db_schema', '2', 'x')")
    raw.execute(f"INSERT INTO data_sources(id, collection) VALUES ('{DS}', 'example_db')")
    raw.execute(
        "INSERT INTO pages(id, data_source_id, props_json, version, last_edited_time, "
        f"created_time, synced_at) VALUES ('{PAGE}', '{DS}', '{{}}', 'v', 'e', 'c', 's')"
    )
    raw.commit()
    raw.close()
    conn = db.open_writer(path)
    assert conn.execute("SELECT fetched_at FROM pages").fetchone()[0] is None
    # A row without fetched_at takes any upsert.
    page = {"id": PAGE, "created_time": "c", "last_edited_time": "2026-01-01T00:00:00.000Z"}
    assert upsert_one(conn, _source(), page, {}, "v2", None, "s2",
                      fetched_at="2000-01-01T00:00:00.000Z").changed
    assert json.loads(conn.execute("SELECT props_json FROM pages").fetchone()[0]) == {}
    conn.close()


def _source():
    from trove.settings import Source

    return Source(name="example_db", data_source_id=DS)


# -- the journal's `unknown` state ----------------------------------------


def test_a_v3_file_migrates_to_take_unknown_and_keeps_its_rows(tmp_path: Path) -> None:
    path = tmp_path / "t.db"
    raw = sqlite3.connect(path)
    for script in (db._V1, db._V2, db._V3):
        for statement in db._statements(script):
            raw.execute(statement)
    raw.execute("INSERT INTO sync_meta VALUES ('db_schema', '3', 'x')")
    raw.execute(
        "INSERT INTO writes(id, created_at, op, state, reason, before_json) "
        "VALUES (1, 'c1', 'update_page', 'failed', 'notion_error', '{}'), "
        "(2, 'c2', 'update_page', 'done', NULL, '{\"a\":1}')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        raw.execute("INSERT INTO writes(created_at, op, state) VALUES ('c', 'x', 'unknown')")
    raw.commit()
    raw.close()

    conn = db.open_writer(path)

    assert conn.execute("SELECT value FROM sync_meta WHERE key='db_schema'").fetchone()[0] == str(
        db.SCHEMA_VERSION)
    rows = [tuple(r) for r in conn.execute(
        "SELECT id, created_at, op, state, reason, before_json FROM writes ORDER BY id")]
    assert rows == [(1, "c1", "update_page", "failed", "notion_error", "{}"),
                    (2, "c2", "update_page", "done", None, '{"a":1}')]
    conn.execute("INSERT INTO writes(created_at, op, state) VALUES ('c3', 'x', 'unknown')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO writes(created_at, op, state) VALUES ('c4', 'x', 'lost')")
    # A revert row points at the row it undid; the reference holds.
    conn.execute("UPDATE writes SET reverted_by = 3 WHERE id = 2")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE writes SET reverted_by = 99 WHERE id = 1")
    indexes = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'writes' "
        "AND name NOT LIKE 'sqlite_%'")}
    assert indexes == {"writes_by_target", "writes_by_created"}
    conn.close()


# -- dates compared by meaning --------------------------------------------

DATE = {"id": "edue", "name": "Due", "type": "date", "date": {}}


def _read(start: str, end: str | None = None, time_zone: str | None = None) -> dict:
    return {"id": "edue", "type": "date",
            "date": {"start": start, "end": end, "time_zone": time_zone}}


@pytest.mark.parametrize("written,read,same", [
    # Dates without a time: the strings.
    ({"start": "2026-09-15"}, _read("2026-09-15"), True),
    ({"start": "2026-09-15"}, _read("2026-09-16"), False),
    # One with a time, one without: not the same, though midnight.
    ({"start": "2026-09-15"}, _read("2026-09-15T00:00:00.000Z"), False),
    ({"start": "2026-09-15T00:00:00Z"}, _read("2026-09-15"), False),
    # Moments with offsets: by the moment.
    ({"start": "2026-09-15T09:00:00+02:00"}, _read("2026-09-15T07:00:00.000+00:00"), True),
    ({"start": "2026-09-15T09:00:00+02:00"}, _read("2026-09-15T09:00:00.000+00:00"), False),
    # Fractions of a second are dropped.
    ({"start": "2026-09-15T09:00:00.789Z"}, _read("2026-09-15T09:00:00.000Z"), True),
    # Without an offset and without time_zone: UTC.
    ({"start": "2026-09-15T09:00:00"}, _read("2026-09-15T09:00:00.000Z"), True),
    ({"start": "2026-09-15T09:00:00"}, _read("2026-09-15T09:00:00.000+02:00"), False),
    # With time_zone and no offset: the local time there. Notion reads it back as
    # that local time with its offset and no time_zone: by the moment.
    ({"start": "2026-09-15T09:00:00", "time_zone": "America/Los_Angeles"},
     _read("2026-09-15T09:00:00.000-07:00"), True),
    ({"start": "2026-09-15T09:00:00", "time_zone": "America/Los_Angeles"},
     _read("2026-09-15T16:00:00.000+00:00"), True),
    ({"start": "2026-09-15T09:00:00", "time_zone": "America/Los_Angeles"},
     _read("2026-09-15T09:00:00.000+00:00"), False),
    ({"start": "2026-09-15T09:00:00", "time_zone": "America/Los_Angeles"},
     _read("2026-09-15T09:00:00.000-08:00"), False),
    # A read that names another zone is another date.
    ({"start": "2026-09-15T09:00:00", "time_zone": "Europe/Berlin"},
     _read("2026-09-15T09:00:00", time_zone="Europe/Paris"), False),
    # end: null is null, else the same rule.
    ({"start": "2026-09-15", "end": "2026-09-17"}, _read("2026-09-15", "2026-09-17"), True),
    ({"start": "2026-09-15", "end": "2026-09-17"}, _read("2026-09-15"), False),
    ({"start": "2026-09-15T09:00:00Z", "end": "2026-09-15T10:00:00Z"},
     _read("2026-09-15T11:00:00+02:00", "2026-09-15T12:00:00.999+02:00"), True),
])
def test_dates_are_compared_by_meaning(written: dict, read: dict, same: bool) -> None:
    assert landed(plan(DATE, written), read) is same


def test_a_written_null_date_and_a_read_null_date_are_the_same() -> None:
    assert landed(plan(DATE, None), {"id": "edue", "type": "date", "date": None}) is True
    assert landed(plan(DATE, None), _read("2026-09-15")) is False


# An offset is a zone to `[sync] timezone`, not to a date of Notion.
@pytest.mark.parametrize("zone", ["Mars/Olympus", "", "Europe", "+02:00", 7])
def test_a_time_zone_that_is_no_iana_zone_is_invalid_value(zone: object) -> None:
    with pytest.raises(Refused) as caught:
        plan(DATE, {"start": "2026-09-15T09:00:00", "time_zone": zone})
    assert caught.value.code == "invalid_value"
