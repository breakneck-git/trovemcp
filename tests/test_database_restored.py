"""A database confirmed gone and brought back by Trove itself: its rows are read by the next
pass, not by the next full one.

The daemon writes over its socket and a `Runner` syncs beside it, on the one connection and
client, over the fake Notion; a test reads what `query` answers. The collections are ones the
sync found by itself, for one named in [[sources]] is never confirmed gone. Every id, name
and value is invented.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from daemon import DS_MAIN, DS_OTHER, Daemon
from fake_notion import FakeNotion, database_of
from support import FakeClock
from test_write_admin import PROFILES_4

from trove import db
from trove.catalog import Catalog
from trove.errors import CollectionUnavailable
from trove.notion import SOURCE_NOT_FOUND
from trove.server import Tools
from trove.sync.runner import Runner

DB_MAIN = database_of(DS_MAIN)
IN_TRASH = "the data source is gone: it is in the trash in Notion"
NOT_GIVEN = "Notion does not give the data source: Notion answered 404"
BACK_ERROR = "Trove took it out of the trash, and the next pass reads it"
BROUGHT_BACK = f"the data source is not read yet: {BACK_ERROR}"
BOTH = """
[profiles.both]
admin = ["example_db", "other_db"]
"""


class Stand:
    """The daemon, the sync beside it and the tools over their database."""

    def __init__(self, root: Path, fake: FakeNotion) -> None:
        self.fake = fake
        self.daemon = Daemon(root, fake)
        self.daemon.profiles_path.write_text(PROFILES_4 + BOTH)
        self.named = self.daemon.settings.sources
        # Known from here on as found by the sync, under the names they have.
        object.__setattr__(self.daemon.settings, "sources", ())
        self.clock = FakeClock(datetime(2026, 10, 17, 8, 0, tzinfo=UTC))
        self.runner = Runner(self.daemon.conn, self.daemon.client, self.daemon.settings,
                             clock=self.clock, sleep=self.clock.sleep)
        self.tools = Tools(Catalog(self.daemon.settings, now=lambda: self.clock.now))
        self.runner.start()
        self.tick()  # the first tick goes on from the marks there are
        self.full()

    def tick(self) -> None:
        self.clock.advance(self.daemon.settings.host.incremental_interval_s)
        assert self.runner.tick() == "incremental"

    def full(self) -> None:
        self.clock.advance(self.daemon.settings.sync.full_interval_s)
        assert self.runner.tick() == "full"

    def call(self, op: str, **request: Any) -> dict:
        answer = self.daemon.call(op=op, profile="both", **request)
        assert answer["ok"] is True, answer
        return answer

    def query(self, collection: str = "example_db") -> Any:
        """The names of its rows, or why there are none."""
        try:
            return sorted(row["Name"] for row in self.tools.query(collection)["items"])
        except CollectionUnavailable as exc:
            return exc.reason

    def trash(self) -> dict:
        """Trashed by Trove, and confirmed gone by a full pass."""
        trashed = self.call("trash_database", collection="example_db")
        self.full()
        assert self.query() == IN_TRASH
        self.tick()
        assert self.query() == IN_TRASH
        return trashed

    def restart(self) -> None:
        """A new process of the sync over the same database; the writes are not served."""
        self.daemon.close()
        self.daemon.conn = db.open_writer(self.daemon.settings.host.db_path)
        self.runner = Runner(self.daemon.conn, self.daemon.client, self.daemon.settings,
                             clock=self.clock, sleep=self.clock.sleep)
        self.runner.start()

    def reads(self) -> list[str]:
        """The data sources whose schema was read since the write of the last call."""
        log = [(method, path) for method, path, *_ in self.daemon.requests()]
        sent = max(n for n, (method, _path) in enumerate(log) if method == "PATCH")
        return [path.removeprefix("/v1/data_sources/") for method, path in log[sent + 1:]
                if method == "GET" and path.startswith("/v1/data_sources/")]


@pytest.fixture
def stand(short_dir: Path, fake: FakeNotion) -> Iterator[Stand]:
    stand = Stand(short_dir, fake)
    assert stand.query() == ["Item 1", "Item 2"]
    yield stand
    stand.daemon.close()


def _restore(stand: Stand, _trashed: dict) -> dict:
    return stand.call("restore_database", collection="example_db")


def _revert(stand: Stand, trashed: dict) -> dict:
    return stand.call("revert", write_id=trashed["write_id"])


def _answer_lost(back: Callable[[Stand, dict], dict]) -> Callable[[Stand, dict], dict]:
    def lost(stand: Stand, trashed: dict) -> dict:
        stand.fake.fail(f"/v1/databases/{DB_MAIN}$", 502, 1, method="PATCH", applied=True)
        return back(stand, trashed)

    return lost


def _back_already(stand: Stand, trashed: dict) -> dict:
    """Taken out of the trash in Notion, and then restored by Trove all the same."""
    stand.fake.database(DB_MAIN)["in_trash"] = False
    stand.tick()
    assert stand.query() == IN_TRASH
    return _restore(stand, trashed)


BACK = {
    "restore_database": _restore,
    "revert of a trash_database": _revert,
    "restore_database, its answer lost": _answer_lost(_restore),
    "revert of a trash_database, its answer lost": _answer_lost(_revert),
    "restore_database of one that is back already": _back_already,
}


@pytest.mark.parametrize("how", BACK)
def test_a_database_trove_brings_back_is_read_by_the_next_pass(stand: Stand, how: str) -> None:
    trashed = stand.trash()

    answer = BACK[how](stand, trashed)
    stand.tick()

    assert stand.query() == ["Item 1", "Item 2"]
    assert stand.tools.inspect_sync()["freshness"]["stale"] is False
    assert stand.tools.inspect_sync()["sync_state"]["example_db"]["gone_at"] is None
    assert set(answer) == {"ok", "write_id", "database", "diff"}
    assert stand.daemon.writes()[-1]["state"] == "done"


def test_a_database_back_from_a_long_stay_in_the_trash_is_no_problem(stand: Stand) -> None:
    """Its last full pass that passed is as old as the stay, and the last one failed for
    what is over."""
    stand.trash()
    for _ in range(3):
        stand.full()
    assert stand.tools.inspect_sync()["problems"] == [f"example_db: {IN_TRASH}"]

    stand.call("restore_database", collection="example_db")
    stand.tick()

    report = stand.tools.inspect_sync()
    assert stand.query() == ["Item 1", "Item 2"]
    assert report["problems"] == []
    assert report["freshness"]["warning"] is None


def test_every_collection_of_the_database_is_read_by_the_next_pass(
    stand: Stand, fake: FakeNotion
) -> None:
    fake.source(DS_OTHER)["parent"] = {"type": "database_id", "database_id": DB_MAIN}
    fake.database(DB_MAIN)["data_sources"].append({"id": DS_OTHER, "name": ""})
    stand.trash()
    assert stand.query("other_db") == IN_TRASH

    stand.call("restore_database", collection="example_db")
    stand.tick()

    assert stand.query() == ["Item 1", "Item 2"]
    assert stand.query("other_db") == ["Other"]


def test_one_collection_that_is_not_read_does_not_hold_back_the_other(
    stand: Stand, fake: FakeNotion
) -> None:
    fake.source(DS_OTHER)["parent"] = {"type": "database_id", "database_id": DB_MAIN}
    fake.database(DB_MAIN)["data_sources"].append({"id": DS_OTHER, "name": ""})
    stand.trash()
    # The first GET is of the check before the write.
    fake.fail(f"/v1/data_sources/{DS_MAIN}$", 400, 1, method="GET", after=1,
              code="validation_error")

    stand.call("restore_database", collection="example_db")
    stand.tick()

    assert stand.query() == ["Item 1", "Item 2"]
    assert stand.query("other_db") == ["Other"]


def test_a_restore_whose_schema_is_not_read_answers_the_same_and_its_rows_are_read(
    stand: Stand, fake: FakeNotion
) -> None:
    stand.trash()
    fake.fail(f"/v1/data_sources/{DS_MAIN}$", 400, 1, method="GET", after=1,
              code="validation_error")

    answer = stand.call("restore_database", collection="example_db")

    assert set(answer) == {"ok", "write_id", "database", "diff"}
    assert answer["diff"] == {"in_trash": [True, False]}
    stand.tick()
    assert stand.query() == ["Item 1", "Item 2"]


@pytest.mark.parametrize("late", ["the rows", "the schema", "both"])
def test_a_404_right_after_the_restore_does_not_put_off_the_rows_to_a_full_pass(
    stand: Stand, fake: FakeNotion, late: str
) -> None:
    """Notion may be late to show that the database is back: the first pass it answers
    has the rows."""
    stand.trash()
    if late != "the rows":
        fake.fail(f"/v1/data_sources/{DS_MAIN}$", 404, 1, method="GET", after=1,
                  code="object_not_found")
    if late != "the schema":
        fake.fail(f"/v1/data_sources/{DS_MAIN}/query$", 404, 1, code="object_not_found")

    stand.call("restore_database", collection="example_db")
    if late != "the schema":
        stand.tick()
        assert stand.query().startswith(NOT_GIVEN)
        assert stand.tools.inspect_sync()["freshness"]["stale"] is True
    stand.tick()

    assert stand.query() == ["Item 1", "Item 2"]
    assert stand.tools.inspect_sync()["freshness"]["stale"] is False


def test_one_trashed_again_right_after_the_restore_is_confirmed_gone_anew(
    stand: Stand, fake: FakeNotion
) -> None:
    stand.trash()
    first = stand.tools.inspect_sync()["sync_state"]["example_db"]["gone_at"]
    stand.call("restore_database", collection="example_db")
    fake.database(DB_MAIN)["in_trash"] = True

    stand.tick()
    assert stand.tools.inspect_sync()["sync_state"]["example_db"]["gone_at"] is None
    assert stand.tools.inspect_sync()["freshness"]["stale"] is True
    stand.full()

    assert stand.query() == IN_TRASH
    assert stand.tools.inspect_sync()["sync_state"]["example_db"]["gone_at"] > first
    assert stand.tools.inspect_sync()["freshness"]["stale"] is False


def _inside_the_next_pass(
    stand: Stand, monkeypatch: pytest.MonkeyPatch, act: Callable[[], object]
) -> None:
    """`act` comes in the middle of the next pass, a full one: once Notion has answered it
    that the database is in the trash, before the pass has that answer."""
    client = stand.daemon.client
    real = client.get_data_source
    full = stand.full
    acted: list[dict] = []

    def answered_before(ds_id: str, *args: Any, **kwargs: Any) -> dict:
        answer = real(ds_id, *args, **kwargs)
        if ds_id == DS_MAIN and not acted:
            assert answer["in_trash"] is True
            acted.append(answer)
            act()
        return answer

    def and_it_did() -> None:
        full()
        assert acted

    monkeypatch.setattr(client, "get_data_source", answered_before)
    monkeypatch.setattr(stand, "full", and_it_did)


@pytest.mark.parametrize("confirmed", [False, True], ids=["first", "confirmed_twice"])
def test_a_restore_inside_a_full_pass_is_not_undone_by_what_the_pass_read_before_it(
    stand: Stand, monkeypatch: pytest.MonkeyPatch, confirmed: bool
) -> None:
    """The pass was told that the database is in the trash, and says so once it ends."""
    if confirmed:
        stand.trash()
        stand.call("restore_database", collection="example_db")
        stand.tick()
        stand.trash()
    else:
        stand.call("trash_database", collection="example_db")
    _inside_the_next_pass(stand, monkeypatch, lambda: stand.call(
        "restore_database", collection="example_db"))
    stand.full()
    assert stand.tools.inspect_sync()["sync_state"]["example_db"]["gone_at"] is None
    assert stand.tools.inspect_sync()["freshness"]["stale"] is True

    stand.tick()

    assert stand.query() == ["Item 1", "Item 2"]
    assert stand.tools.inspect_sync()["freshness"]["stale"] is False


def test_a_restore_after_the_search_of_a_full_tick_is_not_undone_by_a_late_404(
    stand: Stand, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The search did not have the database, and its own pass, begun after the restore,
    meets the 404 Notion still answers."""
    stand.trash()
    client = stand.daemon.client
    real = client.search_data_sources
    searched: list[list[dict]] = []

    def then_restored() -> list[dict]:
        found = real()
        if not searched:
            searched.append(found)
            # The check before the write is answered; the schema after it and the pass not.
            fake.fail(f"/v1/data_sources/{DS_MAIN}(/query)?$", 404, 2, after=1,
                      code="object_not_found")
            stand.call("restore_database", collection="example_db")
        return found

    monkeypatch.setattr(client, "search_data_sources", then_restored)
    stand.full()
    assert searched and DS_MAIN not in {found["id"] for found in searched[0]}
    assert stand.tools.inspect_sync()["sync_state"]["example_db"]["gone_at"] is None

    stand.tick()

    assert stand.query() == ["Item 1", "Item 2"]


