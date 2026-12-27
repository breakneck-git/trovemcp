"""The pages that go to the trash, or come back, with what Trove itself wrote.

Notion carries the trash down: to the pages under a page, those in the body of a page, those
under the rows of a database. Search gives none of them as edited, so only a sweep of the
pages outside databases meets them, and the write asks for one: they go a minute after it and
`full_interval_s` after the last sweep, not a day later. So does the start of a daemon, where
the one before it stopped between such a write and its sweep.

The daemon writes over its socket and a `Runner` syncs beside it, on the one connection and
client, over the fake Notion, all on one clock. Every id, name and value is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

import pytest
from daemon import DS_MAIN, EDITED, P1, P2, PROFILES, Daemon, page_id
from fake_notion import FakeNotion, database_of
from support import FakeClock
from test_body import block

from trove import db, sources
from trove.profiles import ProfileStore
from trove.sync import accounts, page_write, write
from trove.sync.runner import Runner
from trove.sync.write_socket import WriteServer
from trove.sync.writes import WriteService

WORKSPACE = {"type": "workspace", "workspace": True}
TOP, CHILD, DEEP = page_id(71), page_id(72), page_id(73)  # TOP > CHILD > DEEP
BESIDE = page_id(74)                                      # under the workspace
UNDER_ROW = page_id(75)                                   # row P1 > UNDER_ROW
SPARE = [page_id(n) for n in (76, 77, 78)]                # under the workspace, no page in them
DB_MAIN = database_of(DS_MAIN)
ALL = PROFILES + """
[profiles.all]
admin = ["*"]
"""


def under(page: str) -> dict:
    return {"type": "page_id", "page_id": page}


class Stand:
    """The daemon and the sync beside it, on one clock."""

    def __init__(self, root: Path, fake: FakeNotion, clock: FakeClock) -> None:
        self.fake, self.clock = fake, clock
        self.daemon = Daemon(root, fake)
        self.daemon.profiles_path.write_text(ALL)
        self._sync()
        self.wait(60)
        assert self.sweeps() == 1

    def _sync(self) -> None:
        self.runner = Runner(self.daemon.conn, self.daemon.client, self.daemon.settings,
                             clock=self.clock, sleep=self.clock.sleep)
        self.runner.start()

    def wait(self, seconds: float) -> None:
        """Ticks of the sync for so long."""
        until = self.clock.now.timestamp() + seconds
        while self.clock.now.timestamp() < until:
            self.clock.advance(self.daemon.settings.host.incremental_interval_s)
            self.runner.tick()

    def next_sweep(self) -> None:
        """As long as a sweep a write asked for may take to come: the lag of search and
        `full_interval_s` after the last, and two ticks."""
        self.wait(write.SEARCH_LAG_S + self.daemon.settings.sync.full_interval_s
                  + 2 * self.daemon.settings.host.incremental_interval_s)

    def restart(self) -> None:
        """A new process on the same database: what the one before held in memory is lost."""
        d = self.daemon
        d.close()
        d.conn = db.open_writer(d.settings.host.db_path)
        self._sync()
        store = ProfileStore(d.profiles_path, lambda: sources.names(d.conn, d.settings))
        d.service = WriteService(d.conn, d.client, d.settings, store,
                                 accounts=accounts.Accounts(None))
        d.server = WriteServer(d.socket_path, d.service)
        d.server.start()

    def call(self, op: str, **request: object) -> dict:
        answer = self.daemon.call(op=op, profile="all", **request)
        assert answer["ok"] is True, answer
        return answer

    def delete_blocks(self, page: str, *blocks: dict) -> dict:
        return self.call("delete_blocks", page_id=page, block_ids=[b["id"] for b in blocks],
                         expected_body_version=self.daemon.read_ok(page)["body_version"])

    def live(self) -> set[str]:
        """The pages outside databases that are answered as live."""
        return {row[0] for row in self.daemon.conn.execute(
            "SELECT id FROM pages WHERE gone_at IS NULL AND data_source_id = ?", (db.PAGES,))}

    def sweeps(self) -> int:
        return self.daemon.conn.execute(
            "SELECT count(*) FROM sync_runs WHERE collection = ? AND kind = 'full'",
            (db.PAGES,)).fetchone()[0]


@pytest.fixture
def stand(short_dir: Path, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch) -> Iterator[Stand]:
    clock = FakeClock(datetime(2026, 10, 17, 8, 0, tzinfo=UTC))
    monkeypatch.setattr(db, "utc_now", lambda: db.stamp(clock.now))
    monkeypatch.setattr(db, "now_utc", lambda: clock.now)
    for pid, parent in ((TOP, WORKSPACE), (CHILD, under(TOP)), (DEEP, under(CHILD)),
                        (BESIDE, WORKSPACE), (UNDER_ROW, under(P1)),
                        *((pid, WORKSPACE) for pid in SPARE)):
        fake.put_loose_page({
            "id": pid, "created_time": EDITED, "last_edited_time": EDITED,
            "properties": {"title": {"id": "title", "type": "title", "title": []}}}, parent)
    stand = Stand(short_dir, fake, clock)
    assert stand.live() == {TOP, CHILD, DEEP, BESIDE, UNDER_ROW, *SPARE}
    yield stand
    stand.daemon.close()


def sub_page(pid: str) -> dict:
    """The block of the page `pid` in the body of the page above it."""
    return {"object": "block", "id": pid, "type": "child_page", "child_page": {"title": "Sub"},
            "has_children": False}


def lose_the_answer(fake: FakeNotion, path: str) -> None:
    """The next PATCH lands with its answer lost, and the look after it fails."""
    fake.fail(path, 503, times=1, method="PATCH", applied=True)
    fake.fail(path, 500, times=3, method="GET", after=1)


# -- a page, trashed and restored --------------------------------------------------


@pytest.mark.parametrize("restarted", [False, True], ids=["one process", "a restart after it"])
def test_the_pages_under_a_page_trove_trashed_go_with_the_next_sweep(
    stand: Stand, restarted: bool
) -> None:
    stand.call("trash_page", page_id=TOP)
    if restarted:
        stand.restart()

    stand.next_sweep()

    assert stand.live() == {BESIDE, UNDER_ROW, *SPARE}
    assert stand.sweeps() == 2


@pytest.mark.parametrize("restarted", [False, True], ids=["one process", "a restart after it"])
def test_the_pages_under_a_page_trove_restored_come_with_the_next_sweep(
    stand: Stand, restarted: bool
) -> None:
    stand.call("trash_page", page_id=TOP)
    stand.next_sweep()
    stand.call("restore_page", page_id=TOP)
    if restarted:
        stand.restart()

    stand.next_sweep()

    assert {TOP, CHILD, DEEP} <= stand.live()
    assert stand.sweeps() == 3


def test_the_pages_under_a_page_whose_trash_lost_its_answer_go_with_the_next_sweep(
    stand: Stand
) -> None:
    lose_the_answer(stand.fake, f"/v1/pages/{TOP}$")
    answer = stand.daemon.call(op="trash_page", profile="all", page_id=TOP)
    assert answer["code"] == "outcome_unknown", answer
    stand.fake.clear_failures()

    stand.next_sweep()

    assert stand.live() == {BESIDE, UNDER_ROW, *SPARE}


@pytest.mark.parametrize("restarted", [False, True], ids=["one process", "a restart after it"])
def test_the_pages_under_a_page_whose_restore_lost_its_answer_come_with_the_next_sweep(
    stand: Stand, restarted: bool
) -> None:
    """Notion leaves the edit time of the page as it was: no incremental pass meets it."""
    stand.fake.edited_as = EDITED
    stand.call("trash_page", page_id=TOP)
    stand.next_sweep()
    assert not {TOP, CHILD, DEEP} & stand.live()
    lose_the_answer(stand.fake, f"/v1/pages/{TOP}$")
    answer = stand.daemon.call(op="restore_page", profile="all", page_id=TOP)
    assert answer["code"] == "outcome_unknown", answer
    stand.fake.clear_failures()
    if restarted:
        stand.restart()

    stand.next_sweep()

    assert {TOP, CHILD, DEEP} <= stand.live()


def test_three_trashes_in_a_row_have_the_list_read_once(stand: Stand) -> None:
    for pid in SPARE:
        stand.call("trash_page", page_id=pid)

    stand.next_sweep()
    stand.next_sweep()

    assert stand.sweeps() == 2


def test_a_row_trashed_as_its_daemon_stopped_goes_with_the_second_tick(stand: Stand) -> None:
    """The row is as the killed process leaves it: pending, and live in the database."""
    row = dict(stand.daemon.row(P2))
    write_id = stand.call("trash_page", page_id=P2)["write_id"]
    with stand.daemon.conn as conn:
        conn.execute("UPDATE pages SET gone_at = NULL, fetched_at = ? WHERE id = ?",
                     (row["fetched_at"], P2))
        conn.execute("UPDATE writes SET state = 'pending', reason = NULL, after_json = NULL, "
                     "finished_at = NULL WHERE id = ?", (write_id,))
    stand.restart()
    assert stand.daemon.row(P2)["gone_at"] is None

    stand.wait(2 * stand.daemon.settings.host.incremental_interval_s)

    assert stand.daemon.row(P2)["gone_at"] is not None


# -- the body of a page ------------------------------------------------------------


@pytest.mark.parametrize("restarted", [False, True], ids=["one process", "a restart after it"])
def test_a_page_in_the_blocks_trove_trashed_goes_and_comes_back_with_the_next_sweep(
    stand: Stand, restarted: bool
) -> None:
    inside = block("toggle", "outer", children=[sub_page(UNDER_ROW)])
    stand.fake.put_children(P1, [block("paragraph", "p"),
                                 {k: v for k, v in inside.items() if k != "children"}])
    stand.fake.put_children(inside["id"], inside["children"])
    deleted = stand.delete_blocks(P1, inside)
    stand.fake.trash(UNDER_ROW)
    if restarted:
        stand.restart()

    stand.next_sweep()
    assert UNDER_ROW not in stand.live()

    stand.call("revert", write_id=deleted["write_id"])
    stand.fake.restore(UNDER_ROW)
    if restarted:
        stand.restart()

    stand.next_sweep()
    assert UNDER_ROW in stand.live()


def test_a_page_in_the_blocks_whose_trash_lost_its_answer_goes_with_the_next_sweep(
    stand: Stand
) -> None:
    held = sub_page(UNDER_ROW)
    stand.fake.put_children(P1, [block("paragraph", "p"), held])
    version = stand.daemon.read_ok(P1)["body_version"]
    stand.fake.fail(f"/v1/blocks/{UNDER_ROW}$", 503, times=1, method="DELETE", applied=True)
    stand.fake.fail(f"/v1/blocks/{UNDER_ROW}$", 500, times=3, method="GET")
    answer = stand.daemon.call(op="delete_blocks", profile="all", page_id=P1,
                               block_ids=[UNDER_ROW], expected_body_version=version)
    assert answer["code"] == "outcome_unknown", answer
    stand.fake.clear_failures()
    stand.fake.trash(UNDER_ROW)

    stand.next_sweep()

    assert UNDER_ROW not in stand.live()


def test_blocks_trashed_with_no_page_in_them_have_no_list_read(stand: Stand) -> None:
    gone = block("paragraph", "p1")
    stand.fake.put_children(P1, [block("paragraph", "p0"), gone])
    deleted = stand.delete_blocks(P1, gone)
    stand.next_sweep()
    assert stand.sweeps() == 1

    stand.call("revert", write_id=deleted["write_id"])  # nor when they come back
    stand.next_sweep()
    assert stand.sweeps() == 1


# -- a database --------------------------------------------------------------------


@pytest.mark.parametrize("restarted", [False, True], ids=["one process", "a restart after it"])
@pytest.mark.parametrize("lost", [False, True], ids=["answered", "its answer lost"])
def test_a_page_under_a_row_goes_and_comes_back_with_the_database(
    stand: Stand, lost: bool, restarted: bool
) -> None:
    def written(op: str) -> None:
        if lost:
            lose_the_answer(stand.fake, f"/v1/databases/{DB_MAIN}$")
        answer = stand.daemon.call(op=op, profile="all", collection="example_db")
        assert answer.get("code") == ("outcome_unknown" if lost else None), answer
        stand.fake.clear_failures()
        if restarted:
            stand.restart()

    written("trash_database")
    for pid in (P1, UNDER_ROW):  # Notion carries the trash down to them
        stand.fake.trash(pid)
    stand.next_sweep()
    assert UNDER_ROW not in stand.live()

    written("restore_database")
    for pid in (P1, UNDER_ROW):
        stand.fake.restore(pid)
    stand.next_sweep()
    assert UNDER_ROW in stand.live()


def test_a_revert_of_the_trash_and_of_the_restore_of_a_database_asks_for_a_sweep_too(
    stand: Stand
) -> None:
    trashed = stand.call("trash_database", collection="example_db")
    for pid in (P1, UNDER_ROW):
        stand.fake.trash(pid)
    stand.next_sweep()

    stand.call("revert", write_id=trashed["write_id"])
    for pid in (P1, UNDER_ROW):
        stand.fake.restore(pid)
    stand.next_sweep()
    assert UNDER_ROW in stand.live()

    stand.call("trash_database", collection="example_db")
    restored = stand.call("restore_database", collection="example_db")
    stand.next_sweep()
    stand.call("revert", write_id=restored["write_id"])
    for pid in (P1, UNDER_ROW):
        stand.fake.trash(pid)
    stand.next_sweep()
    assert UNDER_ROW not in stand.live()


def test_a_dry_run_of_the_trash_of_a_database_has_no_list_read(stand: Stand) -> None:
    stand.call("trash_database", collection="example_db", dry_run=True)

    stand.next_sweep()

    assert stand.sweeps() == 1


# -- the start of a daemon ---------------------------------------------------------


def test_a_start_after_writes_that_take_no_page_along_has_no_list_read(stand: Stand) -> None:
    stand.call("update_page", page_id=P1, properties={"Amount": 5},
               expected_version=stand.daemon.version(P1))
    stand.call("trash_page", page_id=TOP, dry_run=True)
    assert stand.daemon.call(op="trash_page", profile="bystander", page_id=TOP)["ok"] is False
    stand.restart()

    stand.next_sweep()

    assert stand.sweeps() == 1


def test_a_start_after_the_sweep_that_met_the_trash_has_no_list_read(stand: Stand) -> None:
    stand.call("trash_page", page_id=TOP)
    stand.next_sweep()
    assert stand.sweeps() == 2
    stand.restart()

    stand.next_sweep()

    assert stand.sweeps() == 2


def test_starts_one_after_another_have_the_list_read_once(stand: Stand) -> None:
    stand.call("trash_page", page_id=TOP)
    for _ in range(3):
        stand.restart()
        stand.wait(60)

    stand.next_sweep()

    assert stand.sweeps() == 2


def test_a_start_after_a_sweep_that_failed_asks_for_one_all_the_same(stand: Stand) -> None:
    """The sweep met nothing: the last that read the list is the one before the trash."""
    stand.call("trash_page", page_id=TOP)
    stand.fake.fail("/v1/search$", 403, times=10**6, code="restricted_resource")
    stand.next_sweep()
    assert stand.sweeps() == 2 and CHILD in stand.live()
    stand.fake.clear_failures()
    stand.restart()

    stand.next_sweep()

    assert stand.live() == {BESIDE, UNDER_ROW, *SPARE}


def test_a_start_after_a_trash_a_bug_broke_once_it_landed_asks_for_a_sweep(
    stand: Stand, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its row is `failed`, and the page is in the trash all the same."""
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("a bug")

    with monkeypatch.context() as patch:
        patch.setattr(page_write.PageWrites, "_take_flipped", broken)
        answer = stand.daemon.call(op="trash_page", profile="all", page_id=TOP)
    assert answer["ok"] is False
    assert [row[0] for row in stand.daemon.conn.execute("SELECT state FROM writes")] == ["failed"]
    stand.restart()

    stand.next_sweep()

    assert stand.live() == {BESIDE, UNDER_ROW, *SPARE}


