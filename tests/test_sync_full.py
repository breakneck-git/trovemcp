"""A full pass of one collection: listing, page upserts, `gone_at`, the journal.

Notion is the fake on 127.0.0.1 and the database a fresh file per test. Every id
and value is invented.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from db_fixtures import host_settings, page_id, upsert_one
from failing_database import FULL, disk_full
from fake_notion import FakeNotion, database_of
from interrupting import Interrupting
from support import NOTION_VERSION, client_for

from trove import db
from trove.catalog import Catalog
from trove.notion import (
    REFUSALS_IN_A_ROW,
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    NotionUnavailable,
    Stopped,
)
from trove.server import Tools
from trove.settings import Settings, Source, SyncSettings
from trove.sync import passes, relations, write

DS = "00000000-0000-4000-8000-0000000000d1"
BARE_DS = DS.replace("-", "")
OTHER_DS = "00000000-0000-4000-8000-0000000000d2"
T0 = "2026-10-17T07:00:00.000Z"
T1 = "2026-10-17T07:15:00.000Z"
T2 = "2026-10-17T07:30:00.000Z"
T3 = "2026-10-17T07:45:00.000Z"


def make_page(n: int, title: str = "Loan", edited: str = "2026-10-16T10:00:00.000Z") -> dict:
    # The API keys properties by name; each carries its id.
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": edited,
        "properties": {
            "Name": {
                "id": "title",
                "type": "title",
                "title": [{"type": "text", "text": {"content": f"{title} {n}", "link": None},
                           "annotations": {}, "plain_text": f"{title} {n}"}],
            },
            "Fee": {"id": "pts", "type": "number", "number": n},
        },
    }


SOURCE = Source(name="loans", data_source_id=DS)
SETTINGS = host_settings(SOURCE)


@pytest.fixture
def fake():
    with FakeNotion() as fake:
        fake.add_source(DS, {"title": [], "properties": {}})
        yield fake


def fill(fake: FakeNotion, count: int, **kwargs) -> None:
    for n in range(1, count + 1):
        fake.put_page(DS, make_page(n, **kwargs))


def state(conn) -> dict:
    return dict(conn.execute("SELECT * FROM sync_state WHERE collection='loans'").fetchone())


def page_row(conn, n: int):
    return conn.execute("SELECT * FROM pages WHERE id=?", (page_id(n),)).fetchone()


def runs(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM sync_runs ORDER BY id")]


def page_gets(fake: FakeNotion) -> list[str]:
    """The ids of the pages read one by one, in request order."""
    return [path.rsplit("/", 1)[1] for method, path, *_ in fake.requests
            if method == "GET" and path.startswith("/v1/pages/")]


def gone_count(conn) -> int:
    return conn.execute("SELECT count(*) FROM pages WHERE gone_at IS NOT NULL").fetchone()[0]


def test_first_full_pass_writes_all(fake, conn) -> None:
    fill(fake, 250)
    counters = passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, T0)

    queries = [r for r in fake.requests if r[1].endswith("/query")]
    assert len(queries) == 3  # 100 + 100 + 50
    assert conn.execute("SELECT count(*) FROM pages").fetchone()[0] == 250
    st = state(conn)
    assert st["pages_live"] == 250
    assert st["full_success_at"] == T0
    assert st["full_error"] is None
    assert st["attempt_at"] == T0 and st["attempt_kind"] == "full"
    assert st["attempt_error"] is None
    assert st["data_rev"] > 0
    (run,) = runs(conn)
    assert (run["kind"], run["collection"], run["ok"]) == ("full", "loans", 1)
    assert run["pages_read"] == 250
    assert run["started_at"] == T0
    assert run["requests"] == 4  # the schema, then 3 query pages
    assert counters.pages_read == 250
    # Stored by property id, in API form.
    row = page_row(conn, 7)
    assert '"pts"' in row["props_json"] and '"Fee"' not in row["props_json"]
    assert row["gone_at"] is None and row["synced_at"] == T0


def test_a_page_is_stored_without_the_signed_link_of_a_file_notion_hosts(fake, conn) -> None:
    signed = "https://hosted.example.test/plan.png?signature=z"
    page = make_page(1)
    page["properties"]["Plan"] = {"id": "efil", "type": "files", "files": [
        {"name": "plan.png", "type": "file",
         "file": {"url": signed, "expiry_time": "2026-10-17T10:00:00.000Z"}}]}
    fake.put_page(DS, page)

    passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, T0)

    stored = json.loads(page_row(conn, 1)["props_json"])
    assert stored["efil"]["files"] == [{"name": "plan.png", "type": "file", "file": {}}]


@pytest.mark.parametrize("edited", ["not a time", "2026-10-16T10:00:00", ""])
def test_page_with_no_edit_time_is_refused_and_the_pass_goes_on(
    fake, conn, caplog, edited
) -> None:
    fill(fake, 3)
    fake.put_page(DS, make_page(2, edited=edited))
    counters = passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, T0)

    assert page_row(conn, 2) is None
    assert page_row(conn, 1) is not None and page_row(conn, 3) is not None
    assert counters.pages_refused == 1 and counters.pages_read == 3
    (run,) = runs(conn)
    assert (run["ok"], run["pages_refused"], run["pages_upserted"]) == (1, 1, 2)
    assert state(conn)["full_success_at"] == T0
    assert page_id(2) in caplog.text and repr(edited) in caplog.text


def test_stored_page_whose_edit_time_breaks_keeps_its_row_and_is_not_gone(
    fake, conn
) -> None:
    fill(fake, 2)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    before = dict(page_row(conn, 2))

    fake.put_page(DS, make_page(2, title="Edited", edited="not a time"))
    passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert dict(page_row(conn, 2)) == before  # neither written nor touched
    assert page_gets(fake) == []  # seen: no candidate for gone
    assert runs(conn)[-1]["pages_refused"] == 1 and state(conn)["full_success_at"] == T1


def test_page_missing_from_listing_gets_gone_at(fake, conn) -> None:
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    rev = state(conn)["data_rev"]

    fake.trash(page_id(2))  # read by id it answers in_trash: true
    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert page_gets(fake) == [page_id(2)]
    row = page_row(conn, 2)
    assert row is not None  # not erased
    assert row["gone_at"] == T1
    assert page_row(conn, 1)["gone_at"] is None
    st = state(conn)
    assert st["pages_live"] == 2
    assert st["data_rev"] > rev
    assert counters.pages_gone == 1
    assert runs(conn)[-1]["pages_gone"] == 1


def test_a_403_marks_no_page_gone(fake, conn) -> None:
    """404 is Notion's answer for a page that is not there or not shared; 403
    (`restricted_resource`) says the token lacks a permission or the workspace is past
    a limit: the page stays live, unchecked, till the next full pass."""
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    fake.hide(page_id(3))
    fake.fail(rf"/pages/{page_id(3)}$", 403, times=1, code="restricted_resource")
    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert page_gets(fake) == [page_id(3)]
    assert page_row(conn, 3)["gone_at"] is None
    assert counters.pages_gone == 0 and counters.gone_unchecked == 1

    fake.delete(page_id(3))  # now a 404
    passes.full_pass(conn, client, SETTINGS, SOURCE, T2)
    assert page_row(conn, 3)["gone_at"] == T2


@pytest.mark.parametrize("flag", ["in_trash", "is_archived", "archived"])
def test_gone_confirmed_by_each_flag(fake, conn, flag) -> None:
    fill(fake, 2)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    fake.put_page(DS, {**make_page(2), flag: True})
    fake.hide(page_id(2))
    passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert page_row(conn, 2)["gone_at"] == T1


MOVED_OUT = [
    {"type": "page_id", "page_id": "00000000-0000-4000-8000-0000000000aa"},
    {"type": "workspace", "workspace": True},
    {"type": "block_id", "block_id": "00000000-0000-4000-8000-0000000000bb"},
]


@pytest.mark.parametrize(
    "parent",
    [
        {"type": "data_source_id", "data_source_id": OTHER_DS, "database_id": "db-1"},
        # A wiki database: Notion names it, not its data source.
        {"type": "database_id", "database_id": database_of(OTHER_DS)},
        *MOVED_OUT,
    ],
)
def test_moved_to_a_parent_the_sync_does_not_read_is_gone(fake, conn, parent) -> None:
    settings = replace(SETTINGS, sync=replace(SETTINGS.sync, exclude=(db.PAGES,)))
    fill(fake, 2)
    client = client_for(fake)
    passes.full_pass(conn, client, settings, SOURCE, T0)

    fake.set_parent(page_id(2), parent)  # alive, no flags, but somewhere else
    counters = passes.full_pass(conn, client, settings, SOURCE, T1)

    assert page_gets(fake) == [page_id(2)]
    assert page_row(conn, 2)["gone_at"] == T1
    assert counters.pages_gone == 1 and counters.gone_refuted == 0


@pytest.mark.parametrize("parent", MOVED_OUT)
def test_moved_out_of_the_databases_goes_to_the_pages(fake, conn, parent) -> None:
    fill(fake, 2)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    fake.set_parent(page_id(2), parent)
    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert page_gets(fake) == [page_id(2)]
    row = page_row(conn, 2)
    assert (row["data_source_id"], row["gone_at"]) == (db.PAGES, None)
    assert (counters.pages_gone, counters.pages_upserted, counters.gone_refuted) == (0, 1, 0)


@pytest.mark.parametrize("configured", [BARE_DS, BARE_DS.upper(), DS.upper()])
def test_own_parent_matches_whatever_the_id_spelling(conn, configured) -> None:
    # trove.toml may hold the id without dashes or in capitals; the API answers
    # with the dashed lower-case form.
    source = Source(name="loans", data_source_id=configured)
    settings = Settings(sync=SyncSettings(), host=SETTINGS.host, sources=(source,))
    with FakeNotion() as fake:
        fake.add_source(configured, {"title": [], "properties": {}})
        for n in (1, 2):
            fake.put_page(configured, make_page(n))
        client = client_for(fake)
        passes.full_pass(conn, client, settings, source, T0)

        fake.set_parent(page_id(2), {"type": "data_source_id", "data_source_id": DS})
        counters = passes.full_pass(conn, client, settings, source, T1)

        assert page_gets(fake) == [page_id(2)]
    assert page_row(conn, 2)["gone_at"] is None
    assert counters.gone_refuted == 1 and counters.pages_gone == 0


def test_moved_into_synced_collection_is_there_at_once(fake, conn) -> None:
    other = Source(name="members", data_source_id=OTHER_DS)
    settings = Settings(sync=SyncSettings(), host=SETTINGS.host, sources=(SOURCE, other))
    fake.add_source(OTHER_DS, {"title": [], "properties": {}})
    fill(fake, 2)
    client = client_for(fake)
    passes.full_pass(conn, client, settings, SOURCE, T0)
    passes.full_pass(conn, client, settings, other, T0)

    fake.set_parent(
        page_id(2), {"type": "data_source_id", "data_source_id": OTHER_DS, "database_id": "db-1"}
    )
    passes.full_pass(conn, client, settings, SOURCE, T1)

    row = page_row(conn, 2)
    assert row["gone_at"] is None
    assert row["data_source_id"] == OTHER_DS

    passes.full_pass(conn, client, settings, other, T1)
    assert dict(page_row(conn, 2)) == dict(row)


@pytest.mark.parametrize(
    "parent",
    [
        {},
        {"data_source_id": OTHER_DS},
        {"type": "database_id"},
        {"type": "database_id", "database_id": 7},
        {"type": "agent_id", "agent_id": "a-1"},
        {"type": "data_source_id"},
    ],
)
def test_unknown_parent_shape_is_refuted(fake, conn, parent) -> None:
    fill(fake, 2)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    fake.set_parent(page_id(2), parent)
    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert page_gets(fake) == [page_id(2)]
    assert page_row(conn, 2)["gone_at"] is None
    assert counters.gone_refuted == 1 and counters.pages_gone == 0


@pytest.mark.parametrize("spelled", [str, str.upper, lambda i: i.replace("-", "")])
def test_a_row_of_a_synced_wiki_database_stays(fake, conn, spelled) -> None:
    """Notion names the parent of a row of a wiki database by the database: the one
    the data source of the collection is in is its own, whatever the id's spelling."""
    fill(fake, 2)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    own = {"type": "database_id", "database_id": spelled(database_of(DS))}
    fake.set_parent(page_id(2), own)  # the listing skips it, too
    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert page_gets(fake) == [page_id(2)]
    assert page_row(conn, 2)["gone_at"] is None
    assert counters.gone_refuted == 1 and counters.pages_gone == 0