def test_one_restored_and_trashed_again_is_confirmed_gone_each_time(stand: Stand) -> None:
    for _ in range(2):
        stand.trash()
        stand.call("restore_database", collection="example_db")
        stand.tick()
        assert stand.query() == ["Item 1", "Item 2"]


def test_only_a_restore_reads_the_schema_again(stand: Stand) -> None:
    def asked(op: str, **request: Any) -> tuple[list[str], dict]:
        stand.daemon.mark = len(stand.fake.requests)
        answer = stand.call(op, **request)
        return stand.reads(), answer

    updated, update = asked("update_database", collection="example_db", title="Ours")
    unupdated, _ = asked("revert", write_id=update["write_id"])
    trashed, _ = asked("trash_database", collection="example_db")
    restored, restore = asked("restore_database", collection="example_db")
    trashed_again, _ = asked("revert", write_id=restore["write_id"])

    assert (updated, unupdated, trashed, trashed_again) == ([], [], [], [])
    assert restored == [DS_MAIN]


def test_a_dry_run_of_a_restore_leaves_it_gone(stand: Stand) -> None:
    stand.trash()
    stand.daemon.mark = len(stand.fake.requests)

    answer = stand.call("restore_database", collection="example_db", dry_run=True)
    stand.tick()

    assert answer["dry_run"] is True
    assert stand.query() == IN_TRASH
    asked = [path for _method, path in stand.daemon.since_mark() if DS_MAIN in path]
    assert asked == [f"/v1/data_sources/{DS_MAIN}"]  # the check before the write