def test_a_start_after_a_sweep_that_came_too_soon_after_the_trash_asks_for_another(
    stand: Stand
) -> None:
    """The sweep began half a minute after the trash: search may not have listed yet what
    went with the page."""
    tick = stand.daemon.settings.host.incremental_interval_s
    assert tick < write.SEARCH_LAG_S
    stand.call("trash_page", page_id=SPARE[0])
    began = datetime.fromisoformat(stand.daemon.conn.execute(
        "SELECT max(started_at) FROM sync_runs WHERE kind = 'full' AND collection = ?",
        (db.PAGES,)).fetchone()[0])
    due = began + timedelta(seconds=stand.daemon.settings.sync.full_interval_s)
    while stand.clock.now + timedelta(seconds=tick) < due:
        stand.wait(tick)
    stand.call("trash_page", page_id=TOP)
    assert stand.sweeps() == 1
    stand.wait(tick)
    assert stand.sweeps() == 2
    stand.restart()

    stand.next_sweep()

    assert stand.sweeps() == 3


def test_a_start_after_a_sweep_with_a_gap_that_met_the_trash_has_no_list_read(
    stand: Stand
) -> None:
    """The two searches of the sweep did not meet: it read the list all the same."""
    stand.call("trash_page", page_id=TOP)
    stand.fake.cut_search(3)
    stand.next_sweep()
    error = stand.daemon.conn.execute(
        "SELECT error FROM sync_runs WHERE kind = 'full' AND collection = ? "
        "ORDER BY id DESC", (db.PAGES,)).fetchone()[0]
    assert stand.sweeps() == 2 and "cut at the result limit" in error
    stand.restart()

    stand.next_sweep()

    assert stand.sweeps() == 2