@pytest.mark.parametrize("ds", [DS, OTHER_DS])
def test_a_database_parent_tells_nothing_where_the_schema_names_no_database(
    fake, conn, ds
) -> None:
    """Neither of a row of the database synced nor of any other: the row stays."""
    fill(fake, 2)
    del fake.source(DS)["parent"]
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    fake.set_parent(page_id(2), {"type": "database_id", "database_id": database_of(ds)})
    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert page_row(conn, 2)["gone_at"] is None
    assert counters.gone_refuted == 1


def test_listing_skip_is_refuted(fake, conn) -> None:
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    rev = state(conn)["data_rev"]

    fake.hide(page_id(2))  # skipped by the listing, alive when read by id
    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert page_gets(fake) == [page_id(2)]
    assert page_row(conn, 2)["gone_at"] is None
    assert page_row(conn, 2)["synced_at"] == T0  # the row is left as it was
    assert counters.gone_refuted == 1 and counters.pages_gone == 0
    run = runs(conn)[-1]
    assert (run["gone_refuted"], run["pages_gone"], run["ok"]) == (1, 0, 1)
    st = state(conn)
    assert st["data_rev"] == rev
    assert st["pages_live"] == 3


def test_empty_listing_hides_nothing(fake, conn) -> None:
    fill(fake, 30)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    for n in range(1, 31):
        fake.hide(page_id(n))
    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    checked = page_gets(fake)
    assert len(checked) == len(set(checked)) == 25  # capped
    assert counters.gone_refuted == 25 and counters.gone_unchecked == 5
    assert (runs(conn)[-1]["gone_refuted"], runs(conn)[-1]["gone_unchecked"]) == (25, 5)
    assert gone_count(conn) == 0
    assert state(conn)["pages_live"] == 30


def test_gone_check_capped(fake, conn) -> None:
    fill(fake, 31)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    for n in range(1, 31):
        fake.delete(page_id(n))
    first = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert first.pages_gone == 25 and first.gone_unchecked == 5
    assert runs(conn)[-1]["gone_unchecked"] == 5
    assert len(page_gets(fake)) == 25
    assert gone_count(conn) == 25

    second = passes.full_pass(conn, client, SETTINGS, SOURCE, T2)

    assert second.pages_gone == 5 and second.gone_unchecked == 0
    assert len(page_gets(fake)) == 30
    assert gone_count(conn) == 30
    assert page_row(conn, 31)["gone_at"] is None
    assert state(conn)["pages_live"] == 1


def test_a_candidate_not_served_leaves_the_others_to_be_checked(fake, conn) -> None:
    fill(fake, 4)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    deleted = [page_id(n) for n in (1, 2, 3)]
    for pid in deleted:
        fake.delete(pid)
    first = min(deleted, key=lambda i: hashlib.sha256((T1 + i).encode()).hexdigest())
    fake.fail(rf"^/v1/pages/{first}$", 503, times=100)

    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    for pid in deleted:
        row = conn.execute("SELECT gone_at FROM pages WHERE id = ?", (pid,)).fetchone()
        assert row[0] == (None if pid == first else T1), pid
    assert (counters.pages_gone, counters.gone_unchecked) == (2, 1)
    assert runs(conn)[-1]["ok"] == 1


def test_five_candidates_not_served_end_the_checks_not_the_pass(fake, conn) -> None:
    fill(fake, 9)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    for n in range(1, 9):
        fake.delete(page_id(n))
    fake.fail(r"^/v1/pages/[^/]+$", 503, times=1000)

    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert len(set(page_gets(fake))) == 5
    assert (counters.pages_gone, counters.gone_unchecked) == (0, 8)
    assert runs(conn)[-1]["ok"] == 1
    assert state(conn)["full_success_at"] == T1


