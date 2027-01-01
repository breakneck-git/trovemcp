"""A data source the sync found itself that went to the trash, or out of the integration's
reach: the sync confirms that it is gone, and the freshness of the whole goes on without it.

It is confirmed by one answer where Notion says itself that it is in the trash
(`in_trash` of its GET), and by a full pass where it answered 404 before that pass and in
it, and a search that ended does not have it. Once confirmed it is asked for by a full
pass and at a start alone. One named in [[sources]] is never confirmed: it is told of as
before. Each test drives `Runner` over the fake Notion on 127.0.0.1 and reads what the
tools answer. Every id, title and value is invented.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import host_settings, page_id
from fake_notion import FakeNotion, database_of
from support import FakeClock, client_for
from test_body import block

from trove import db
from trove.catalog import Catalog
from trove.errors import CollectionUnavailable
from trove.notion import SOURCE_NOT_FOUND
from trove.server import Tools
from trove.settings import BodySettings, Source, SyncSettings
from trove.sync import bodies, write
from trove.sync.runner import Runner

DS_A = "00000000-0000-4000-8000-0000000000d1"
DS_B = "00000000-0000-4000-8000-0000000000d2"
T0 = datetime(2026, 10, 17, 7, 0, tzinfo=UTC)
INTERVAL_S = 15
FULL_S = SyncSettings().full_interval_s
IN_TRASH = "the data source is gone: it is in the trash in Notion"
NOT_GIVEN = "Notion does not give the data source: Notion answered 404"
NOT_FOUND = f"{NOT_GIVEN} (object_not_found); {SOURCE_NOT_FOUND}"


def title(text: str) -> list[dict]:
    return [{"type": "text", "plain_text": text, "text": {"content": text}}]


def schema(name: str) -> dict:
    return {"title": title(name), "properties": {
        "Name": {"id": "title", "name": "Name", "type": "title", "title": {}}}}


def page(n: int) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": "2026-10-16T10:00:00.000Z",
        "properties": {"Name": {"id": "title", "type": "title", "title": title(f"Row {n}")}},
    }


class Stand:
    """The sync over the fake and the tools over its database, on one clock."""

    def __init__(self, conn: sqlite3.Connection, fake: FakeNotion, path: Path) -> None:
        self.conn, self.fake, self.path = conn, fake, path
        self.clock = FakeClock(T0)
        self.options: dict[str, Any] = {}
        self.overrides: tuple[Source, ...] = ()
        self.exclude: tuple[str, ...] = ()

    def start(self) -> None:
        """A new process of the sync, and a new one of the server."""
        settings = host_settings(*self.overrides, path=self.path, interval=INTERVAL_S,
                                 sync=SyncSettings(exclude=self.exclude), **self.options)
        self.clock.advance(INTERVAL_S)
        self.runner = Runner(self.conn, client_for(self.fake, clock=self.clock.seconds),
                             settings, clock=self.clock, sleep=self.clock.sleep)
        self.tools = Tools(Catalog(settings, now=lambda: self.clock.now))
        self.runner.start()

    def tick(self) -> None:
        self.clock.advance(INTERVAL_S)
        assert self.runner.tick() == "incremental"

    def full(self) -> None:
        self.clock.advance(FULL_S)
        assert self.runner.tick() == "full"

    def trash(self, in_trash: bool = True, ds_id: str = DS_A) -> None:
        self.fake.database(database_of(ds_id))["in_trash"] = in_trash

    def unshare(self) -> None:
        """Notion answers 404 for the data source, and search does not have it."""
        self.refuse(404)
        self.fake.unsearchable(DS_A)

    def refuse(self, status: int, what: str = "(/query)?", code: str = "object_not_found") -> None:
        self.fake.fail(rf"/data_sources/{DS_A}{what}$", status, times=10_000, code=code,
                       retry_after="0" if status == 429 else None)

    def freshness(self) -> dict:
        """That of every collection together; the tools that count it so agree."""
        of_status = self.tools.inspect_sync()["freshness"]
        assert self.tools.describe()["freshness"] == of_status
        assert self.tools.list_writes()["freshness"] == of_status
        return of_status

    def query(self) -> Any:
        """The rows of the data source, or why there are none."""
        try:
            return self.tools.query("loans")["items"]
        except CollectionUnavailable as exc:
            return exc.reason

    def confirmed(self) -> str | None:
        """When the data source was confirmed gone, by what `inspect_sync` says of it."""
        return self.tools.inspect_sync()["sync_state"]["loans"].get("gone_at")

    def recorded(self) -> dict:
        return json.loads(self.tools.inspect_sync()["sync_meta"].get("sources.gone", "{}"))

    def asked(self, mark: int, ds_id: str = DS_A) -> list[str]:
        """The requests about the data source since request `mark`."""
        return [f"{method} {path.split('?')[0].partition(ds_id)[2]}".strip()
                for method, path, *_ in self.fake.requests[mark:] if ds_id in path]

    @property
    def mark(self) -> int:
        return len(self.fake.requests)


@pytest.fixture(name="fake")
def two_sources() -> Iterator[FakeNotion]:
    with FakeNotion() as fake:
        fake.add_source(DS_A, schema("Loans"))
        fake.add_source(DS_B, schema("Notices"))
        fake.put_page(DS_A, page(1))
        fake.put_page(DS_B, page(2))
        yield fake


@pytest.fixture
def new(conn: sqlite3.Connection, fake: FakeNotion, tmp_path: Path) -> Stand:
    """Not started yet, for a test that sets it up its own way."""
    return Stand(conn, fake, tmp_path / "trove.db")


@pytest.fixture
def stand(new: Stand) -> Stand:
    """Started, every data source read whole."""
    new.start()
    new.full()
    assert new.freshness()["stale"] is False
    assert new.query()[0]["Name"] == "Row 1"
    return new


# -- what a 404 is told as ----------------------------------------------------


def _log_of(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("loans: ")]


def test_the_log_says_what_to_look_at_where_notion_does_not_find_it(
    stand: Stand, caplog: pytest.LogCaptureFixture
) -> None:
    stand.unshare()
    stand.tick()
    stand.start()

    passed, at_start = _log_of(caplog)
    assert "pass failed" in passed and "schema not read at start" in at_start
    for line in (passed, at_start):
        assert line.endswith(f"Notion answered 404 (object_not_found); {SOURCE_NOT_FOUND}")


def test_one_in_the_trash_is_told_of_the_trash_alone(
    stand: Stand, caplog: pytest.LogCaptureFixture
) -> None:
    stand.trash()
    stand.full()

    (line,) = _log_of(caplog)
    assert line.endswith("it is in the trash in Notion")
    assert stand.query() == IN_TRASH


# -- in the trash ------------------------------------------------------------


def test_a_database_in_the_trash_leaves_the_rest_fresh_and_comes_back(stand: Stand) -> None:
    stand.trash()
    stand.tick()
    # One 404 of its rows says nothing yet of the data source being gone for good.
    assert stand.freshness()["stale"] is True
    assert stand.query() == NOT_FOUND

    stand.full()

    assert stand.freshness()["stale"] is False
    assert stand.freshness()["warning"] is None
    assert stand.query() == IN_TRASH
    assert f"loans: {IN_TRASH}" in stand.tools.inspect_sync()["problems"]
    assert stand.confirmed() == db.stamp(stand.clock.now)
    assert stand.recorded() == {DS_A: stand.confirmed()}

    stand.trash(False)
    stand.full()

    assert stand.query()[0]["Name"] == "Row 1"
    assert stand.freshness()["stale"] is False
    assert stand.confirmed() is None and stand.recorded() == {}


@pytest.mark.parametrize("held_by", ["database", "data source"])
def test_one_full_pass_confirms_it_with_no_404_before_and_no_search(
    stand: Stand, held_by: str
) -> None:
    if held_by == "database":
        stand.trash()
    else:
        stand.fake.source(DS_A)["in_trash"] = True
    stand.fake.fail(r"/search$", 400, times=1, code="validation_error")

    stand.full()

    assert any("the search for databases failed" in line
               for line in stand.tools.inspect_sync()["problems"])
    assert stand.confirmed() is not None
    assert stand.freshness()["stale"] is False


def test_the_first_time_it_was_confirmed_stands(stand: Stand) -> None:
    stand.trash()
    stand.full()
    first = stand.confirmed()

    stand.full()

    assert first is not None and stand.confirmed() == first


def test_of_two_that_are_gone_one_comes_back_and_the_other_stays(stand: Stand) -> None:
    stand.trash()
    stand.full()
    first = stand.confirmed()
    stand.trash(ds_id=DS_B)
    stand.full()
    second = stand.recorded()[DS_B]
    assert first is not None and first < second
    assert stand.recorded() == {DS_A: first, DS_B: second}

    stand.trash(False, ds_id=DS_B)
    stand.full()

    assert [row["Name"] for row in stand.tools.query("notices")["items"]] == ["Row 2"]
    assert stand.query() == IN_TRASH
    assert stand.confirmed() == first
    assert stand.recorded() == {DS_A: first}
    mark = stand.mark
    stand.tick()
    assert stand.asked(mark) == [] and stand.asked(mark, DS_B) == ["POST /query"]


def test_one_not_recorded_is_forgotten_without_the_lock_of_a_write(stand: Stand) -> None:
    """Every pass that is answered forgets its data source, gone or not."""
    statements: list[str] = []
    stand.conn.set_trace_callback(statements.append)
    write.forget_gone(stand.conn, DS_A)
    stand.conn.set_trace_callback(None)

    assert [s.split()[0] for s in statements] == ["SELECT"]


def test_the_answers_do_not_flicker_while_it_is_checked(stand: Stand) -> None:
    stand.trash()
    stand.full()
    seen: list[tuple[bool, Any]] = []

    def look() -> None:
        seen.append((stand.freshness()["stale"], stand.query()))

    for method in ("GET", "POST"):
        stand.fake.slow(method, look)
    stand.full()
    stand.start()
    stand.tick()
    stand.full()

    assert len(seen) > 6
    assert {stale for stale, _ in seen} == {False}
    assert all(isinstance(said, str) and said.startswith("the data source is gone: ")
               for _, said in seen)


def test_once_confirmed_it_is_asked_for_by_a_full_pass_and_a_start_alone(stand: Stand) -> None:
    stand.trash()
    stand.full()

    mark = stand.mark
    stand.tick()
    stand.tick()
    assert stand.asked(mark) == []
    assert stand.asked(mark, DS_B) == ["POST /query"] * 2

    mark = stand.mark
    stand.full()
    assert stand.asked(mark) == ["GET"]

    mark = stand.mark
    stand.start()
    assert stand.asked(mark) == ["GET"]
    stand.tick()
    assert stand.asked(mark) == ["GET"]


def test_it_stays_confirmed_over_a_restart_and_is_read_by_the_first_tick_once_back(
    stand: Stand,
) -> None:
    stand.trash()
    stand.full()
    at = stand.confirmed()
    assert at is not None

    stand.start()
    assert (stand.confirmed(), stand.freshness()["stale"]) == (at, False)
    stand.tick()
    assert (stand.confirmed(), stand.freshness()["stale"]) == (at, False)

    stand.trash(False)
    stand.start()
    stand.tick()
    assert stand.query()[0]["Name"] == "Row 1"
    assert stand.recorded() == {}
    assert stand.freshness()["stale"] is False


@pytest.mark.parametrize("mark", [write.record_success, "full"])
def test_a_record_that_outlived_the_return_of_its_database_is_no_word_of_a_new_404(
    stand: Stand, mark: Any
) -> None:
    """A version older than the record leaves it as it is when it reads the database again;
    the next one that knows it starts on such a file."""
    stand.trash()
    stand.trash(ds_id=DS_B)
    stand.full()
    first = stand.recorded()
    assert set(first) == {DS_A, DS_B}
    stand.trash(False)
    stand.clock.advance(FULL_S)
    later = db.stamp(stand.clock.now)
    with write.transaction(stand.conn):
        write.record_source_http(stand.conn, "loans", None)
        write.record_attempt(stand.conn, "loans", "incremental", later, None)
        if mark == "full":
            write.record_full(stand.conn, "loans", later, None)
        else:
            mark(stand.conn, "loans", later)
    assert stand.recorded() == first

    # Out of reach for a moment, the first Notion answers of it.
    stand.fake.fail(rf"/data_sources/{DS_A}(/query)?$", 404, times=2, code="object_not_found")
    stand.start()
    stand.tick()

    assert stand.query() == NOT_FOUND
    assert stand.confirmed() is None
    assert stand.freshness()["stale"] is True
    assert stand.recorded() == {DS_B: first[DS_B]}  # in the trash still


def test_it_stays_confirmed_once_notion_answers_404_for_it(stand: Stand) -> None:
    stand.trash()
    stand.full()
    at = stand.confirmed()

    stand.refuse(404)
    stand.full()

    assert at is not None and stand.confirmed() == at
    assert stand.freshness()["stale"] is False
    assert stand.query() == NOT_FOUND


# -- out of the integration's reach ------------------------------------------


def test_one_unshared_is_confirmed_by_the_full_pass_after_its_first_404(stand: Stand) -> None:
    stand.unshare()
    stand.full()
    assert stand.confirmed() is None
    assert stand.freshness()["stale"] is True

    stand.tick()  # 404 again, but no search of this tick says that it is not there
    assert stand.confirmed() is None

    stand.full()
    assert stand.confirmed() is not None
    assert stand.freshness()["stale"] is False
    assert stand.query() == NOT_FOUND


def test_one_search_still_has_is_not_confirmed(stand: Stand) -> None:
    stand.refuse(404)
    for _ in range(3):
        stand.full()

    assert stand.confirmed() is None
    assert stand.freshness()["stale"] is True


@pytest.mark.parametrize("broken", ["failed", "cut"])
def test_a_search_that_did_not_end_confirms_nothing(stand: Stand, broken: str) -> None:
    stand.unshare()
    stand.tick()
    if broken == "failed":
        stand.fake.fail(r"/search$", 400, times=1, code="validation_error")
    else:
        stand.fake.cut_search()

    stand.full()

    assert stand.confirmed() is None
    assert stand.freshness()["stale"] is True


def _429(stand: Stand) -> None:
    stand.refuse(429)


def _503(stand: Stand) -> None:
    stand.refuse(503)


def _400(stand: Stand) -> None:
    stand.refuse(400, code="validation_error")


def _cut_off(stand: Stand) -> None:
    def hang_up() -> None:
        raise ConnectionResetError

    stand.fake.fail(rf"/data_sources/{DS_A}$", 503, times=100, then=hang_up)


@pytest.mark.parametrize("fails", [_429, _503, _400, _cut_off])
def test_a_failure_other_than_a_404_is_no_second_404(
    stand: Stand, fails: Callable[[Stand], None]
) -> None:
    """The 404 before it still stands in the state: it is the answer of this pass that
    counts."""
    stand.unshare()
    stand.tick()
    stand.fake.clear_failures()
    fails(stand)

    stand.full()

    assert stand.query().startswith(NOT_GIVEN)
    assert stand.confirmed() is None
    assert stand.freshness()["stale"] is True


def test_one_whose_schema_is_answered_and_rows_are_not_is_confirmed_too(stand: Stand) -> None:
    stand.refuse(404, "/query")
    stand.fake.unsearchable(DS_A)
    stand.tick()

    stand.full()
    at = stand.confirmed()
    assert at is not None and stand.freshness()["stale"] is False

    stand.full()
    assert (stand.confirmed(), stand.freshness()["stale"]) == (at, False)

    stand.start()
    stand.tick()
    assert (stand.confirmed(), stand.freshness()["stale"]) == (at, False)


def test_one_404_and_then_an_answer_confirms_nothing(stand: Stand) -> None:
    stand.fake.unsearchable(DS_A)
    stand.fake.fail(rf"/data_sources/{DS_A}/query$", 404, times=1, code="object_not_found")
    stand.tick()
    stand.full()

    assert stand.recorded() == {} and stand.confirmed() is None
    assert stand.query()[0]["Name"] == "Row 1"
    assert stand.freshness()["stale"] is False


# -- the rest ----------------------------------------------------------------


@pytest.mark.parametrize("goes", [Stand.trash, Stand.unshare])
def test_one_named_in_sources_is_told_of_as_before(
    new: Stand, goes: Callable[[Stand], None]
) -> None:
    new.overrides = (Source(name="loans", data_source_id=DS_A),)
    new.start()
    new.full()
    goes(new)
    new.tick()
    for _ in range(2):
        new.full()

    assert new.confirmed() is None
    assert new.freshness()["stale"] is True
    mark = new.mark
    new.tick()
    assert new.asked(mark) == ["POST /query"]


def test_one_confirmed_and_then_named_in_sources_is_told_of_again(stand: Stand) -> None:
    stand.trash()
    stand.full()
    assert stand.freshness()["stale"] is False

    stand.overrides = (Source(name="loans", data_source_id=DS_A),)
    stand.start()

    assert stand.recorded() == {}
    assert stand.freshness()["stale"] is True
    stand.tick()
    stand.full()
    assert stand.confirmed() is None
    assert stand.freshness()["stale"] is True


def test_a_403_is_never_taken_for_gone(stand: Stand) -> None:
    stand.fake.unsearchable(DS_A)
    stand.refuse(403, code="restricted_resource")
    stand.tick()
    stand.full()
    stand.full()

    assert stand.recorded() == {}
    fresh = stand.freshness()
    assert fresh["stale"] is True and "403 restricted_resource" in fresh["warning"]


def test_a_403_after_it_was_confirmed_is_told_and_a_404_again_is_gone(stand: Stand) -> None:
    stand.trash()
    stand.full()
    at = stand.confirmed()
    assert at is not None
    stand.refuse(403, code="restricted_resource")
    stand.full()

    fresh = stand.freshness()
    assert fresh["stale"] is True and "403 restricted_resource" in fresh["warning"]
    assert stand.confirmed() is None

    stand.fake.clear_failures()
    stand.full()
    assert stand.confirmed() == at
    assert stand.freshness()["stale"] is False


@pytest.mark.parametrize("fails", [_429, _503, _400, _cut_off])
def test_a_failure_other_than_a_404_leaves_it_confirmed(
    stand: Stand, fails: Callable[[Stand], None]
) -> None:
    stand.trash()
    stand.full()
    at = stand.confirmed()
    fails(stand)

    stand.full()

    assert at is not None and stand.confirmed() == at
    assert stand.freshness()["stale"] is False


def test_its_pages_and_bodies_stay_and_its_bodies_are_not_asked_for(new: Stand) -> None:
    for n in (1, 2):
        new.fake.put_children(page_id(n), [block("paragraph", f"text {n}")])
    new.options = {"bodies": BodySettings(enabled=True, rpm=600)}
    new.start()

    def tick_and_pause() -> None:
        """One tick and the pause after it, the bodies read in it."""
        new.clock.stop = threading.Event()
        new.clock.stop_after = len(new.clock.sleeps) + 1
        new.runner.run(new.clock.stop)

    def kept() -> list[tuple]:
        return [tuple(row) for table, key in (("pages", "id"), ("bodies", "page_id"))
                for row in new.conn.execute(
                    f"SELECT * FROM {table} WHERE {key} = ?", (page_id(1),))]

    tick_and_pause()
    tick_and_pause()
    before = kept()
    assert len(before) == 2 and "text 1\n" in before[1]

    new.trash()
    new.clock.advance(bodies.SWEEP_S + 60)  # every body is due to be read again
    mark = new.mark
    tick_and_pause()
    tick_and_pause()

    children = [path for _, path, *_ in new.fake.requests[mark:] if "/children" in path]
    assert any(page_id(2) in path for path in children)
    assert not any(page_id(1) in path for path in children)
    assert new.confirmed() is not None
    assert kept() == before


@pytest.mark.parametrize("exclude", [(), ("pages",)])
def test_with_every_database_gone_the_pages_answer_for_the_rest(
    new: Stand, exclude: tuple[str, ...]
) -> None:
    """With the pages left out too there is nothing to be fresh: the reason is told."""
    new.exclude = (DS_B, *exclude)
    new.start()
    new.full()
    new.trash()
    new.full()

    assert new.confirmed() is not None
    fresh = new.freshness()
    if exclude:
        assert fresh["stale"] is True and "in the trash" in fresh["warning"]
    else:
        assert fresh["stale"] is False and fresh["success_at"] is not None