# -- a clock that was ahead --------------------------------------------------------


def test_a_start_after_a_sweep_stamped_ahead_asks_for_one_once_search_lists_what_went(
    stand: Stand
) -> None:
    """The clock is set back, and the page trashed, before the start. The tick after it sweeps,
    for when the last sweep was is not known: too soon for search to list what went."""
    tick = stand.daemon.settings.host.incremental_interval_s
    assert tick < write.SEARCH_LAG_S
    stand.clock.now -= timedelta(hours=5)
    stand.call("trash_page", page_id=TOP)
    stand.restart()
    stand.wait(tick)
    assert stand.sweeps() == 2

    stand.next_sweep()

    assert stand.sweeps() == 3


def test_a_write_stamped_ahead_does_not_put_off_the_sweep_for_one_after_it(
    stand: Stand
) -> None:
    """A page trashed while the clock was ahead, another once it was set right."""
    stand.clock.now += timedelta(hours=20)
    stand.call("trash_page", page_id=SPARE[0])
    stand.clock.now -= timedelta(hours=20)
    stand.next_sweep()
    stand.call("trash_page", page_id=TOP)
    stand.restart()

    stand.next_sweep()

    assert stand.live() == {BESIDE, UNDER_ROW, *SPARE[1:]}


@pytest.mark.parametrize("written", ["while it was ahead", "once it was set right"])
def test_starts_after_a_clock_set_back_have_the_list_read_no_oftener_than_its_interval(
    stand: Stand, written: str
) -> None:
    if written == "while it was ahead":
        stand.call("trash_page", page_id=TOP)
    stand.clock.now -= timedelta(hours=5)
    if written == "once it was set right":
        stand.call("trash_page", page_id=TOP)
    interval = stand.daemon.settings.sync.full_interval_s

    for _ in range(12):
        stand.restart()
        stand.wait(interval / 3)

    began = [datetime.fromisoformat(row[0]) for row in stand.daemon.conn.execute(
        "SELECT started_at FROM sync_runs WHERE kind = 'full' AND collection = ? ORDER BY id",
        (db.PAGES,))][1:]
    assert began and all((b - a).total_seconds() >= interval
                         for a, b in pairwise(began))