def test_a_candidate_not_served_for_a_moment_waits_for_the_next_pass(fake, conn) -> None:
    fill(fake, 5)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    for n in (1, 2, 3):
        fake.delete(page_id(n))
    # The first GET goes through; the second fails on every retry.
    fake.fail(r"^/v1/pages/[^/]+$", 500, times=3, after=1)
    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    checked = page_gets(fake)
    first, failed = checked[0], checked[1]
    assert checked[:4] == [first] + [failed] * 3
    for n in (1, 2, 3):
        assert page_row(conn, n)["gone_at"] == (None if page_id(n) == failed else T1)
    assert counters.pages_gone == 2 and counters.gone_unchecked == 1
    run = runs(conn)[-1]
    assert (run["ok"], run["error"], run["pages_gone"], run["gone_unchecked"]) == (1, None, 2, 1)
    st = state(conn)
    assert st["full_success_at"] == T1
    assert st["full_error"] is None and st["attempt_error"] is None


# 408 and 409 (conflict_error) are of the moment, not of the page: read again later.
@pytest.mark.parametrize(
    ("status", "code"),
    [(401, "unauthorized"), (408, "request_timeout"), (409, "conflict_error"),
     (429, "rate_limited")],
)
def test_other_get_failure_stops_checks_not_pass(fake, conn, status, code) -> None:
    fill(fake, 4)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    for n in (1, 2, 3):
        fake.delete(page_id(n))
    fake.fail(r"^/v1/pages/[^/]+$", status, times=10, retry_after="0", code=code)
    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert len(set(page_gets(fake))) == 1  # nothing after the first candidate
    assert gone_count(conn) == 0
    assert counters.pages_gone == 0 and counters.gone_unchecked == 3
    assert runs(conn)[-1]["ok"] == 1
    assert state(conn)["full_success_at"] == T1


@pytest.mark.parametrize(("status", "code"),
                         [(400, "validation_error"), (403, "restricted_resource")])
def test_a_candidate_refused_for_itself_does_not_stop_the_others_and_is_told(
    fake, conn, caplog, status, code
) -> None:
    # A page Notion answers 400 for on every read (one it no longer serves as a page)
    # is not gone; it is said, and the other candidates are still read though it
    # comes first in the order of the checks.
    fill(fake, 4)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    deleted = [page_id(n) for n in (1, 2, 3)]
    for pid in deleted:
        fake.delete(pid)
    first = min(deleted, key=lambda i: hashlib.sha256((T1 + i).encode()).hexdigest())
    fake.fail(rf"^/v1/pages/{first}$", status, times=100, code=code)

    with caplog.at_level(logging.WARNING, logger="trove.sync"):
        counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    for pid in deleted:
        row = conn.execute("SELECT gone_at FROM pages WHERE id = ?", (pid,)).fetchone()
        assert row[0] == (None if pid == first else T1), pid
    assert counters.pages_gone == 2 and counters.gone_unchecked == 1
    assert runs(conn)[-1]["ok"] == 1
    told = [r.getMessage() for r in caplog.records if first in r.getMessage()]
    assert len(told) == 1 and str(status) in told[0] and code in told[0]


@pytest.mark.parametrize(("status", "code"),
                         [(400, "validation_error"), (403, "restricted_resource")])
def test_refusals_alike_on_every_candidate_stop_the_checks_not_the_pass(
    fake, conn, status, code
) -> None:
    # A 400 that answers every read alike (a header Notion no longer takes) is not
    # the pages' own: past a few alike in a row the rest are not asked for.
    fill(fake, 10)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    for n in range(1, 9):
        fake.delete(page_id(n))
    fake.fail(r"^/v1/pages/[^/]+$", status, times=100, code=code)

    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    # The refusals, then one live page asked for to tell: refused alike as well.
    gets = page_gets(fake)
    assert len(gets) == REFUSALS_IN_A_ROW + 1
    assert gets[-1] in (page_id(9), page_id(10))
    assert gone_count(conn) == 0
    assert counters.pages_gone == 0 and counters.gone_unchecked == 8
    assert runs(conn)[-1]["ok"] == 1


@pytest.mark.parametrize(("status", "code"),
                         [(400, "validation_error"), (403, "restricted_resource")])
def test_refusals_alike_of_the_pages_own_do_not_stop_the_checks(
    fake, conn, status, code
) -> None:
    # More than REFUSALS_IN_A_ROW candidates refused in a row, but a live page
    # is read: they are the pages' own, and every candidate is checked.
    fill(fake, 10)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    refused = [page_id(n) for n in range(1, REFUSALS_IN_A_ROW + 3)]
    deleted = [page_id(n) for n in range(REFUSALS_IN_A_ROW + 3, 10)]
    for pid in refused + deleted:
        fake.delete(pid)
    for pid in refused:
        fake.fail(rf"^/v1/pages/{pid}$", status, times=100, code=code)

    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert counters.pages_gone == len(deleted)
    assert counters.gone_unchecked == len(refused)
    assert page_id(10) in page_gets(fake)  # the probe


