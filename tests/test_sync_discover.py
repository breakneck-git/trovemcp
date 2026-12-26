"""Every data source the integration sees is synced, `[[sources]]` only overrides.

A full pass begins with a search for data sources. One the search finds and
Trove does not know yet is synced with no roles, under a collection name made from
its title; `[[sources]]` gives a known one its name and roles, `[sync] exclude`
leaves one out. Notion is the fake on 127.0.0.1, the database a fresh file per
test; every id, title and value is invented.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from db_fixtures import host_settings
from fake_notion import FakeNotion
from support import NOTION_VERSION, client_for

from trove import db, sources
from trove.catalog import Catalog
from trove.errors import CollectionUnavailable, NothingRegistered, UnknownCollection
from trove.notion import NotionClient, token_refused
from trove.profiles import ProfileStore
from trove.server import RUNS_IN_STATUS, Tools
from trove.settings import Settings, Source, SyncSettings
from trove.sync import discover, passes, write
from trove.sync.runner import Runner

DS_A = "00000000-0000-4000-8000-0000000000d1"
DS_B = "00000000-0000-4000-8000-0000000000d2"
DS_C = "00000000-0000-4000-8000-0000000000d3"
TOKEN = "synthetic-token-0000"
T0 = datetime(2026, 10, 17, 7, 0, tzinfo=UTC)
NOW = "2026-10-17T07:00:00.000Z"


def title(text: str) -> list[dict]:
    return [{"type": "text", "plain_text": text, "text": {"content": text}}]


def schema(name: str) -> dict:
    return {
        "title": title(name),
        "properties": {"Name": {"id": "title", "name": "Name", "type": "title", "title": {}}},
    }


def page(n: int) -> dict:
    return {
        "id": f"00000000-0000-4000-8000-{n:012d}",
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": "2026-10-16T10:00:00.000Z",
        "properties": {"Name": {"id": "title", "type": "title", "title": title(f"Row {n}")}},
    }


def settings_for(*overrides: Source, exclude: tuple[str, ...] = (), db_path: Path) -> Settings:
    return host_settings(*overrides, sync=SyncSettings(exclude=exclude), path=db_path)


@pytest.fixture(name="fake")
def discover_fake():
    with FakeNotion() as fake:
        fake.add_source(DS_A, schema("Сад и огород"))
        fake.add_source(DS_B, schema("Notices"))
        fake.put_page(DS_A, page(1))
        fake.put_page(DS_B, page(2))
        yield fake


@pytest.fixture(name="path")
def discover_path(tmp_path: Path) -> Path:
    return tmp_path / "trove.db"


def runner_for(conn: sqlite3.Connection, fake: FakeNotion, settings: Settings) -> Runner:
    clock = lambda: T0
    return Runner(conn, client_for(fake), settings, clock=clock, sleep=lambda s: None)


def collections(conn: sqlite3.Connection) -> dict[str, str]:
    """data_source id -> collection name, as stored; the pages outside databases,
    a collection every database holds, aside."""
    return {r["id"]: r["collection"] for r in conn.execute(
        "SELECT id, collection FROM data_sources WHERE id != ?", (db.PAGES,))}


def synced_pages(conn: sqlite3.Connection, ds_id: str) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT id FROM pages WHERE data_source_id = ? ORDER BY id", (ds_id,))]


def searches(fake: FakeNotion, mark: int = 0, value: str = "data_source") -> int:
    """The searches for `value` (data_source or page) since request `mark`."""
    return sum(
        1 for m, p, b, _h in fake.requests[mark:]
        if m == "POST" and p.endswith("/search")
        and ((b or {}).get("filter") or {}).get("value") == value
    )


# -- names ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("Сад и огород", "sad_i_ogorod"),
        ("Notices", "notices"),
        ("  Café — 2026!  ", "cafe_2026"),
        ("Ёлка и щука", "yolka_i_shchuka"),
        ("", "untitled"),
        ("日本", "日本"),
        ("Σχέδια 2026", "σχέδια_2026"),
        ("हिन्दी सूची", "हिन्दी_सूची"),
        ("Straße", "straße"),
        ("Қазақ", "қазақ"),
        ("日本 Café", "日本_café"),
        ("🎉", "untitled"),
        # What the old rule dropped was no letter: the name is the old one.
        ("a—b", "ab"),
        ("½ price", "12_price"),
        ("Объём", "obyom"),
        # The old names of a title with an apostrophe, by the way it is typed: U+02BC is
        # no letter lost. The long vowel mark, a modifier letter as well, is a letter.
        ("Пам'ять", "pam_yat"),
        ("Пам\u2019ять", "pamyat"),
        ("Пам\u02bcять", "pamyat"),
        ("日\u02bc本", "日_本"),
        ("データ", "データ"),
        # Compatibility forms, and letters that come apart from their marks.
        ("ＡＢＣ 日本", "abc_日本"),
        ("\u30cf\u309a\u30f3", "\u30d1\u30f3"),
        ("\u1112\u1161\u11ab", "\ud55c"),
        ("\u304b\u200b\u3099", "\u304c"),
        # What is not seen is not in the name, and is no letter lost.
        ("日\u200b本\ufe0f", "日本"),
        ("Café \u3164", "cafe"),
        ("\u3164", "untitled"),
        ("  日本 — (東京)!  ", "日本_東京"),
    ],
)
def test_a_collection_is_named_by_the_slug_of_its_title(given: str, expected: str) -> None:
    assert sources.collection_name(given, DS_A, taken=()) == expected


def test_a_taken_name_takes_a_suffix_from_the_id() -> None:
    assert sources.collection_name("Notices", DS_C, taken={"notices"}) == "notices_000000d3"


def test_a_taken_name_in_another_script_takes_a_suffix_then_the_whole_id() -> None:
    taken = {"日本"}
    assert sources.collection_name("日本", DS_C, taken) == "日本_000000d3"
    taken.add("日本_000000d3")
    assert sources.collection_name("日本", DS_C, taken) == f"日本_{DS_C.replace('-', '')}"


def test_the_name_of_the_pseudo_collection_is_never_given_to_a_data_source() -> None:
    assert sources.collection_name("Pages", DS_C, taken=()) == "pages_000000d3"
    assert sources.collection_name("Ｐａｇｅｓ", DS_C, taken=()) == "pages_000000d3"


# -- discovery by the runner --------------------------------------------------


def test_without_sources_the_sync_starts_and_syncs_every_data_source(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    runner = runner_for(conn, fake, settings_for(db_path=path))
    runner.start()
    assert runner.tick() == "full"

    assert collections(conn) == {DS_A: "sad_i_ogorod", DS_B: "notices"}
    assert synced_pages(conn, DS_A) == [page(1)["id"]]
    assert synced_pages(conn, DS_B) == [page(2)["id"]]
    # A discovered collection has no roles: kept whole, no archive.
    found = {s.name: s for s in sources.known(conn, settings_for(db_path=path))}
    assert found["notices"] == Source(name="notices", data_source_id=DS_B)


def test_a_data_source_shared_later_is_synced_by_the_next_full_pass(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    runner = runner_for(conn, fake, settings_for(db_path=path))
    runner.start()
    runner.tick()
    fake.add_source(DS_C, schema("Notices"))
    fake.put_page(DS_C, page(3))

    discover.discover(conn, client_for(fake), settings_for(db_path=path), NOW)
    runner.tick()  # a collection without a mark makes the tick full
    assert collections(conn)[DS_C] == "notices_000000d3"
    assert synced_pages(conn, DS_C) == [page(3)["id"]]


def test_a_full_tick_begins_with_one_search(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    runner = runner_for(conn, fake, settings_for(db_path=path))
    runner.start()
    mark = len(fake.requests)
    assert runner.tick() == "full"
    assert fake.requests[mark][1].endswith("/search")
    assert searches(fake, mark) == 1


def test_a_renamed_database_keeps_its_collection_name(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    settings = settings_for(db_path=path)
    discover.discover(conn, client_for(fake), settings, NOW)
    fake.source(DS_B)["title"] = title("Journal")
    discover.discover(conn, client_for(fake), settings, NOW)
    assert collections(conn)[DS_B] == "notices"


def test_a_name_an_older_version_gave_stays_and_the_next_database_gets_its_own(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """0.3 named `日本` `untitled`: the name is kept by id, not made again."""
    settings = settings_for(db_path=path)
    fake.source(DS_B)["title"] = title("日本")
    write.ensure_source(conn, Source(name="untitled", data_source_id=DS_B), "日本")
    fake.add_source(DS_C, schema("日本"))
    for _pass in range(2):
        discover.discover(conn, client_for(fake), settings, NOW)
    runner_for(conn, fake, settings).start()
    assert collections(conn) == {DS_A: "sad_i_ogorod", DS_B: "untitled", DS_C: "日本"}


def test_a_data_source_the_search_misses_stays_synced(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """Search cannot list everything: missing from it is not gone."""
    runner = runner_for(conn, fake, settings_for(db_path=path))
    runner.start()
    runner.tick()
    fake.unsearchable(DS_B)
    fake.put_page(DS_B, page(4))
    runner._last_full = None  # the next tick is full
    assert runner.tick() == "full"
    assert page(4)["id"] in synced_pages(conn, DS_B)


def test_a_search_that_fails_leaves_the_known_collections_synced(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    runner = runner_for(conn, fake, settings_for(db_path=path))
    runner.start()
    fake.fail(r"/search$", 400, times=1, code="validation_error")
    fake.put_page(DS_A, page(5))
    runner._last_full = None
    assert runner.tick() == "full"
    assert page(5)["id"] in synced_pages(conn, DS_A)
    run = conn.execute(
        "SELECT ok, error FROM sync_runs WHERE kind = 'discover' ORDER BY id DESC"
    ).fetchone()
    assert run["ok"] == 0 and "validation_error" in run["error"]


def test_a_cut_search_fails_discovery_and_loses_no_collection(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    runner = runner_for(conn, fake, settings_for(db_path=path))
    runner.start()
    known_before = collections(conn)
    fake.cut_search()
    fake.put_page(DS_A, page(5))
    runner._last_full = None
    assert runner.tick() == "full"
    assert collections(conn) == known_before
    assert page(5)["id"] in synced_pages(conn, DS_A)
    run = conn.execute(
        "SELECT ok, error FROM sync_runs WHERE kind = 'discover' ORDER BY id DESC"
    ).fetchone()
    assert run["ok"] == 0 and "incomplete listing" in run["error"]


def test_a_search_result_without_a_title_reads_the_data_source(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A search result may be a partial data source: id and properties."""
    fake.partial_search()
    discover.discover(conn, client_for(fake), settings_for(db_path=path), NOW)
    assert collections(conn) == {DS_A: "sad_i_ogorod", DS_B: "notices"}


