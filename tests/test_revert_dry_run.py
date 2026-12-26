"""The `dry_run` of the revert of each write of a page: it writes nothing.

The writes are those of `test_write_place_repeat`, with the two it has not. The revert of an
`attach_file` is tried in tests of its own. Every id, name and value is invented.
"""

from __future__ import annotations

import pytest
from daemon import P2, Daemon
from fake_notion import FakeNotion
from test_write_move import move_daemon  # noqa: F401 - fixtures
from test_write_place_repeat import (
    Case,
    Send,
    _append,
    _create,
    _delete,
    _holds,
    _replace,
    _restore,
    _trash,
    _update,
)

from trove.sync import writes_admin
from trove.sync.page_revert import REVERSE


def _restore_trashed(c: Case) -> dict:
    assert _trash(c)["ok"]
    return _restore(c)


def _values(c: Case) -> dict:
    return c.call("update_page", expected_version=c.daemon.version(P2),
                  properties={"Done": True})


def _move(c: Case) -> dict:
    return c.call("move_page", parent={"collection": "other_db"})


FIRST: dict[str, Send] = {
    "update_page": _values, "trash_page": _trash, "restore_page": _restore_trashed,
    "create_page": _create, "append_body": _append, "replace_body": _replace,
    "update_block": _update, "delete_blocks": _delete, "move_page": _move,
}


def test_each_write_of_a_page_that_has_a_revert_is_tried() -> None:
    assert {*FIRST, "attach_file"} == set(REVERSE) - set(writes_admin.REVERSE)


@pytest.mark.parametrize("op", FIRST)
def test_a_dry_run_of_a_revert_writes_nothing_and_the_revert_goes_after_it(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    case = Case(daemon, fake, "mover")
    made = FIRST[op](case)
    assert made["ok"] is True, made

    def holds() -> object:
        return _holds(fake, case.page_id), fake.page(case.page_id)["parent"]

    before, stored = holds(), daemon.row(case.page_id)
    daemon.mark = len(fake.requests)

    dry = daemon.revert(made["write_id"], "mover", dry_run=True)

    assert dry["ok"] is True and dry["dry_run"] is True, dry
    assert daemon.sent() == []
    assert holds() == before and daemon.row(case.page_id) == stored
    *_, wrote, tried = daemon.writes()
    assert (tried["op"], tried["state"]) == ("revert", "dry_run")
    assert (wrote["op"], wrote["reverted_by"]) == (op, None)

    answer = daemon.revert(made["write_id"], "mover")

    assert answer["ok"] is True and "dry_run" not in answer, answer
    assert daemon.sent() != [] and holds() != before