@pytest.mark.parametrize("answered", ["gone", "live"])
def test_a_candidate_answered_between_refusals_starts_their_count_anew(
    fake, conn, answered
) -> None:
    # Refused and answered candidates (gone, or live and missed by the listing)
    # alternate in the order of the checks: never REFUSALS_IN_A_ROW refusals in a
    # row, so no live page is asked for.
    count = 2 * REFUSALS_IN_A_ROW + 2
    fill(fake, count + 1)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    candidates = [page_id(n) for n in range(1, count + 1)]
    for pid in candidates:
        if answered == "gone":
            fake.delete(pid)
        else:
            fake.hide(pid)
    order = sorted(candidates, key=lambda i: hashlib.sha256((T1 + i).encode()).hexdigest())
    for pid in order[0::2]:
        fake.fail(rf"^/v1/pages/{pid}$", 400, times=100, code="validation_error")

    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert page_id(count + 1) not in page_gets(fake)
    assert counters.pages_gone == (count // 2 if answered == "gone" else 0)
    assert counters.gone_unchecked == count // 2


def test_stuck_candidates_do_not_starve(fake, conn) -> None:
    # 25 pages the listing skips but Notion serves live, and 5 really deleted,
    # all after them by id: an order by id would check the live ones forever.
    fill(fake, 31)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    for n in range(1, 26):
        fake.hide(page_id(n))
    for n in range(26, 31):
        fake.delete(page_id(n))

    starts = ["2026-10-17T07:15:00.000Z", "2026-10-17T07:30:00.000Z",
              "2026-10-17T07:45:00.000Z", "2026-10-17T08:00:00.000Z"]
    for start in starts:
        passes.full_pass(conn, client, SETTINGS, SOURCE, start)

    assert [page_row(conn, n)["gone_at"] is not None for n in range(26, 31)] == [True] * 5
    assert gone_count(conn) == 5


def test_listing_error_marks_nothing_gone(fake, conn) -> None:
    fill(fake, 250)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    # Every page edited, one trashed; then the third cursor fails on every retry.
    fill(fake, 250, title="Edited", edited="2026-10-17T07:10:00.000Z")
    fake.trash(page_id(250))
    fake.fail(r"/query$", 500, times=3, after=2)
    with pytest.raises(NotionUnavailable):
        passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert conn.execute("SELECT count(*) FROM pages WHERE gone_at IS NOT NULL").fetchone()[0] == 0
    st = state(conn)
    assert st["full_success_at"] == T0
    assert st["full_error"]
    assert st["attempt_at"] == T1 and st["attempt_error"]
    assert st["pages_live"] == 250
    edited = conn.execute(
        "SELECT count(*) FROM pages WHERE props_json LIKE '%Edited%'"
    ).fetchone()[0]
    assert edited == 200
    assert '"Edited 249"' not in page_row(conn, 249)["props_json"]
    run = runs(conn)[-1]
    assert (run["kind"], run["ok"]) == ("full", 0)
    assert run["error"] and run["pages_read"] == 200


def test_listing_without_cursor_marks_nothing_gone(fake, conn) -> None:
    fill(fake, 250)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    fake.delete(page_id(250))
    fake.drop_next_cursor()
    with pytest.raises(NotionIncomplete):
        passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert conn.execute("SELECT count(*) FROM pages WHERE gone_at IS NOT NULL").fetchone()[0] == 0
    st = state(conn)
    assert st["full_success_at"] == T0
    assert st["attempt_at"] == T1 and st["attempt_error"]
    assert st["pages_live"] == 250


def test_listing_without_has_more_marks_nothing_gone(fake, conn) -> None:
    fill(fake, 250)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    fake.delete(page_id(250))
    fake.drop_has_more()
    with pytest.raises(NotionIncomplete):
        passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert gone_count(conn) == 0
    st = state(conn)
    assert st["full_success_at"] == T0
    assert st["attempt_at"] == T1 and st["attempt_error"]
    assert page_gets(fake) == []


def test_interrupted_pass_records_the_attempt_error(fake, conn, monkeypatch) -> None:
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    real = relations.complete
    calls = []

    def interrupted(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    monkeypatch.setattr(relations, "complete", interrupted)
    fake.delete(page_id(3))
    with pytest.raises(KeyboardInterrupt):
        passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    st = state(conn)
    assert st["attempt_at"] == T1 and st["attempt_error"] == "KeyboardInterrupt"
    assert st["full_success_at"] == T0
    assert gone_count(conn) == 0
    run = runs(conn)[-1]
    assert (run["ok"], run["error"]) == (0, "KeyboardInterrupt")
    assert not conn.in_transaction


def test_pass_outcome_is_written_in_one_transaction(fake, conn, monkeypatch) -> None:
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    def boom(*args, **kwargs):
        raise RuntimeError("journal write failed")

    monkeypatch.setattr(write, "write_run", boom)
    with pytest.raises(RuntimeError):
        passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    # Neither the state nor the journal shows a pass whose outcome was not written.
    assert state(conn)["full_success_at"] == T0
    assert len(runs(conn)) == 1
    assert not conn.in_transaction


def test_restored_page_clears_gone_at(fake, conn) -> None:
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    fake.trash(page_id(3))
    passes.full_pass(conn, client, SETTINGS, SOURCE, T1)
    assert page_row(conn, 3)["gone_at"] == T1
    rev = state(conn)["data_rev"]

    fake.restore(page_id(3))
    passes.full_pass(conn, client, SETTINGS, SOURCE, T2)

    assert page_row(conn, 3)["gone_at"] is None
    st = state(conn)
    assert st["pages_live"] == 3
    assert st["data_rev"] > rev


def restored_while_checked(conn, client: NotionClient, fake: FakeNotion, source: Source,
                           pid: str, last_read: str = "get_page") -> None:
    """Notion answers the pass's check of `pid` in the trash; right after that
    answer the daemon, with a client of its own, restores the page and writes it
    through as `restore_page` does, before the pass marks anything. `last_read`: the
    read whose answer ends the check."""
    read = getattr(client, last_read)
    daemon = client_for(fake)

    def checked(page_id: str) -> dict:
        page = read(page_id)
        if page_id == pid:
            answered = client.received_at()
            assert answered is not None
            while db.utc_now() <= answered:  # the restore comes after, not in the same ms
                pass
            fake.clear_failures()
            fake.restore(pid)
            live = daemon.get_page(pid)
            props = {p["id"]: p for p in live["properties"].values()}
            upsert_one(conn, source, live, props, "v-restored", None, db.utc_now(),
                       fetched_at=daemon.received_at())
        return page

    setattr(client, last_read, checked)


def test_page_restored_during_the_gone_check_is_not_marked_gone(fake, conn) -> None:
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    conn.execute("INSERT INTO bodies(page_id, markdown, render_rev, page_edited_at, synced_at) "
                 "VALUES (?, 'kept', 1, ?, ?)", (page_id(3), T0, T0))
    fake.trash(page_id(3))
    restored_while_checked(conn, client, fake, SOURCE, page_id(3))

    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert page_row(conn, 3)["gone_at"] is None
    assert conn.execute("SELECT markdown FROM bodies WHERE page_id = ?",
                        (page_id(3),)).fetchone()[0] == "kept"
    assert counters.pages_gone == 0
    assert state(conn)["pages_live"] == 3


def test_page_written_after_the_answer_that_it_is_a_database_is_not_marked_gone(
    fake, conn
) -> None:
    """The mark of a page found to be a database is dated by that answer too."""
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    pid = page_id(3)
    fake.trash(pid)
    fake.fail(rf"^/v1/pages/{pid}$", 400, times=1, code="validation_error")
    fake.fail(rf"^/v1/blocks/{pid}$", 200, times=1,
              raw=json.dumps({"id": pid, "type": "child_database"}).encode())
    restored_while_checked(conn, client, fake, SOURCE, pid, last_read="get_block")

    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert page_row(conn, 3)["gone_at"] is None
    assert page_row(conn, 3)["version"] == "v-restored"
    assert (counters.pages_gone, counters.gone_unchecked) == (0, 0)


def test_page_restored_before_a_later_gone_answer_is_still_not_marked_gone(fake, conn) -> None:
    """The marks are dated by the first answer that showed a page gone, not the
    last: the restored page is checked first, another candidate is confirmed
    gone after the restore was written."""
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    # The order the check reads its candidates in, at the start of the next pass.
    first, second = sorted([page_id(2), page_id(3)],
                           key=lambda i: hashlib.sha256((T1 + i).encode()).hexdigest())
    fake.trash(first)
    fake.trash(second)
    restored_while_checked(conn, client, fake, SOURCE, first)

    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert page_gets(fake) == [first, first, second]  # the check, the daemon's read, the check
    gone_at = dict(conn.execute("SELECT id, gone_at FROM pages WHERE id IN (?, ?)",
                                (first, second)).fetchall())
    assert gone_at == {first: None, second: T1}
    assert counters.pages_gone == 1


# -- a time of reading later than the clock --------------------------------------------

AHEAD = "2026-10-17T09:00:00.000Z"  # what the host's clock says at T0, two hours ahead


def read_while_ahead(fake, conn, client, monkeypatch, count: int) -> None:
    """`count` pages read by a full pass while the host's clock is ahead, which is put
    right after it, at T1."""
    fill(fake, count)
    monkeypatch.setattr(db, "utc_now", lambda: AHEAD)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    assert page_row(conn, 1)["fetched_at"] == AHEAD
    monkeypatch.setattr(db, "utc_now", lambda: T1)


def test_a_page_read_while_the_clock_was_ahead_is_marked_gone(fake, conn, monkeypatch) -> None:
    client = client_for(fake)
    read_while_ahead(fake, conn, client, monkeypatch, 4)
    fake.trash(page_id(3))
    fake.delete(page_id(4))

    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert [page_row(conn, n)["gone_at"] for n in (1, 2, 3, 4)] == [None, None, T1, T1]
    assert counters.pages_gone == 2
    assert {page_row(conn, n)["fetched_at"] for n in (1, 2, 3, 4)} == {T1}

    # The same pass again changes nothing.
    rev = rev_of(conn)
    monkeypatch.setattr(db, "utc_now", lambda: T2)
    again = passes.full_pass(conn, client, SETTINGS, SOURCE, T2)
    assert (again.pages_gone, again.pages_upserted, rev_of(conn)) == (0, 0, rev)
    assert [page_row(conn, n)["gone_at"] for n in (1, 2, 3, 4)] == [None, None, T1, T1]


def test_an_edit_in_the_same_minute_is_written_over_a_page_read_while_ahead(
    fake, conn, monkeypatch
) -> None:
    """Notion gives the edit time to the minute: a second edit in it leaves
    `last_edited_time` as it is, and only the time of reading tells the answers apart."""
    client = client_for(fake)
    read_while_ahead(fake, conn, client, monkeypatch, 1)
    fill(fake, 1, title="Edited")  # at the same last_edited_time

    passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert "Edited 1" in page_row(conn, 1)["props_json"]


def test_a_page_marked_gone_while_the_clock_was_ahead_comes_back(
    fake, conn, monkeypatch
) -> None:
    client = client_for(fake)
    fill(fake, 2)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    monkeypatch.setattr(db, "utc_now", lambda: AHEAD.replace("2026", "2027"))
    fake.trash(page_id(2))
    passes.full_pass(conn, client, SETTINGS, SOURCE, T1)
    assert page_row(conn, 2)["gone_at"] == T1

    monkeypatch.setattr(db, "utc_now", lambda: T2)
    fake.restore(page_id(2))
    passes.full_pass(conn, client, SETTINGS, SOURCE, T2)

    assert page_row(conn, 2)["gone_at"] is None


def test_a_row_made_this_very_moment_stays_over_an_older_answer(conn, monkeypatch) -> None:
    """The time now is no time ahead: a row written in the same millisecond is newer
    than an answer that came before it."""
    monkeypatch.setattr(db, "utc_now", lambda: T2)
    write.ensure_source(conn, SOURCE, None)
    page = make_page(1)
    upsert_one(conn, SOURCE, page, {}, "v-new", None, T2, fetched_at=T2)

    assert write.mark_gone(conn, SOURCE, [page_id(1)], T1, fetched_at=T1) == 0
    old = upsert_one(conn, SOURCE, page, {}, "v-old", None, T1, fetched_at=T1)

    assert (old.changed, page_row(conn, 1)["version"]) == (False, "v-new")
    assert page_row(conn, 1)["gone_at"] is None


@pytest.mark.parametrize("back_before_the_write", [False, True])
def test_a_page_restored_during_the_check_stays_though_the_clock_goes_back(
    fake, conn, monkeypatch, back_before_the_write: bool
) -> None:
    """The check reads the page in the trash, the daemon restores it and writes the row,
    and the host's clock is set back before that write or right after it: no time of
    reading tells which was first, only that the row is not the one the check began with."""
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    answered, back = "2026-12-01T07:20:00.000Z", "2026-12-01T06:20:00.000Z"
    clock = [answered]
    monkeypatch.setattr(db, "utc_now", lambda: clock[0])
    conn.execute("UPDATE pages SET fetched_at = ?", (T0,))
    fake.trash(page_id(2))
    fake.trash(page_id(3))
    real = passes._confirmed_gone

    def checked(*args, **kwargs):
        found = real(*args, **kwargs)
        clock[0] = back if back_before_the_write else "2026-12-01T07:20:05.000Z"
        fake.restore(page_id(2))
        upsert_one(conn, SOURCE, make_page(2), {}, "v-restored", None, clock[0],
                   fetched_at=clock[0])
        clock[0] = back
        return found

    monkeypatch.setattr(passes, "_confirmed_gone", checked)
    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert [page_row(conn, n)["gone_at"] for n in (1, 2, 3)] == [None, None, T1]
    assert counters.pages_gone == 1


@pytest.mark.parametrize("gone", [False, True])
def test_an_older_edit_read_before_does_not_replace_a_row_from_a_clock_since_set_back(
    conn, monkeypatch, gone: bool
) -> None:
    """The row's time is ahead of the clock now, so it says nothing by itself; Notion's
    edit time, earlier in the answer, says the answer is the older one. A row marked gone
    is not kept by it: its edit time is from before it went."""
    ahead = "2026-10-17T07:20:05.000Z"
    monkeypatch.setattr(db, "utc_now", lambda: ahead)
    write.ensure_source(conn, SOURCE, None)
    upsert_one(conn, SOURCE, make_page(1, edited="2026-10-17T07:20:00.000Z"), {},
               "v-daemon", None, ahead, fetched_at=ahead)
    if gone:
        write.mark_gone(conn, SOURCE, [page_id(1)], ahead)
    monkeypatch.setattr(db, "utc_now", lambda: "2026-10-17T07:19:00.000Z")

    upsert_one(conn, SOURCE, make_page(1), {}, "v-old", None, T1,
               fetched_at="2026-10-17T07:18:00.000Z")

    row = page_row(conn, 1)
    assert (row["version"], row["gone_at"]) == ("v-old" if gone else "v-daemon", None)


def test_upsert_reports_revived(conn) -> None:
    write.ensure_source(conn, SOURCE, None)
    page = make_page(1)
    props = {p["id"]: p for p in page["properties"].values()}
    first = upsert_one(conn, SOURCE, page, props, "v1", None, T0)
    assert (first.changed, first.revived) == (True, False)
    write.mark_gone(conn, SOURCE, [page_id(1)], T1)
    again = upsert_one(conn, SOURCE, page, props, "v1", None, T2)
    assert (again.changed, again.revived) == (True, True)


def test_unchanged_reread_keeps_data_rev(fake, conn) -> None:
    fill(fake, 5)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    rev = state(conn)["data_rev"]

    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert state(conn)["data_rev"] == rev
    assert page_row(conn, 4)["synced_at"] == T0  # not written again
    assert counters.pages_upserted == 0


# -- a page listed as it is stored is not written ----------------------------


def _editor(name: str) -> dict:
    """A property a person stands in: a change of the name alone moves no version."""
    return {"Editor": {"id": "edby", "type": "last_edited_by", "last_edited_by": {
        "object": "user", "id": "00000000-0000-4000-8000-00000000abcd", "type": "person",
        "name": name}}}


def _full_page() -> dict:
    page = make_page(1)
    return {**page, "icon": {"type": "emoji", "emoji": "📕"},
            "properties": {**page["properties"], **_editor("Example Person")}}


@pytest.mark.parametrize("change, column, held", [
    (lambda page: page["properties"]["Fee"].update(number=77), "props_json", "77"),
    (lambda page: page.update(last_edited_time="2026-10-17T07:10:00.000Z"),
     "last_edited_time", "07:10"),
    (lambda page: page["properties"].update(_editor("Renamed Person")),
     "props_json", "Renamed Person"),
    (lambda page: page.update(icon={"type": "emoji", "emoji": "📗"}), "icon_json", "📗"),
    (lambda page: page.update(icon=None), "icon_json", "null"),
    (lambda page: page.update(created_time="2026-09-30T09:00:00.000Z"),
     "created_time", "2026-09-30"),
    (lambda page: page["parent"].update(database_id=database_of(OTHER_DS)),
     "parent_json", database_of(OTHER_DS)),
], ids=["value", "edit time", "name of a person", "icon", "icon taken off", "created",
        "parent"])
def test_a_page_listed_with_any_change_is_written_by_a_full_pass(
    fake, conn, change, column, held
) -> None:
    fake.put_page(DS, _full_page())
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    assert held not in page_row(conn, 1)[column]

    change(fake._pages[page_id(1)])
    passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    row = page_row(conn, 1)
    assert held in row[column]
    assert row["synced_at"] == T1


def test_a_page_back_from_the_trash_as_it_was_is_written_by_a_full_pass(fake, conn) -> None:
    fill(fake, 2)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    fake.trash(page_id(2))
    passes.full_pass(conn, client, SETTINGS, SOURCE, T1)
    assert page_row(conn, 2)["gone_at"] == T1

    fake.restore(page_id(2))
    passes.full_pass(conn, client, SETTINGS, SOURCE, T2)

    row = page_row(conn, 2)
    assert (row["gone_at"], row["synced_at"]) == (None, T2)


def test_a_page_moved_here_as_it_was_is_written_by_a_full_pass(fake, conn) -> None:
    """The pass of the collection it left has not run: the row is live and the same but
    for its collection."""
    other = Source(name="returns", data_source_id=OTHER_DS)
    fake.add_source(OTHER_DS, {"title": [], "properties": {}})
    fill(fake, 1)
    client = client_for(fake)
    settings = host_settings(SOURCE, other)
    passes.full_pass(conn, client, settings, SOURCE, T0)

    fake.set_parent(page_id(1), {"type": "data_source_id", "data_source_id": OTHER_DS})
    passes.full_pass(conn, client, settings, other, T1)

    row = page_row(conn, 1)
    assert (row["data_source_id"], row["gone_at"], row["synced_at"]) == (OTHER_DS, None, T1)


@pytest.mark.parametrize("held", [None, "2027-10-17T07:00:00.000Z"],
                         ids=["none, of an old version", "of a clock that was ahead"])
def test_a_row_with_no_good_time_of_reading_gets_one_from_a_full_pass(
    fake, conn, monkeypatch, held
) -> None:
    """The page is listed as stored, yet the row is written: the time is wrong."""
    monkeypatch.setattr(db, "utc_now", lambda: T1)
    fill(fake, 1)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    conn.execute("UPDATE pages SET fetched_at = ?", (held,))

    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    row = page_row(conn, 1)
    assert (row["fetched_at"], row["synced_at"]) == (T1, T1)
    assert counters.pages_upserted == 0


def test_a_write_of_the_daemon_after_the_listing_came_is_not_undone_by_the_pass(
    fake, conn, monkeypatch
) -> None:
    """Notion lists the page as stored; before the pass writes the answer, the daemon
    writes the page with a new value."""
    fill(fake, 2)
    client = client_for(fake)
    clock = [T0]
    monkeypatch.setattr(db, "utc_now", lambda: clock[0])
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    clock[0] = T1
    real = write.upsert_pages

    def after_the_daemon(*args, **kwargs):
        clock[0] = T2
        monkeypatch.setattr(write, "upsert_pages", real)
        upsert_one(conn, SOURCE, make_page(1, title="Lease"), {"title": "Lease"},
                   "v-daemon", None, T2, fetched_at=T2)
        return real(*args, **kwargs)

    monkeypatch.setattr(write, "upsert_pages", after_the_daemon)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    row = page_row(conn, 1)
    assert (row["version"], row["fetched_at"], row["gone_at"]) == ("v-daemon", T2, None)


def test_a_page_the_daemon_wrote_as_it_was_during_the_gone_check_is_not_marked_gone(
    fake, conn, monkeypatch
) -> None:
    """Trashed, seen so by the check, then restored through the daemon before the marks:
    the row holds what it held, and only its time of reading tells it was written."""
    fill(fake, 3)
    client = client_for(fake)
    clock = [T0]
    monkeypatch.setattr(db, "utc_now", lambda: clock[0])
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    before = dict(page_row(conn, 2))
    clock[0] = T1
    fake.trash(page_id(2))
    fake.trash(page_id(3))
    real = passes._confirmed_gone

    def checked(*args, **kwargs):
        found = real(*args, **kwargs)
        clock[0] = T2
        fake.restore(page_id(2))
        page = client.get_page(page_id(2))
        received_at = client.received_at()
        assert received_at is not None
        row = relations.row_of(client, page, received_at, 5)
        result = upsert_one(conn, SOURCE, page, row.props, row.version,
                            row.incomplete, T2, fetched_at=row.fetched_at)
        assert result.changed is False
        return found

    monkeypatch.setattr(passes, "_confirmed_gone", checked)
    counters = passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    assert [page_row(conn, n)["gone_at"] for n in (1, 2, 3)] == [None, None, T1]
    assert counters.pages_gone == 1
    assert dict(page_row(conn, 2)) == {**before, "synced_at": T2, "fetched_at": T2}


def _wal_of(conn) -> Path:
    return Path(conn.execute("PRAGMA database_list").fetchone()["file"] + "-wal")


def test_a_collection_registered_as_it_is_writes_nothing(conn) -> None:
    write.ensure_source(conn, SOURCE, "Loans")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    write.ensure_source(conn, SOURCE, "Loans")
    write.ensure_source(conn, SOURCE, None)  # None: the title stays

    assert _wal_of(conn).stat().st_size == 0


def test_a_collection_registered_with_any_change_is_written(conn) -> None:
    def held() -> list[tuple]:
        return [tuple(r) for r in conn.execute(
            "SELECT d.collection, d.title, s.data_rev FROM data_sources d "
            "LEFT JOIN sync_state s ON s.collection = d.collection WHERE d.id = ?", (DS,))]

    write.ensure_source(conn, SOURCE, None)
    assert held() == [("loans", None, 0)]
    write.ensure_source(conn, SOURCE, "Loans")
    assert held() == [("loans", "Loans", 0)]
    write.ensure_source(conn, SOURCE, "Books lent")
    assert held() == [("loans", "Books lent", 0)]
    write.ensure_source(conn, SOURCE, "")  # an untitled one is "", not None
    assert held() == [("loans", "", 0)]
    conn.execute("UPDATE sync_state SET data_rev = 7")
    write.ensure_source(conn, replace(SOURCE, name="lent"), None)
    assert held() == [("lent", "", 7)]
    conn.execute("DELETE FROM sync_state")
    write.ensure_source(conn, replace(SOURCE, name="lent"), None)
    assert held() == [("lent", "", 0)]


def test_full_coverage_lists_everything_and_cuts_nothing(fake, conn) -> None:
    # Only a windowed source is filtered and cut; a full one keeps all.
    fill(fake, 3)
    counters = passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, T0)

    assert [body.get("filter") for method, path, body, _ in fake.requests
            if path.endswith("/query")] == [None]
    assert counters.pages_pruned == 0
    assert state(conn)["window_start"] is None


def test_page_transaction_is_atomic(conn, monkeypatch) -> None:
    write.ensure_source(conn, SOURCE, None)
    rev = state(conn)["data_rev"]

    def boom(*args, **kwargs):
        raise RuntimeError("failure after the page row was written")

    monkeypatch.setattr(write, "_touch_state", boom)
    page = make_page(1)
    props = {p["id"]: p for p in page["properties"].values()}
    with pytest.raises(RuntimeError):
        upsert_one(conn, SOURCE, page, props, "v1", None, T0)

    assert page_row(conn, 1) is None
    assert state(conn)["data_rev"] == rev
    assert not conn.in_transaction


def test_interrupt_right_after_begin_leaves_no_transaction(conn) -> None:
    with pytest.raises(KeyboardInterrupt), write.transaction(Interrupting(conn, "BEGIN IMMEDIATE").connection):
        pytest.fail("the body runs after an interrupted BEGIN")

    assert not conn.in_transaction
    with write.transaction(conn):  # the next one begins
        pass


def test_interrupt_right_after_commit_stays_the_interrupt(conn) -> None:
    with pytest.raises(KeyboardInterrupt), write.transaction(Interrupting(conn, "COMMIT").connection):
        db.set_meta(conn, "host", "kept", T0)

    assert not conn.in_transaction
    row = conn.execute("SELECT value FROM sync_meta WHERE key='host'").fetchone()
    assert row[0] == "kept"


def test_pass_interrupted_right_after_a_begin_records_the_interrupt(fake, conn) -> None:
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    # The third transaction of the pass is a page write.
    with pytest.raises(KeyboardInterrupt):
        passes.full_pass(Interrupting(conn, "BEGIN IMMEDIATE", nth=3).connection,
                         client, SETTINGS, SOURCE, T1)

    st = state(conn)
    assert (st["attempt_at"], st["attempt_error"]) == (T1, "KeyboardInterrupt")
    assert st["full_success_at"] == T0
    assert (runs(conn)[-1]["ok"], runs(conn)[-1]["error"]) == (0, "KeyboardInterrupt")
    assert not conn.in_transaction


@pytest.mark.parametrize(
    ("exc", "error"),
    [(disk_full(), f"OperationalError: {FULL}"),
     (KeyboardInterrupt(), "KeyboardInterrupt")],
    ids=["db_error", "interrupt"],
)
def test_pass_whose_end_fails_to_write_records_the_failure(
    fake, conn, monkeypatch, exc, error
) -> None:
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    real = write.write_run
    calls = []

    def fails_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise exc
        return real(*args, **kwargs)

    monkeypatch.setattr(write, "write_run", fails_once)
    with pytest.raises(type(exc)):
        passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    # The pass did not end clean: the attempt says so, the success did not move.
    st = state(conn)
    assert (st["attempt_at"], st["attempt_error"]) == (T1, error)
    assert (st["full_success_at"], st["full_error"]) == (T0, error)
    assert [(r["ok"], r["error"]) for r in runs(conn) if r["started_at"] == T1] == [(0, error)]
    assert not conn.in_transaction


def test_pass_interrupted_right_after_its_end_stays_as_written(fake, conn, monkeypatch) -> None:
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    interrupted = Interrupting(conn, "COMMIT", nth=0)
    real = write.write_run

    def write_run(*args, **kwargs):
        interrupted.arm()  # the end's COMMIT comes next
        return real(*args, **kwargs)

    monkeypatch.setattr(write, "write_run", write_run)
    with pytest.raises(KeyboardInterrupt):
        passes.full_pass(interrupted.connection, client, SETTINGS, SOURCE, T1)

    # The end committed: the pass took place as written, and nothing is written twice.
    st = state(conn)
    assert (st["attempt_at"], st["attempt_error"]) == (T1, None)
    assert (st["full_success_at"], st["full_error"]) == (T1, None)
    assert [(r["ok"], r["error"]) for r in runs(conn) if r["started_at"] == T1] == [(1, None)]
    assert not conn.in_transaction


def test_interrupted_gone_check_counts_what_it_left(fake, conn, monkeypatch) -> None:
    fill(fake, 5)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    for n in (1, 2, 3, 4):
        fake.delete(page_id(n))

    real = client.get_page
    calls = []

    def interrupted(page: str):
        calls.append(page)
        if len(calls) == 3:
            raise KeyboardInterrupt
        return real(page)

    monkeypatch.setattr(client, "get_page", interrupted)
    with pytest.raises(KeyboardInterrupt):
        passes.full_pass(conn, client, SETTINGS, SOURCE, T1)

    # Two of the four candidates were read; the interrupted one and the last were not.
    assert runs(conn)[-1]["gone_unchecked"] == 2


def test_pages_failing_for_good_do_not_starve_the_deleted(fake, conn) -> None:
    unserved = range(6, 6 + passes.UNSERVED_MAX)
    fill(fake, unserved[-1])
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    for n in range(1, 6):
        fake.delete(page_id(n))
    for n in unserved:
        fake.hide(page_id(n))
        fake.fail(rf"^/v1/pages/{page_id(n)}$", 500, times=1000)

    # The start at 09:05 is picked for having all the failing pages read first: they end
    # the check, and nothing after them is read. Only the order's change from one pass to
    # the next gets the deleted pages past them.
    starts = ["2026-10-17T09:05:00.000Z", "2026-10-17T09:20:00.000Z",
              "2026-10-17T09:35:00.000Z", "2026-10-17T09:50:00.000Z",
              "2026-10-17T10:05:00.000Z"]
    for start in starts:
        passes.full_pass(conn, client, SETTINGS, SOURCE, start)

    assert [(r["pages_gone"], r["gone_unchecked"]) for r in runs(conn)[1:]] == [
        (0, 10), (3, 7), (1, 6), (1, 5), (0, 5),
    ]
    assert [page_row(conn, n)["gone_at"] is not None for n in range(1, 6)] == [True] * 5
    assert [page_row(conn, n)["gone_at"] for n in unserved] == [None] * len(unserved)


def test_runs_older_than_7_days_pruned(fake, conn) -> None:
    fill(fake, 1)
    now = "2026-10-17T07:00:00.000Z"
    old = "2026-10-09T07:00:00.000Z"  # 8 days
    recent = "2026-10-11T07:00:00.000Z"  # 6 days
    for started in (old, recent):
        write.write_run(conn, "incremental", "loans", started, started, True, None, write.RunCounters())

    passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, now)

    assert [r["started_at"] for r in runs(conn)] == [recent, now]