# -- [[sources]] as overrides -------------------------------------------------


def test_an_override_names_its_data_source_and_the_rest_are_discovered(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    work = Source(name="work", data_source_id=DS_A, date_fields={"arch": "end"})
    settings = settings_for(work, db_path=path)
    runner = runner_for(conn, fake, settings)
    runner.start()
    runner.tick()

    assert sorted(collections(conn).values()) == ["notices", "work"]
    found = {s.name: s for s in sources.known(conn, settings)}
    assert dict(found["work"].date_fields) == {"arch": "end"}
    assert synced_pages(conn, DS_A) == [page(1)["id"]]


def test_an_override_added_later_takes_over_the_discovered_collection(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    runner = runner_for(conn, fake, settings_for(db_path=path))
    runner.start()
    runner.tick()
    marked = conn.execute(
        "SELECT full_success_at FROM sync_state WHERE collection = 'sad_i_ogorod'"
    ).fetchone()[0]

    work = Source(name="work", data_source_id=DS_A.replace("-", ""))
    runner = runner_for(conn, fake, settings_for(work, db_path=path))
    runner.start()

    assert collections(conn) == {DS_A: "work", DS_B: "notices"}
    state = conn.execute("SELECT collection, full_success_at FROM sync_state").fetchall()
    assert {r[0]: r[1] for r in state}["work"] == marked
    assert "sad_i_ogorod" not in {r[0] for r in state}
    assert synced_pages(conn, DS_A) == [page(1)["id"]]


def test_an_override_takes_its_name_from_a_discovered_collection_that_had_it(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    discover.discover(conn, client_for(fake), settings_for(db_path=path), NOW)
    notes = Source(name="notices", data_source_id=DS_A)
    runner = runner_for(conn, fake, settings_for(notes, db_path=path))
    runner.start()
    assert collections(conn) == {DS_A: "notices", DS_B: "notices_000000d2"}


# -- [sync] exclude -----------------------------------------------------------


def test_an_excluded_data_source_is_neither_registered_nor_read(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    settings = settings_for(exclude=(DS_B.replace("-", ""),), db_path=path)
    runner = runner_for(conn, fake, settings)
    runner.start()
    runner.tick()
    assert collections(conn) == {DS_A: "sad_i_ogorod"}
    assert not [p for _m, p, _b, _h in fake.requests if DS_B in p]


def test_a_collection_excluded_later_is_no_longer_synced_or_listed(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    runner = runner_for(conn, fake, settings_for(db_path=path))
    runner.start()
    runner.tick()
    settings = settings_for(exclude=(DS_B.replace("-", ""),), db_path=path)
    assert [s.name for s in sources.known(conn, settings)] == ["pages", "sad_i_ogorod"]

    runner = runner_for(conn, fake, settings)
    runner.start()
    mark = len(fake.requests)
    runner.tick()
    assert not [p for _m, p, _b, _h in fake.requests[mark:] if DS_B in p]


# -- the MCP side -------------------------------------------------------------


def test_the_catalog_lists_and_reads_discovered_collections(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    settings = settings_for(db_path=path)
    runner = runner_for(conn, fake, settings)
    runner.start()
    runner.tick()

    catalog = Catalog(settings, now=lambda: T0)
    try:
        answer = catalog.answer()
        assert sorted(answer.names) == ["notices", "pages", "sad_i_ogorod"]
        assert [i["id"] for i in answer.load("notices").items] == [page(2)["id"]]

        excluded = Catalog(replace(settings, sync=SyncSettings(exclude=(DS_B,))), now=lambda: T0)
        try:
            assert excluded.answer().names == ["pages", "sad_i_ogorod"]
            with pytest.raises(UnknownCollection):
                excluded.answer().load("notices")
        finally:
            excluded.close()
    finally:
        catalog.close()


def test_a_name_that_moved_to_another_data_source_is_read_from_the_new_one(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """The catalog's cache is by name: one that moved to another data source at the
    same data_rev is read again (a mutant with `cached.source != wanted` dropped)."""
    plain = settings_for(db_path=path)
    runner = runner_for(conn, fake, plain)
    runner.start()
    runner.tick()
    catalog = Catalog(plain, now=lambda: T0)
    try:
        assert [i["id"] for i in catalog.answer().load("notices").items] == [page(2)["id"]]

        moved = runner_for(conn, fake, settings_for(Source(name="notices", data_source_id=DS_A),
                                                    db_path=path))
        moved.start()
        moved.tick()
        assert collections(conn) == {DS_A: "notices", DS_B: "notices_000000d2"}
        revs = dict(conn.execute("SELECT collection, data_rev FROM sync_state").fetchall())
        assert revs["notices"] == revs["notices_000000d2"]

        assert [i["id"] for i in catalog.answer().load("notices").items] == [page(1)["id"]]
    finally:
        catalog.close()


# -- loud logs: a relation target or a profile's collection that is not there --


def test_only_a_relation_whose_target_is_no_collection_is_warned_of_at_the_start(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    work = Source(name="work", data_source_id=DS_A,
                  relations={"p_link": "elsewhere", "p_peer": "notices"})
    runner = runner_for(conn, fake, settings_for(work, db_path=path))
    with caplog.at_level(logging.WARNING, logger="trove.sync"):
        runner.start()
    assert "work" in caplog.text and "p_link" in caplog.text and "elsewhere" in caplog.text
    assert "p_peer" not in caplog.text


def test_a_profile_naming_a_collection_that_is_gone_is_logged_loudly(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    file = tmp_path / "profiles.toml"
    file.write_text('[profiles.editor]\nwrite = ["notices"]\n')
    known = {"notices", "work"}
    store = ProfileStore(file, lambda: set(known))
    assert store.load().error is None

    known.discard("notices")
    with caplog.at_level(logging.ERROR, logger="trove.profiles"):
        loaded = store.load()
        store.load()

    assert loaded.error is not None
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1, caplog.text
    assert "editor" in errors[0].getMessage() and "notices" in errors[0].getMessage()


# -- cost (the budget of 180 a minute is the sync's too) ------------------------


def test_discovery_costs_one_search_per_hundred_and_no_read_of_a_known_source(
    conn: sqlite3.Connection, path: Path
) -> None:
    with FakeNotion() as fake:
        for n in range(150):
            fake.add_source(f"00000000-0000-4000-8000-00000000{n:04d}", schema(f"Base {n}"))
        client = client_for(fake)
        settings = settings_for(db_path=path)

        discover.discover(conn, client, settings, NOW)
        assert len(collections(conn)) == 150
        assert [(m, p) for m, p, _b, _h in fake.requests] == [("POST", "/v1/search")] * 2

        mark = len(fake.requests)
        discover.discover(conn, client, settings, NOW)
        assert [(m, p) for m, p, _b, _h in fake.requests[mark:]] == [("POST", "/v1/search")] * 2

        run = conn.execute(
            "SELECT ok, requests FROM sync_runs WHERE kind = 'discover' ORDER BY id DESC"
        ).fetchone()
        assert (run["ok"], run["requests"]) == (1, 2)


def test_a_full_tick_costs_the_search_and_each_collections_own_pass(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """Per full tick: one search per hundred data sources, then per collection its
    schema and its listing — the same as a collection named in [[sources]] — and
    the search of the pages outside databases (the first one sweeps them all)."""
    runner = runner_for(conn, fake, settings_for(db_path=path))
    runner.start()
    mark = len(fake.requests)
    runner.tick()
    asked = sorted((m, p) for m, p, _b, _h in fake.requests[mark:])
    assert asked == sorted([
        ("POST", "/v1/search"), ("POST", "/v1/search"),
        ("GET", f"/v1/data_sources/{DS_A}"), ("POST", f"/v1/data_sources/{DS_A}/query"),
        ("GET", f"/v1/data_sources/{DS_B}"), ("POST", f"/v1/data_sources/{DS_B}/query"),
    ])


# -- what status tells of a search that failed ------------------------------------


@contextmanager
def tools_over(settings: Settings) -> Iterator[Tools]:
    # Past the passes: with a clock that stands still each is stamped 1 ms after the last.
    catalog = Catalog(settings, now=lambda: T0 + timedelta(seconds=1))
    try:
        yield Tools(catalog)
    finally:
        catalog.close()


def search_problems(settings: Settings) -> list[str]:
    with tools_over(settings) as tools:
        return [line for line in tools.inspect_sync()["problems"] if "search for databases" in line]


SEARCHES = "SELECT count(*) FROM sync_runs WHERE kind = 'discover'"
FAILED = (f"the search for databases failed at {NOW}: NotionHTTPError: Notion answered 400 "
          "(validation_error); a new database is not synced until a search goes through, "
          "those known already are")


def test_status_names_a_search_that_failed_until_one_goes_through(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """With twelve collections the passes of the same tick push the row of the search out
    of the runs `inspect_sync` shows. The databases known are read, so nothing is stale."""
    for n in range(10):
        fake.add_source(f"00000000-0000-4000-8000-0000000001{n:02d}", schema(f"Shelf {n}"))
    settings = settings_for(db_path=path)
    runner = runner_for(conn, fake, settings)
    runner.start()
    assert runner.tick() == "full"
    assert len(collections(conn)) == 12
    assert search_problems(settings) == []

    fake.fail(r"/search$", 400, times=1, code="validation_error")
    runner._last_full = None
    assert runner.tick() == "full"

    with tools_over(settings) as tools:
        report = tools.inspect_sync()
    assert report["problems"] == [FAILED]
    assert len(report["sync_runs"]) == RUNS_IN_STATUS
    assert "discover" not in {run["kind"] for run in report["sync_runs"]}
    assert report["freshness"]["stale"] is False
    assert report["freshness"]["warning"] is None

    runner._last_full = None
    assert runner.tick() == "full"
    assert search_problems(settings) == []


def test_the_last_search_is_the_last_written_though_the_clock_went_back(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    settings = settings_for(db_path=path)
    client = client_for(fake)
    discover.discover(conn, client, settings, "2026-10-17T09:00:00.000Z")
    fake.fail(r"/search$", 400, times=1, code="validation_error")
    discover.discover(conn, client, settings, NOW)

    assert search_problems(settings) == [FAILED]


@pytest.mark.parametrize("failed_before", [False, True])
def test_a_search_cut_short_by_a_stop_is_no_failure_and_hides_none(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path, failed_before: bool
) -> None:
    settings = settings_for(db_path=path)
    discover.discover(conn, client_for(fake), settings, NOW)
    if failed_before:
        fake.fail(r"/search$", 400, times=1, code="validation_error")
        discover.discover(conn, client_for(fake), settings, NOW)
    stop = threading.Event()
    stop.set()
    stopped = NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url, stop=stop)
    discover.discover(conn, stopped, settings, "2026-10-17T07:05:00.000Z")
    assert conn.execute("SELECT ok FROM sync_runs ORDER BY id DESC").fetchone()["ok"] == 0

    assert search_problems(settings) == ([FAILED] if failed_before else [])


def test_a_search_that_failed_is_told_of_past_the_days_the_journal_is_kept(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A search cut short by a stop after it is no news of it, and goes with its day. Once
    another goes through, the failure is dropped like any other run."""
    settings = settings_for(db_path=path)
    client = client_for(fake)
    runner = runner_for(conn, fake, settings)
    runner.start()
    source = next(s for s in sources.known(conn, settings) if not sources.is_pages(s))
    fake.fail(r"/search$", 400, times=1, code="validation_error")
    discover.discover(conn, client, settings, NOW)
    stop = threading.Event()
    stop.set()
    discover.discover(conn, NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url,
                                         stop=stop), settings, NOW)

    passes.full_pass(conn, client, settings, source, "2026-10-30T07:00:00.000Z")

    assert search_problems(settings) == [FAILED]
    assert conn.execute(SEARCHES).fetchone()[0] == 1
    discover.discover(conn, client, settings, "2026-10-30T07:01:00.000Z")
    passes.full_pass(conn, client, settings, source, "2026-10-30T07:02:00.000Z")
    assert search_problems(settings) == []
    assert conn.execute(SEARCHES).fetchone()[0] == 1


def test_a_database_with_no_search_in_its_journal_has_no_such_problem(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    settings = settings_for(db_path=path)
    runner = runner_for(conn, fake, settings)
    runner.start()
    runner.tick()
    conn.execute("DELETE FROM sync_runs WHERE kind = 'discover'")

    with tools_over(settings) as tools:
        assert tools.inspect_sync()["problems"] == []


def test_with_nothing_to_read_the_refusal_names_the_search_that_failed(
    conn: sqlite3.Connection, fake: FakeNotion, path: Path
) -> None:
    """A token Notion does not take, at the first start, the pages outside databases
    left out: access given to a database would mend nothing. Nor did the sync not run,
    for a server whose file names a source before the sync is started again."""
    settings = settings_for(exclude=(db.PAGES,), db_path=path)
    fake.fail(r"/search$", 401, times=1, code="unauthorized")
    runner = runner_for(conn, fake, settings)
    runner.start()
    failure = (f"the search for databases failed at {NOW}: NotionHTTPError: Notion answered "
               f"401 (unauthorized); {token_refused(settings.host.token_env)}")

    with tools_over(settings) as tools:
        for call in (tools.inspect_sync, tools.describe, tools.list_writes):
            with pytest.raises(CollectionUnavailable) as refused:
                call()
            assert str(refused.value) == (
                "collection 'pages' cannot be read: it is not synced, and the sync has no "
                f"database to read: {failure}")
    named = Source(name="notices", data_source_id=DS_B)
    with tools_over(settings_for(named, exclude=(db.PAGES,), db_path=path)) as tools:
        with pytest.raises(NothingRegistered) as unregistered:
            tools.inspect_sync()
        assert str(unregistered.value) == (
            "the sync has not registered any of the collections the config names yet "
            f"(notices): {failure}; put that right and start trove-sync again, then ask again")


def test_with_nothing_found_the_refusal_says_to_give_access(
    conn: sqlite3.Connection, path: Path
) -> None:
    settings = settings_for(exclude=(db.PAGES,), db_path=path)
    with FakeNotion() as empty:
        runner_for(conn, empty, settings).start()

    with (tools_over(settings) as tools,
          pytest.raises(CollectionUnavailable, match="give the integration access to one")):
        tools.inspect_sync()
