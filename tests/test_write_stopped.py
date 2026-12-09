"""A write a daemon was stopped in, between its request to Notion and the end of
its row: the next daemon finds the row `pending` from a process that is gone.
It closes it `unknown` as it starts, and a revert of it reads the page to tell
whether it landed rather than saying it did not.

The daemon is the one of `test_write_daemon`; the stop is the row as a killed
process leaves it. Every id, name and value is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from fake_notion import FakeNotion
from test_append_body import stopped_revert
from test_write_daemon import P1, Daemon, fake, short_dir  # noqa: F401 - fixtures

from trove import sources
from trove.profiles import ProfileStore
from trove.sync.write_socket import WriteServer
from trove.sync.writes import WriteService


@pytest.fixture
def started(short_dir: Path, fake: FakeNotion) -> Iterator[list[Daemon]]:  # noqa: F811
    """The daemons started on one database, the last one live; all closed after."""
    daemons: list[Daemon] = [Daemon(short_dir, fake)]
    yield daemons
    daemons[-1].close()


def _restart(daemons: list[Daemon], root: Path, fake: FakeNotion) -> Daemon:  # noqa: F811
    daemons[-1].close()
    daemons.append(Daemon(root, fake))
    return daemons[-1]


def _stopped_after_patch(d: Daemon, amount: int) -> int:
    """A write of Amount whose PATCH landed, its row as a process killed before
    its end leaves it: pending, nothing after."""
    return _stopped(d, d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                              properties={"Amount": amount}))


def _stopped(d: Daemon, answer: dict) -> int:
    """The row of a write that landed, as a process killed before its end leaves it."""
    assert answer["ok"] is True, answer
    with d.conn:
        d.conn.execute("UPDATE writes SET state = 'pending', reason = NULL, after_json = NULL, "
                       "version_after = NULL, finished_at = NULL WHERE id = ?",
                       (answer["write_id"],))
    write_id: int = answer["write_id"]
    return write_id


def _row(d: Daemon, write_id: int) -> dict:
    return next(r for r in d.writes() if r["id"] == write_id)


def test_a_row_left_pending_by_a_stopped_daemon_is_unknown_once_the_next_starts(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    write_id = _stopped_after_patch(started[-1], 42)

    d = _restart(started, short_dir, fake)

    row = _row(d, write_id)
    assert (row["state"], row["reason"]) == ("unknown", "daemon_stopped"), row
    assert row["finished_at"] is not None

    again = _restart(started, short_dir, fake)

    assert _row(again, write_id) == row


def test_a_second_daemon_on_a_live_socket_leaves_the_rows_of_the_live_one_pending(
    started: list[Daemon], fake: FakeNotion  # noqa: F811
) -> None:
    """A second process on the same database is refused the socket: it closes no
    row, for the pending one may be a write the live daemon has under way."""
    d = started[-1]
    write_id = _stopped_after_patch(d, 42)  # pending: as a write under way stands
    store = ProfileStore(d.profiles_path, lambda: sources.names(d.conn, d.settings))

    with pytest.raises(FileExistsError):
        WriteServer(d.socket_path, WriteService(d.conn, d.client, d.settings, store))

    assert _row(d, write_id)["state"] == "pending"


def test_a_revert_of_a_stopped_write_that_landed_says_it_may_have(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    write_id = _stopped_after_patch(started[-1], 42)
    d = _restart(started, short_dir, fake)
    d.mark = len(fake.requests)

    answer = d.call(op="revert", profile="editor", write_id=write_id)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "did not land" not in answer["error"], answer
    assert "landed" in answer["error"] and "look at the page" in answer["error"], answer
    assert [m for m, *_ in fake.requests[d.mark:] if m != "GET"] == []
    assert fake.page(P1)["properties"]["Amount"]["number"] == 42
    assert _row(d, write_id)["state"] == "unknown"


def test_a_revert_of_a_stopped_write_that_did_not_land_says_so_and_closes_it_failed(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    write_id = _stopped_after_patch(started[-1], 42)
    fake.page(P1)["properties"]["Amount"]["number"] = 1  # as before the write
    d = _restart(started, short_dir, fake)
    d.mark = len(fake.requests)

    answer = d.call(op="revert", profile="editor", write_id=write_id)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "did not land" in answer["error"], answer
    assert [m for m, *_ in fake.requests[d.mark:] if m != "GET"] == []
    row = _row(d, write_id)
    assert (row["state"], row["reason"]) == ("failed", "not_landed"), row


def test_a_revert_of_an_append_stopped_before_its_first_request_holds_back_no_revert(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    """Closed `unknown` at the start, the stopped revert is still read against the
    body: it moved nothing, so it ends failed and the next revert trashes the append."""
    d = started[-1]
    body = d.call(op="read_body", page_id=P1)
    done = d.call(op="append_body", profile="editor", page_id=P1, markdown="a\n\nb\n",
                  expected_body_version=body["body_version"])
    assert done["ok"] is True, done
    stopped = stopped_revert(d, done["write_id"])
    d = _restart(started, short_dir, fake)
    assert _row(d, stopped)["state"] == "unknown"

    answer = d.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is True and answer["left"] == [], answer
    assert d.call(op="read_body", page_id=P1)["markdown"] == body["markdown"]
    assert (_row(d, stopped)["state"], _row(d, stopped)["reason"]) == ("failed", "not_landed")


def _revert(d: Daemon, write_id: int, profile: str = "editor") -> dict:
    answer = d.call(op="revert", profile=profile, write_id=write_id)
    assert answer["ok"] is False, answer
    return answer


def _did_not_land(d: Daemon, write_id: int, answer: dict) -> None:
    assert answer["code"] == "invalid_value" and "did not land" in answer["error"], answer
    row = _row(d, write_id)
    assert (row["state"], row["reason"]) == ("failed", "not_landed"), row


def _may_have_landed(d: Daemon, write_id: int, answer: dict) -> None:
    assert answer["code"] == "invalid_value", answer
    assert "may have landed: its daemon stopped" in answer["error"], answer
    assert _row(d, write_id)["state"] == "unknown"


def test_a_stopped_trash_that_landed_is_told_by_the_trash_flag(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    """The trash leaves the properties as they were: only the flag tells it landed."""
    write_id = _stopped(started[-1], started[-1].call(op="trash_page", profile="wide",
                                                      page_id=P1))
    d = _restart(started, short_dir, fake)

    _may_have_landed(d, write_id, _revert(d, write_id, "wide"))


def test_a_stopped_trash_that_did_not_land_says_so(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    write_id = _stopped(started[-1], started[-1].call(op="trash_page", profile="wide",
                                                      page_id=P1))
    fake.page(P1)["in_trash"] = False  # as before the trash
    d = _restart(started, short_dir, fake)

    _did_not_land(d, write_id, _revert(d, write_id, "wide"))


def test_a_stopped_icon_that_landed_is_told_by_the_icon(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    """An icon leaves the properties as they were: only the icon tells it landed."""
    d = started[-1]
    write_id = _stopped(d, d.call(profile="editor", page_id=P1,
                                  expected_version=d.version(P1), icon="\U0001F98A"))
    d = _restart(started, short_dir, fake)

    _may_have_landed(d, write_id, _revert(d, write_id))


def test_a_write_stopped_before_it_kept_its_version_did_not_land(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    """The version and values before go into the row before the PATCH: a row
    without them was stopped before it sent anything."""
    d = started[-1]
    write_id = _stopped_after_patch(d, 42)
    with d.conn:
        d.conn.execute("UPDATE writes SET version_before = NULL, before_json = NULL "
                       "WHERE id = ?", (write_id,))
    fake.page(P1)["properties"]["Amount"]["number"] = 1  # as before the write
    d = _restart(started, short_dir, fake)

    _did_not_land(d, write_id, _revert(d, write_id))


def test_a_stopped_write_is_read_only_within_the_level_of_its_revert(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    write_id = _stopped_after_patch(started[-1], 42)
    d = _restart(started, short_dir, fake)
    d.mark = len(fake.requests)

    answer = _revert(d, write_id, "bystander")

    assert answer["code"] == "forbidden", answer
    assert d.since_mark() == []
    assert _row(d, write_id)["state"] == "unknown"