# --- the data source's title --------------------------------------


def titled(text: str) -> list[dict]:
    return [{"type": "text", "text": {"content": text, "link": None},
             "annotations": {}, "plain_text": text, "href": None}]


def stored_title(conn) -> str | None:
    return conn.execute("SELECT title FROM data_sources WHERE id=?", (DS,)).fetchone()["title"]


def test_full_pass_keeps_the_data_source_title_from_the_schema_it_reads(fake, conn) -> None:
    fake.add_source(DS, {"title": titled("Greta ") + titled("loans"), "properties": {}})
    fill(fake, 1)

    passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, T0)

    assert stored_title(conn) == "Greta loans"
    # Read from the GET the pass makes anyway: one schema request, no other.
    gets = [path for method, path, *_ in fake.requests
            if method == "GET" and path.startswith("/v1/data_sources/")]
    assert len(gets) == 1


def test_a_renamed_data_source_is_stored_under_its_new_title(fake, conn) -> None:
    fake.add_source(DS, {"title": titled("Loans"), "properties": {}})
    passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, T0)
    fake.add_source(DS, {"title": titled("Chores"), "properties": {}})

    passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, T1)

    assert stored_title(conn) == "Chores"


def test_a_failed_schema_read_keeps_the_title(fake, conn) -> None:
    fake.add_source(DS, {"title": titled("Loans"), "properties": {}})
    passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, T0)
    fake.fail(r"/v1/data_sources/[^/]+$", 500, times=10)

    with pytest.raises(NotionUnavailable):
        passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, T1)

    assert stored_title(conn) == "Loans"


