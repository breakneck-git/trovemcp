"""A write a daemon was stopped in, between its request to Notion and the end of
its row: the next daemon finds the row `pending` from a process that is gone.
It closes it `unknown` as it starts, and a revert of it reads the page to tell
whether it landed rather than saying it did not.

The daemon is that of `daemon.py`; the stop is the row as a killed
process leaves it. Every id, name and value is invented.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from daemon import DS_MAIN, MAIN, NOW, P1, P4, Daemon, main_page, page_id
from fake_notion import FakeNotion
from test_append_body import stopped_revert
from test_write_update_window import MANY, OURS, crowd, owner, set_owner, update

from trove import sources
from trove.errors import SocketNotTaken
from trove.profiles import ProfileStore
from trove.sync import accounts, passes, relations
from trove.sync.write_socket import WriteServer
from trove.sync.writes import WriteService


@pytest.fixture
def started(short_dir: Path, fake: FakeNotion) -> Iterator[list[Daemon]]:
    """The daemons started on one database, the last one live; all closed after."""
    daemons: list[Daemon] = [Daemon(short_dir, fake)]
    yield daemons
    daemons[-1].close()


def _restart(daemons: list[Daemon], root: Path, fake: FakeNotion) -> Daemon:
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


def _uploaded(name: str) -> dict:
    return {"type": "file", "file": {"url": f"https://files.example.com/{name}.png?sig=1",
                                     "expiry_time": "2026-10-17T08:00:00.000Z"}}


def _row(d: Daemon, write_id: int) -> dict:
    return next(r for r in d.writes() if r["id"] == write_id)


def test_a_row_left_pending_by_a_stopped_daemon_is_unknown_once_the_next_starts(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    write_id = _stopped_after_patch(started[-1], 42)

    d = _restart(started, short_dir, fake)

    row = _row(d, write_id)
    assert (row["state"], row["reason"]) == ("unknown", "daemon_stopped"), row
    assert row["finished_at"] is not None

    again = _restart(started, short_dir, fake)

    assert _row(again, write_id) == row


def test_a_second_daemon_on_a_live_socket_leaves_the_rows_of_the_live_one_pending(
    started: list[Daemon], fake: FakeNotion
) -> None:
    """A second process on the same database is refused the socket: it closes no
    row, for the pending one may be a write the live daemon has under way."""
    d = started[-1]
    write_id = _stopped_after_patch(d, 42)  # pending: as a write under way stands
    store = ProfileStore(d.profiles_path, lambda: sources.names(d.conn, d.settings))

    with pytest.raises(SocketNotTaken):
        WriteServer(d.socket_path, WriteService(d.conn, d.client, d.settings, store,
                                                accounts=accounts.Accounts(None)))

    assert _row(d, write_id)["state"] == "pending"


def test_a_revert_of_a_stopped_write_that_landed_says_it_may_have(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    write_id = _stopped_after_patch(started[-1], 42)
    d = _restart(started, short_dir, fake)
    d.mark = len(fake.requests)

    answer = d.call(op="revert", profile="editor", write_id=write_id)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "did not land" not in answer["error"], answer
    assert "landed" in answer["error"] and "look at the page" in answer["error"], answer
    assert d.sent() == []
    assert fake.page(P1)["properties"]["Amount"]["number"] == 42
    assert _row(d, write_id)["state"] == "unknown"


def test_a_revert_of_a_stopped_write_that_did_not_land_so_far_says_so_and_closes_nothing(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    write_id = _stopped_after_patch(started[-1], 42)
    fake.page(P1)["properties"]["Amount"]["number"] = 1  # as before the write
    d = _restart(started, short_dir, fake)
    d.mark = len(fake.requests)

    answer = d.call(op="revert", profile="editor", write_id=write_id)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "did not land so far" in answer["error"], answer
    assert d.sent() == []
    row = _row(d, write_id)
    assert (row["state"], row["reason"]) == ("unknown", "daemon_stopped"), row


def test_a_revert_of_an_append_stopped_before_its_first_request_holds_back_no_revert(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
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


def _refused_revert(d: Daemon, write_id: int, profile: str = "editor") -> dict:
    answer = d.revert(write_id, profile)
    assert answer["ok"] is False, answer
    return answer


def _did_not_land(d: Daemon, write_id: int, answer: dict, *, sent: bool = True) -> None:
    """Refused as a write the page shows nothing of. Its request may land yet, so the row stays
    as it is, unless none was `sent`."""
    assert answer["code"] == "invalid_value", answer
    # The page as before says the write is not there now, not that it never landed: a
    # write undone since looks the same.
    so_far = " so far" if sent else ""
    assert f"write {write_id}: its daemon stopped in the middle of it" in answer["error"]
    assert f"holds what it held before it: it did not land{so_far}, or was undone since; " \
        "nothing to revert" in answer["error"], answer
    row = _row(d, write_id)
    assert (row["state"], row["reason"]) == (
        ("unknown", "daemon_stopped") if sent else ("failed", "not_landed")), row


def _may_have_landed(d: Daemon, write_id: int, answer: dict) -> None:
    assert answer["code"] == "invalid_value", answer
    assert "may have landed: its daemon stopped" in answer["error"], answer
    assert _row(d, write_id)["state"] == "unknown"


def test_a_stopped_trash_that_landed_is_told_by_the_trash_flag(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    """The trash leaves the properties as they were: only the flag tells it landed."""
    write_id = _stopped(started[-1], started[-1].call(op="trash_page", profile="wide",
                                                      page_id=P1))
    d = _restart(started, short_dir, fake)

    _may_have_landed(d, write_id, _refused_revert(d, write_id, "wide"))


def test_a_stopped_trash_that_did_not_land_says_so(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    write_id = _stopped(started[-1], started[-1].call(op="trash_page", profile="wide",
                                                      page_id=P1))
    fake.page(P1)["in_trash"] = False  # as before the trash
    d = _restart(started, short_dir, fake)

    _did_not_land(d, write_id, _refused_revert(d, write_id, "wide"))


def test_a_stopped_icon_that_landed_is_told_by_the_icon(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    """An icon leaves the properties as they were: only the icon tells it landed."""
    d = started[-1]
    write_id = _stopped(d, d.call(profile="editor", page_id=P1,
                                  expected_version=d.version(P1), icon="\U0001F98A"))
    d = _restart(started, short_dir, fake)

    _may_have_landed(d, write_id, _refused_revert(d, write_id))


def test_a_stopped_icon_over_a_custom_emoji_renamed_since_did_not_land(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    """A custom emoji is told by its id: renamed since, it is the icon from before still."""
    d = started[-1]
    emoji = "00000000-0000-4000-8000-0000e0000001"
    before = fake.custom_emoji(emoji, name="flower", url="https://example.com/a.png")
    fake.page(P1)["icon"] = before
    write_id = _stopped(d, d.call(profile="editor", page_id=P1,
                                  expected_version=d.version(P1), icon="\U0001F98A"))
    fake.page(P1)["icon"] = before
    fake.custom_emoji(emoji, name="bloom", url="https://example.com/b.png")
    d = _restart(started, short_dir, fake)

    _did_not_land(d, write_id, _refused_revert(d, write_id))


def test_a_stopped_write_over_an_uploaded_icon_is_not_said_to_have_missed(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    """It landed, and someone uploaded another icon since. The row keeps no link of the one
    before: that Notion hosts both does not tell that it is there still."""
    d = started[-1]
    fake.page(P1)["icon"] = _uploaded("a")
    write_id = _stopped(d, d.call(op="update_page_destructive", profile="editor", page_id=P1,
                                  expected_version=d.version(P1), icon="\U0001F98A"))
    fake.page(P1)["icon"] = _uploaded("b")
    d = _restart(started, short_dir, fake)

    answer = _refused_revert(d, write_id)

    assert answer["code"] == "invalid_value", answer
    assert "it may or may not have landed; look at the page" in answer["error"], answer
    row = _row(d, write_id)
    assert (row["state"], row["reason"]) == ("unknown", "daemon_stopped"), row


def test_a_write_stopped_before_it_kept_its_version_did_not_land(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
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

    _did_not_land(d, write_id, _refused_revert(d, write_id), sent=False)


def test_a_stopped_write_is_read_only_within_the_level_of_its_revert(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    write_id = _stopped_after_patch(started[-1], 42)
    d = _restart(started, short_dir, fake)
    d.mark = len(fake.requests)

    answer = _refused_revert(d, write_id, "bystander")

    assert answer["code"] == "forbidden", answer
    assert d.since_mark() == []
    assert _row(d, write_id)["state"] == "unknown"


def _stopped_long_list(d: Daemon, fake: FakeNotion, ids: list[str] = OURS) -> int:
    """A write of 30 relations to `ids`, which the page shows cut to the same 25."""
    crowd(d, fake)
    write_id = _stopped(d, update(d, P4, Owner=ids))
    assert owner(fake) == ids
    return write_id


@pytest.mark.parametrize("ids", [OURS, [*MANY[:28], page_id(200)]], ids=["longer", "shorter"])
def test_a_stopped_long_list_that_landed_is_told_by_the_whole_list(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, ids: list[str]
) -> None:
    """The page and its version are the same with either list."""
    write_id = _stopped_long_list(started[-1], fake, ids)
    d = _restart(started, short_dir, fake)

    for _ in range(2):
        _may_have_landed(d, write_id, _refused_revert(d, write_id))

    assert owner(fake) == ids


def test_a_stopped_long_list_that_did_not_land_says_so(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    write_id = _stopped_long_list(started[-1], fake)
    set_owner(fake, MANY)  # as before the write
    d = _restart(started, short_dir, fake)

    _did_not_land(d, write_id, _refused_revert(d, write_id))


def test_a_stopped_revert_of_a_long_list_that_landed_is_told_by_the_whole_list(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    d = started[-1]
    crowd(d, fake)
    ours = update(d, P4, Owner=OURS)
    write_id = _stopped(d, d.call(op="revert", profile="editor", write_id=ours["write_id"]))
    assert owner(fake) == MANY
    d = _restart(started, short_dir, fake)

    _may_have_landed(d, write_id, _refused_revert(d, write_id))


@pytest.mark.parametrize("landed", [True, False], ids=["landed", "not landed"])
@pytest.mark.parametrize("status", [500, 429])
def test_a_stopped_long_list_that_cannot_be_read_is_unknown_until_it_can(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, status: int, landed: bool
) -> None:
    write_id = _stopped_long_list(started[-1], fake)
    if not landed:
        set_owner(fake, MANY)
    d = _restart(started, short_dir, fake)
    before = _row(d, write_id)
    fake.fail(f"^/v1/pages/{P4}/properties/", status=status, times=99, method="GET")

    answer = _refused_revert(d, write_id)
    fake.clear_failures()

    assert answer["code"] == "outcome_unknown", answer
    assert "Owner" in answer["error"] and "did not land" not in answer["error"], answer
    assert _row(d, write_id) == before
    # The revert itself sent nothing: its own row is no write that may have landed.
    assert (d.writes()[-1]["op"], d.writes()[-1]["state"]) == ("revert", "failed")

    (_may_have_landed if landed else _did_not_land)(d, write_id, _refused_revert(d, write_id))


def test_a_stop_while_the_list_of_a_stopped_write_is_read_is_sync_down(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    """The daemon stops again: nothing is learnt of the write, nor said of it."""
    write_id = _stopped_long_list(started[-1], fake)
    d = _restart(started, short_dir, fake)
    before = _row(d, write_id)
    stop = threading.Event()
    d.client._stop = stop
    fake.fail(f"^/v1/pages/{P4}/properties/", status=500, times=1, method="GET", then=stop.set)

    answer = _refused_revert(d, write_id)
    stop.clear()

    assert answer["code"] == "sync_down", answer
    assert _row(d, write_id) == before


def _at_the_second_read_of_its_lists(monkeypatch: pytest.MonkeyPatch,
                                     then: Callable[[], object]) -> None:
    """`then` runs between the read that tells the version of the page and the one
    that tells the lists the write changed."""
    real, reads = relations.complete, []

    def complete(*args: Any, **kwargs: Any) -> Any:
        reads.append(args)
        if len(reads) == 2:
            then()
        return real(*args, **kwargs)

    monkeypatch.setattr(relations, "complete", complete)


def test_a_long_list_that_changes_while_a_stopped_write_is_looked_at_is_not_said_to_be_as_before(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id = _stopped_long_list(started[-1], fake)
    set_owner(fake, MANY)  # as before the write
    d = _restart(started, short_dir, fake)
    _at_the_second_read_of_its_lists(monkeypatch, lambda: set_owner(fake, OURS))

    _may_have_landed(d, write_id, _refused_revert(d, write_id))


def test_a_long_list_that_cannot_be_read_again_is_named_as_its_property_is(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id = _stopped_long_list(started[-1], fake)
    set_owner(fake, MANY)  # as before the write
    d = _restart(started, short_dir, fake)
    _at_the_second_read_of_its_lists(monkeypatch, lambda: fake.fail(
        f"^/v1/pages/{P4}/properties/", status=500, times=99, method="GET"))

    answer = _refused_revert(d, write_id)

    assert answer["code"] == "outcome_unknown", answer
    assert "Owner" in answer["error"] and "eown" not in answer["error"], answer
    assert _row(d, write_id)["state"] == "unknown"


def test_a_stopped_write_of_a_long_list_and_a_short_one_that_did_not_land_says_so(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    """The page shows the short one whole: it is not among those read past it."""
    d = started[-1]
    crowd(d, fake)
    write_id = _stopped(d, update(d, P4, Owner=OURS, Who=[page_id(300)]))
    set_owner(fake, MANY)  # as before the write
    fake.page(P4)["properties"]["Who"]["people"] = []
    d = _restart(started, short_dir, fake)

    _did_not_land(d, write_id, _refused_revert(d, write_id))


def test_a_stopped_long_list_of_people_that_landed_is_told_by_the_whole_list(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    """People come cut to 25 as relations do: the 31st is past what the page shows."""
    d = started[-1]
    people = [{"object": "user", "id": i} for i in MANY]
    page = main_page(4)
    page["properties"]["Who"]["people"] = people
    fake.cut_long_lists()
    fake.put_page(DS_MAIN, page)
    passes.full_pass(d.conn, d.client, d.settings, MAIN, NOW)
    write_id = _stopped(d, update(d, P4, Who=OURS))
    assert len(fake.page(P4)["properties"]["Who"]["people"]) == len(OURS)
    d = _restart(started, short_dir, fake)

    _may_have_landed(d, write_id, _refused_revert(d, write_id))


def test_a_stopped_write_over_more_relations_than_one_write_takes_is_told_too(
    started: list[Daemon], short_dir: Path, fake: FakeNotion
) -> None:
    """A page may hold more than a write puts back: that it did not land is known
    all the same."""
    held = [page_id(100 + i) for i in range(120)]
    d = started[-1]
    crowd(d, fake, held)
    write_id = _stopped(d, update(d, P4, Owner=OURS))
    set_owner(fake, held)  # as before the write
    d = _restart(started, short_dir, fake)

    _did_not_land(d, write_id, _refused_revert(d, write_id))
