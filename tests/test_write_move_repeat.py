"""A move, its revert or a new page that waits to be sent again after a 429.

A move looks again at the page, at the place it leaves and at the place it goes to; a
new page under a page, at that page; one in a collection has no place in Notion to
look at. Each by the check made before the first request.

The pages are those of `test_write_outside`. Every id, name and value is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass

import pytest
from daemon import DS_MAIN, DS_OTHER, P2, Daemon
from fake_notion import FakeNotion
from test_write_create import create as create_row
from test_write_outside import (
    CHILD,
    ROOT,
    STRAY,
    WORKSPACE,
    _id,
    created,
    outside_daemon,  # noqa: F401
)
from test_write_place_repeat import WHY, _assert_failed, _going_on, _reads, _wait_out
from test_write_trash_window import break_reads

from trove.sync import page_create
from trove.write_base import (
    Refused,
)

LINK = _id(100)  # ROOT > LINK
PAGE = _id(101)  # ROOT > LINK > PAGE
PROFILE = "area"
PROFILE_TEXT = f"""
[profiles.area]
write = ["example_db", "page:{ROOT}"]
admin = ["example_db", "other_db", "page:{ROOT}"]
"""


def under(page_id: str) -> dict:
    return {"type": "page_id", "page_id": page_id}


def row_of(ds_id: str) -> dict:
    return {"type": "data_source_id", "data_source_id": ds_id}


@dataclass(frozen=True)
class Move:
    """A move: the page, where it stands, where it goes, and the pages read by the
    look before it is sent again."""

    page_id: str
    was: dict
    to: dict
    look: list[str]
    revert: bool = False

    @property
    def target(self) -> str:
        """The page it goes under."""
        return str(self.to["page_id"])


MOVES = {
    "a row to a collection": Move(P2, row_of(DS_MAIN), row_of(DS_OTHER), [P2]),
    "a row under a page": Move(P2, row_of(DS_MAIN), under(CHILD), [P2, CHILD, P2]),
    "a page to a collection": Move(PAGE, under(LINK), row_of(DS_OTHER), [PAGE, LINK, PAGE]),
    "a page under a page":
        Move(PAGE, under(LINK), under(CHILD), [PAGE, LINK, PAGE, CHILD, PAGE]),
    "revert: a row to a collection":
        Move(P2, row_of(DS_OTHER), row_of(DS_MAIN), [P2], revert=True),
    "revert: a row under a page":
        Move(P2, under(CHILD), row_of(DS_MAIN), [P2, CHILD, P2], revert=True),
    "revert: a page to a collection":
        Move(PAGE, row_of(DS_OTHER), under(LINK), [PAGE, LINK, PAGE], revert=True),
    "revert: a page under a page":
        Move(PAGE, under(CHILD), under(LINK), [PAGE, CHILD, PAGE, LINK, PAGE], revert=True),
}
UNDER_A_PAGE = [what for what, move in MOVES.items() if move.to["type"] == "page_id"]
Send = Callable[[], dict]


def _move(d: Daemon, page_id: str, to: dict) -> dict:
    parent = ({"page_id": to["page_id"]} if to["type"] == "page_id" else
              {"collection": {DS_MAIN: "example_db", DS_OTHER: "other_db"}[to["data_source_id"]]})
    return d.call(op="move_page", profile=PROFILE, page_id=page_id, parent=parent)


def _ready(d: Daemon, fake: FakeNotion, what: str) -> tuple[Move, Send]:
    """The page where the move finds it, and the move to send."""
    d.profiles_path.write_text(PROFILE_TEXT)
    move = MOVES[what]
    write_id = None
    if move.revert:
        # It went from `to` to `was`; its revert takes it back.
        first = _move(d, move.page_id, move.was)
        assert first["ok"], first
        write_id = first["write_id"]
    d.mark = len(fake.requests)

    def send() -> dict:
        if write_id is None:
            return _move(d, move.page_id, move.to)
        return d.call(op="revert", profile=PROFILE, write_id=write_id)

    return move, send


def _gets(d: Daemon, fake: FakeNotion) -> list[str]:
    return [p.rpartition("/")[2] for m, p, _b, _h in d.requests() if m == "GET"]


def _look(d: Daemon, fake: FakeNotion) -> list[str]:
    """What was read between the first request that writes and the second."""
    asked = [(m, p.rpartition("/")[2]) for m, p, _b, _h in d.requests()]
    first, second = [i for i, (m, p) in enumerate(asked) if m != "GET" and p != "query"]
    return [p for _m, p in asked[first + 1:second]]


# -- a move and its revert ---------------------------------------------------------


@pytest.mark.parametrize("what", MOVES)
def test_a_page_moved_to_a_place_not_held_is_not_moved_at_the_repeat(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    move, send = _ready(daemon, fake, what)
    _wait_out(fake, "POST", lambda: fake.set_parent(move.page_id, under(STRAY)))

    answer = send()

    _assert_failed(daemon, answer, "forbidden")
    assert len(daemon.sent()) == 1
    assert fake.page(move.page_id)["parent"] == under(STRAY)


@pytest.mark.parametrize("what", MOVES)
def test_a_page_moved_to_another_place_held_is_not_moved_at_the_repeat(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """Its row names the parent the move was to take it from."""
    move, send = _ready(daemon, fake, what)
    _wait_out(fake, "POST", lambda: fake.set_parent(move.page_id, under(ROOT)))

    answer = send()

    _assert_failed(daemon, answer, "version_conflict")
    assert f"under page_id {ROOT}" in answer["error"]
    assert len(daemon.sent()) == 1
    assert fake.page(move.page_id)["parent"] == under(ROOT)
    before = json.loads(daemon.writes()[-1]["before_json"])["parent"]
    assert {before["type"]: before[before["type"]]}.items() <= move.was.items()


@pytest.mark.parametrize("what", UNDER_A_PAGE)
def test_a_page_is_not_moved_at_the_repeat_under_one_that_left_the_area(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    move, send = _ready(daemon, fake, what)
    was = fake.page(move.page_id)["parent"]
    _wait_out(fake, "POST", lambda: fake.set_parent(move.target, WORKSPACE))

    answer = send()

    _assert_failed(daemon, answer, "forbidden")
    assert f"no admin on page {move.target}" in answer["error"]
    assert len(daemon.sent()) == 1
    assert fake.page(move.page_id)["parent"] == was


@pytest.mark.parametrize("why, code", WHY)
@pytest.mark.parametrize("read", ["page", "target"])
@pytest.mark.parametrize("what", UNDER_A_PAGE)
def test_a_look_that_cannot_be_taken_before_a_move_is_sent_again_ends_it_failed(
    daemon: Daemon, fake: FakeNotion, what: str, read: str, why: str, code: str
) -> None:
    move, send = _ready(daemon, fake, what)
    was = fake.page(move.page_id)["parent"]
    broken = move.page_id if read == "page" else move.target
    _wait_out(fake, "POST", lambda: break_reads(daemon, fake, f"^/v1/pages/{broken}$", why))

    answer = send()
    _going_on(daemon, fake)

    _assert_failed(daemon, answer, code)
    assert len(daemon.sent()) == 1
    assert fake.page(move.page_id)["parent"] == was


@pytest.mark.parametrize("what", MOVES)
def test_a_page_not_moved_is_moved_after_one_look(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    move, send = _ready(daemon, fake, what)
    _wait_out(fake, "POST")

    answer = send()

    assert answer["ok"] is True, answer
    assert daemon.writes()[-1]["state"] == "done"
    assert fake.page(move.page_id)["parent"] == move.to
    assert _look(daemon, fake) == move.look


@pytest.mark.parametrize("what", MOVES)
def test_a_move_that_does_not_wait_takes_no_second_look(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    move, send = _ready(daemon, fake, what)

    answer = send()

    assert answer["ok"] is True, answer
    # The first look, in whatever order, the page read once it is moved, and the
    # schema of a collection it went into, which Notion may have added to.
    entered = [move.to["data_source_id"]] if move.to["type"] == "data_source_id" else []
    assert sorted(_gets(daemon, fake)) == sorted([*move.look, move.page_id, *entered])


def test_a_revert_of_a_move_checks_the_rights_where_the_page_is_first(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Moved before the first request: answered as at a repeat, but `refused`."""
    _what, send = _ready(daemon, fake, "revert: a row to a collection")
    fake.set_parent(P2, under(STRAY))

    answer = send()

    assert answer.get("code") == "forbidden", answer
    last = daemon.writes()[-1]
    assert (last["state"], last["reason"]) == ("refused", "forbidden")
    assert daemon.sent() == []