# --- 429s are counted in the run --------------------------------------------------


def test_429s_of_a_pass_are_counted_in_its_run(fake, conn) -> None:
    fill(fake, 3)
    fake.fail(r"/query$", 429, times=2, retry_after="1")

    passes.full_pass(conn, client_for(fake), SETTINGS, SOURCE, T0)

    (run,) = runs(conn)
    assert run["ok"] == 1
    assert run["http_429"] == 2
    assert run["requests"] == 4  # the schema, two refused queries, the one answered


def test_a_stopped_full_pass_keeps_the_error_of_the_one_that_failed(
    fake, conn, tmp_path: Path
) -> None:
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    fake.fail(r"/query$", 400, times=1)
    with pytest.raises(NotionHTTPError):
        passes.full_pass(conn, client, SETTINGS, SOURCE, T1)
    failed = state(conn)["full_error"]
    assert "400" in failed

    stop = threading.Event()
    stop.set()
    stopping = NotionClient(
        "t", version=NOTION_VERSION, base_url=fake.base_url, sleep=lambda s: None, stop=stop
    )
    with pytest.raises(Stopped):
        passes.full_pass(conn, stopping, SETTINGS, SOURCE, T2)

    # A stop is no outcome of either: started again with Notion still out of reach, the
    # sync says at once what failed, not after the first attempt.
    write.record_process_start(conn, T2)
    write.begin_attempt(conn, "loans", "incremental", T2)
    status = status_of(tmp_path)
    assert status["sync_state"]["loans"]["full_error"] == failed
    assert status["freshness"]["full_error"] == f"loans: {failed}"
    assert status["sync_state"]["loans"]["attempt_error"] == failed
    assert status["freshness"]["stale"] is True
    assert f"the last sync attempt failed: loans: {failed}" in status["freshness"]["warning"]

    passes.full_pass(conn, client, SETTINGS, SOURCE, T3)  # a clean one clears it
    assert status_of(tmp_path)["sync_state"]["loans"]["full_error"] is None