# -- between the restore and the pass that reads it: what is said of it ---------


def _said_brought_back(stand: Stand) -> None:
    report = stand.tools.inspect_sync()
    assert stand.query() == BROUGHT_BACK
    assert report["problems"] == [f"example_db: {BROUGHT_BACK}"]
    assert report["freshness"]["stale"] is True
    assert report["sync_state"]["example_db"]["gone_at"] is None


def _said_in_trash(stand: Stand) -> None:
    assert stand.query() == IN_TRASH
    assert stand.tools.inspect_sync()["problems"] == [f"example_db: {IN_TRASH}"]


def _said_gone_by_the_next_passes(stand: Stand) -> None:
    """An ordinary pass asks for the rows alone, and is told of a 404; a full one is told
    why."""
    stand.tick()
    assert stand.query() == f"{NOT_GIVEN} (object_not_found); {SOURCE_NOT_FOUND}"
    stand.full()
    _said_in_trash(stand)


def _restored_inside_a_pass(
    stand: Stand, monkeypatch: pytest.MonkeyPatch,
    back: Callable[[Stand, dict], dict] = _restore,
) -> None:
    trashed = stand.call("trash_database", collection="example_db")
    _inside_the_next_pass(stand, monkeypatch, lambda: back(stand, trashed))
    stand.full()