# -- a new page --------------------------------------------------------------------


def _create(d: Daemon) -> dict:
    return d.call(op="create_page", profile="root", parent={"page_id": CHILD},
                  properties={"title": "New"})


def _made_under(fake: FakeNotion, page_id: str) -> int:
    return sum(page["parent"] == under(page_id) for page in fake._pages.values())


def test_a_page_is_not_made_at_the_repeat_under_one_that_left_the_area(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _wait_out(fake, "POST", lambda: fake.set_parent(CHILD, WORKSPACE))

    answer = _create(daemon)

    _assert_failed(daemon, answer, "forbidden")
    assert f"it is not under page:{ROOT}" in answer["error"]
    assert len(created(daemon)) == 1 and _made_under(fake, CHILD) == 0


@pytest.mark.parametrize("why, code", WHY)
def test_a_look_that_cannot_be_taken_before_a_page_is_made_ends_it_failed(
    daemon: Daemon, fake: FakeNotion, why: str, code: str
) -> None:
    _wait_out(fake, "POST", lambda: break_reads(daemon, fake, f"^/v1/pages/{CHILD}$", why))

    answer = _create(daemon)
    _going_on(daemon, fake)

    _assert_failed(daemon, answer, code)
    assert len(created(daemon)) == 1 and _made_under(fake, CHILD) == 0


@pytest.mark.parametrize("waits", [True, False], ids=["429", "no 429"])
def test_a_page_is_made_once_under_one_still_in_the_area(
    daemon: Daemon, fake: FakeNotion, waits: bool
) -> None:
    if waits:
        _wait_out(fake, "POST")

    answer = _create(daemon)

    assert answer["ok"] is True, answer
    assert _made_under(fake, CHILD) == 1
    assert _reads(daemon, fake, CHILD) == 1 + waits


def test_a_row_is_made_after_a_429_with_nothing_more_asked(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _wait_out(fake, "POST")

    answer = create_row(daemon, properties={"Name": "One"}, idempotency_key="k-1")

    assert answer["ok"] is True and answer["created"] is True, answer
    asked = daemon.since_mark()
    assert asked[:2] == [("POST", "/v1/pages")] * 2
    assert len(created(daemon)) == 2


def test_the_key_of_a_page_not_made_at_the_repeat_is_free(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key goes with a collection, whose look asks Notion nothing and, with the
    profile read once a call, finds what the first did: it is made to refuse here."""
    def refuse(*_args: object) -> None:
        raise Refused("forbidden", "no longer held")

    def ask() -> dict:
        return create_row(daemon, properties={"Name": "One"}, idempotency_key="k-1")

    with monkeypatch.context() as meanwhile:
        _wait_out(fake, "POST", lambda: meanwhile.setattr(page_create, "allow", refuse))
        stopped = ask()
    _assert_failed(daemon, stopped, "forbidden")

    answer = ask()

    assert answer["ok"] is True and answer["created"] is True, answer
    assert daemon.writes()[-1]["idempotency_key"] == "k-1"
    assert len(created(daemon)) == 2  # the one rate limited, the one made