@pytest.mark.parametrize("one_pass", [passes.full_pass, passes.incremental_pass],
                         ids=["full", "incremental"])
def test_a_failed_attempt_is_told_until_a_later_one_passes(
    fake, conn, tmp_path: Path, one_pass
) -> None:
    """Notion is out of reach for several attempts: the answers do not say in between
    that all is well. What is read while an attempt runs is also what a process killed
    in it leaves."""
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    fake.fail(r"/query$", 500, times=3)  # every attempt of the client
    with pytest.raises(NotionUnavailable):
        one_pass(conn, client, SETTINGS, SOURCE, T1)
    failed = state(conn)["attempt_error"]
    assert failed

    during: list[dict] = []
    fake.slow("POST", lambda: during.append(status_of(tmp_path)))
    fake.fail(r"/query$", 502, times=3)
    with pytest.raises(NotionUnavailable):
        one_pass(conn, client, SETTINGS, SOURCE, T2)

    assert len(during) == 3
    for status in during:
        assert status["sync_state"]["loans"]["attempt_at"] == T2
        assert status["freshness"]["attempt_error"] == f"loans: {failed}"
        assert status["freshness"]["stale"] is True
        assert "the last sync attempt failed" in status["freshness"]["warning"]
    later = state(conn)["attempt_error"]
    assert later and later != failed  # the outcome of the new attempt, not the old error

    one_pass(conn, client, SETTINGS, SOURCE, T3)

    assert during[-1]["freshness"]["attempt_error"] == f"loans: {later}"
    fresh = status_of(tmp_path)["freshness"]
    assert (fresh["attempt_error"], fresh["stale"]) == (None, False)
    assert "failed" not in (fresh["warning"] or "")