@pytest.mark.parametrize("back", [_restore, _revert], ids=["restore_database", "revert"])
def test_one_brought_back_inside_a_pass_is_said_to_be_back_until_the_next(
    stand: Stand, monkeypatch: pytest.MonkeyPatch, back: Callable[[Stand, dict], dict]
) -> None:
    _restored_inside_a_pass(stand, monkeypatch, back)
    _said_brought_back(stand)

    stand.tick()

    assert stand.query() == ["Item 1", "Item 2"]
    assert stand.tools.inspect_sync()["problems"] == []


def test_one_named_in_the_config_is_said_to_be_back_too(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is never confirmed gone, and fails its passes as any other does."""
    object.__setattr__(stand.daemon.settings, "sources", stand.named)

    _restored_inside_a_pass(stand, monkeypatch)

    _said_brought_back(stand)


def test_one_whose_schema_is_not_read_after_the_restore_is_said_to_be_back(
    stand: Stand, fake: FakeNotion
) -> None:
    """The pass that found it in the trash ended long before the restore."""
    stand.trash()
    fake.fail(f"/v1/data_sources/{DS_MAIN}$", 400, 1, method="GET", after=1,
              code="validation_error")

    stand.call("restore_database", collection="example_db")

    _said_brought_back(stand)


def test_the_warning_beside_the_rows_of_one_brought_back_does_not_say_it_is_in_the_trash(
    stand: Stand
) -> None:
    stand.trash()
    stand.call("restore_database", collection="example_db")

    freshness = stand.tools.query("example_db")["freshness"]

    assert freshness["stale"] is True
    assert freshness["attempt_error"] == f"example_db: {BACK_ERROR}"
    assert "in the trash" not in freshness["warning"]


def test_one_put_in_the_trash_in_notion_after_the_restore_is_gone_by_the_next_pass(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    _restored_inside_a_pass(stand, monkeypatch)
    stand.fake.database(DB_MAIN)["in_trash"] = True
    _said_brought_back(stand)

    _said_gone_by_the_next_passes(stand)


def test_one_trove_puts_in_the_trash_again_is_in_the_trash_at_once(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    _restored_inside_a_pass(stand, monkeypatch)
    _said_brought_back(stand)

    stand.call("trash_database", collection="example_db")

    _said_in_trash(stand)
    _said_gone_by_the_next_passes(stand)


def test_one_restored_and_trashed_again_inside_a_pass_is_in_the_trash(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    def twice(stand: Stand, trashed: dict) -> dict:
        _restore(stand, trashed)
        return stand.call("trash_database", collection="example_db")

    _restored_inside_a_pass(stand, monkeypatch, twice)

    _said_in_trash(stand)


def test_one_restored_trashed_and_restored_inside_a_pass_is_said_to_be_back(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    def thrice(stand: Stand, trashed: dict) -> dict:
        _restore(stand, trashed)
        stand.call("trash_database", collection="example_db")
        return _restore(stand, trashed)

    _restored_inside_a_pass(stand, monkeypatch, thrice)
    _said_brought_back(stand)

    stand.tick()

    assert stand.query() == ["Item 1", "Item 2"]


def test_a_restart_before_the_next_pass_does_not_say_it_is_in_the_trash(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The start reads the schema, and the rows kept are answered until the pass."""
    _restored_inside_a_pass(stand, monkeypatch)

    stand.restart()

    freshness = stand.tools.inspect_sync()["freshness"]
    assert stand.query() == ["Item 1", "Item 2"]
    assert freshness["stale"] is True
    assert freshness["attempt_error"] == f"example_db: {BACK_ERROR}"
    stand.tick()
    assert stand.query() == ["Item 1", "Item 2"]
    assert stand.tools.inspect_sync()["freshness"]["stale"] is False


def test_one_trashed_again_before_a_restart_is_gone_by_the_first_pass_after_it(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    _restored_inside_a_pass(stand, monkeypatch)
    stand.fake.database(DB_MAIN)["in_trash"] = True

    stand.restart()

    _said_brought_back(stand)
    _said_gone_by_the_next_passes(stand)