@pytest.mark.parametrize("one_pass", [passes.full_pass, passes.incremental_pass],
                         ids=["full", "incremental"])
def test_an_attempt_with_no_end_is_no_success(fake, conn, tmp_path: Path, one_pass) -> None:
    """What the database holds while an attempt runs is what a process killed in it
    leaves: the marks of success are those of the pass before, and the data ages."""
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    passes.incremental_pass(conn, client, SETTINGS, SOURCE, T0)
    during: list[dict] = []
    fake.slow("POST", lambda: during.append(status_of(tmp_path)))

    one_pass(conn, client, SETTINGS, SOURCE, T1)

    (status,) = during
    loans = status["sync_state"]["loans"]
    assert (loans["attempt_at"], loans["success_at"], loans["full_success_at"]) == (
        T1, T0, T0)
    fresh = status["freshness"]  # asked at T3, 45 minutes after T0
    assert fresh["success_at"] == T0 and fresh["stale"] is True
    assert fresh["warning"]


def status_of(tmp_path: Path) -> dict:
    """What the MCP tool `inspect_sync` answers over the test's database."""
    settings = replace(SETTINGS, host=replace(SETTINGS.host, db_path=tmp_path / "trove.db"))
    catalog = Catalog(settings, now=lambda: datetime.fromisoformat(T3))
    try:
        return Tools(catalog).inspect_sync()
    finally:
        catalog.close()


# -- a listing answer is written in one transaction -----------------------------------


def rev_of(conn, collection: str = "loans") -> int:
    return conn.execute(
        "SELECT data_rev FROM sync_state WHERE collection=?", (collection,)).fetchone()[0]


def schema_read(fake, conn, client) -> int:
    """A first pass over an empty collection, which stores its schema; `data_rev` after it."""
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    return rev_of(conn)


def test_each_listing_answer_with_a_change_moves_data_rev_once(fake, conn) -> None:
    client = client_for(fake)
    start = schema_read(fake, conn, client)
    fill(fake, 250)  # three answers: 100 + 100 + 50
    passes.full_pass(conn, client, SETTINGS, SOURCE, T0)
    assert rev_of(conn) == start + 3

    # A change in the first answer and one in the last; the middle one is as it was.
    # The edit time stays: the fake keeps each page in its place in the listing.
    fake.put_page(DS, make_page(5, title="Lease"))
    fake.put_page(DS, make_page(240, title="Lease"))
    passes.full_pass(conn, client, SETTINGS, SOURCE, T2)

    assert rev_of(conn) == start + 5
    assert state(conn)["pages_live"] == 250
    assert "Lease 240" in page_row(conn, 240)["props_json"]


def test_a_pass_interrupted_while_it_gathers_an_answer_writes_none_of_it(
    fake, conn, monkeypatch
) -> None:
    client = client_for(fake)
    start = schema_read(fake, conn, client)
    fill(fake, 250)
    real = relations.complete
    calls = []

    def interrupted(*args, **kwargs):
        calls.append(1)
        if len(calls) == 150:  # within the second answer
            raise KeyboardInterrupt
        return real(*args, **kwargs)

    monkeypatch.setattr(relations, "complete", interrupted)
    with pytest.raises(KeyboardInterrupt):
        passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    assert conn.execute("SELECT count(*) FROM pages").fetchone()[0] == 100
    assert rev_of(conn) == start + 1
    assert state(conn)["pages_live"] == 100

    monkeypatch.undo()
    passes.full_pass(conn, client, SETTINGS, SOURCE, T1)
    assert conn.execute("SELECT count(*) FROM pages").fetchone()[0] == 250
    assert state(conn)["pages_live"] == 250
    assert rev_of(conn) == start + 3  # the first answer is written already: no change


def test_a_failure_inside_the_write_of_an_answer_leaves_none_of_its_rows(
    fake, conn, monkeypatch
) -> None:
    client = client_for(fake)
    start = schema_read(fake, conn, client)
    fill(fake, 250)
    real = write._touch_state
    calls = []

    def failing(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:  # the end of the second answer's transaction
            raise sqlite3.OperationalError("disk I/O error")
        return real(*args, **kwargs)

    monkeypatch.setattr(write, "_touch_state", failing)
    with pytest.raises(sqlite3.OperationalError):
        passes.full_pass(conn, client, SETTINGS, SOURCE, T0)

    assert conn.execute("SELECT count(*) FROM pages").fetchone()[0] == 100
    assert rev_of(conn) == start + 1
    assert not conn.in_transaction


def test_a_page_moved_between_collections_counts_in_both(fake, conn) -> None:
    other = Source(name="members", data_source_id=OTHER_DS)
    settings = Settings(sync=SyncSettings(), host=SETTINGS.host, sources=(SOURCE, other))
    fake.add_source(OTHER_DS, {"title": [], "properties": {}})
    fill(fake, 3)
    client = client_for(fake)
    passes.full_pass(conn, client, settings, SOURCE, T0)
    passes.full_pass(conn, client, settings, other, T0)
    loans, members = rev_of(conn), rev_of(conn, "members")

    fake.set_parent(
        page_id(2), {"type": "data_source_id", "data_source_id": OTHER_DS, "database_id": "db-1"}
    )
    passes.full_pass(conn, client, settings, other, T1)

    live = dict(conn.execute("SELECT collection, pages_live FROM sync_state"))
    assert (live["loans"], live["members"]) == (2, 1)
    assert (rev_of(conn), rev_of(conn, "members")) == (loans + 1, members + 1)


def row_of(n: int, title: str = "Loan", at: str = T0) -> write.Row:
    page = make_page(n, title=title)
    props = {p["id"]: p for p in page["properties"].values()}
    return write.Row(page=page, props=props, version=title, incomplete=None, fetched_at=at)


def test_a_page_twice_in_one_answer_is_left_as_the_last(conn) -> None:
    write.ensure_source(conn, SOURCE, None)
    start = rev_of(conn)

    results = write.upsert_pages(
        conn, SOURCE, [row_of(1), row_of(2), row_of(1, title="Lease")], T0)

    assert [r.changed for r in results] == [True, True, True]
    assert "Lease 1" in page_row(conn, 1)["props_json"]
    assert page_row(conn, 1)["version"] == "Lease"
    assert rev_of(conn) == start + 1
    assert state(conn)["pages_live"] == 2


def test_a_verification_past_its_end_is_found_as_verified_until_a_full_pass(
    fake, conn, tmp_path
) -> None:
    """Notion turns it `expired` by the clock, and the page is not edited by that."""
    fake.set_schema(DS, {
        "Name": {"id": "title", "name": "Name", "type": "title", "title": {}},
        "Check": {"id": "echk", "name": "Check", "type": "verification", "verification": {}}})
    settings = replace(SETTINGS, host=replace(SETTINGS.host, db_path=tmp_path / "trove.db"))
    client = client_for(fake)

    def notion_says(state: str) -> None:
        page = make_page(1)
        page["properties"]["Check"] = {"id": "echk", "type": "verification", "verification": {
            "state": state, "verified_by": None,
            "date": {"start": T0, "end": T1, "time_zone": None}}}
        fake.put_page(DS, page)

    def found(now: str) -> list[str]:
        tools = Tools(Catalog(settings, now=lambda: datetime.fromisoformat(now)))
        return [state for state in ("verified", "expired")
                if tools.query("loans", {"Check": state})["count"]]

    notion_says("verified")
    passes.full_pass(conn, client, settings, SOURCE, T0)
    assert found(T0) == ["verified"]

    notion_says("expired")
    passes.incremental_pass(conn, client, settings, SOURCE, T2)
    assert found(T2) == ["verified"]

    passes.full_pass(conn, client, settings, SOURCE, T3)
    assert found(T3) == ["expired"]
