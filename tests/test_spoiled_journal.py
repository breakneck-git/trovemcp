"""A row of the journal of writes that says nothing: what it held could not be read, and a
start of the daemon left `null` in its place (`Daemon.spoiled`).

Whatever goes by such a row is refused in words, with the way on by hand: nothing is sent, and
no file is put on a page twice. The calls go by the socket of the daemon, Notion is the fake
on 127.0.0.1. Every id, name and value is invented.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, NamedTuple

import pytest
import test_attach_file_property as in_property
import test_attach_file_property_repeat as in_property_repeat
import test_attach_file_repeat as in_body
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_attach_file import folder, sender  # noqa: F401 - fixtures
from test_body import block
from test_read_body import _put
from test_revert_append_put_back import _undone
from test_revert_attach_file import _off, _refused, _undo


class Place(NamedTuple):
    """Where an attach_file puts its file: the call, one that lost its answer, and what is
    there now."""

    put: Callable[..., tuple[dict[str, Any], bool]]
    lost: Callable[..., dict[str, Any]]
    held: Callable[[FakeNotion], list[Any]]


PLACES = {
    "body": Place(in_body._again, in_body._lost, lambda fake: list(fake.block_ids(P1))),
    "property": Place(in_property._put, in_property_repeat._lost,
                      lambda fake: list(in_property._files(fake))),
}
PLACE = pytest.mark.parametrize("place", PLACES.values(), ids=PLACES)


@PLACE
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_file_whose_row_says_nothing_is_not_taken_off(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place, dry_run: bool  # noqa: F811
) -> None:
    made, _ = place.put(daemon, sender)
    daemon.spoiled(made["write_id"])
    held = place.held(fake)

    said = _refused(daemon, _undo(daemon, made["write_id"], dry_run=dry_run), "invalid_value")

    assert f"write {made['write_id']} says nothing" in said and "by hand" in said
    assert "nothing was written" in said and len(held) == 1 and place.held(fake) == held


@PLACE
def test_a_file_whose_row_says_nothing_is_not_put_there_again(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place  # noqa: F811
) -> None:
    made, _ = place.put(daemon, sender)
    daemon.spoiled(made["write_id"])
    held = place.held(fake)

    answer, asked = place.put(daemon, sender)

    said = _refused(daemon, answer, "invalid_value")
    assert f"write {made['write_id']} says nothing" in said and "under another name" in said
    assert not asked and len(held) == 1 and place.held(fake) == held
    # As it says.
    assert place.put(daemon, sender, name="third.pdf")[0]["created"] is True


@PLACE
@pytest.mark.parametrize("landed", [True, False])
def test_a_file_that_may_be_there_by_a_row_that_says_nothing_is_not_put_there(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place, landed: bool  # noqa: F811
) -> None:
    row = place.lost(daemon, fake, sender, landed=landed)
    daemon.spoiled(row["id"])
    held = place.held(fake)

    answer, asked = place.put(daemon, sender)

    said = _refused(daemon, answer, "outcome_unknown")
    assert f"write {row['id']} says nothing" in said and "under another name" in said
    assert answer["write_id"] == row["id"] and not asked and place.held(fake) == held
    assert len(held) == landed


@PLACE
def test_the_file_of_a_write_that_may_have_landed_and_says_nothing_is_taken_off_by_hand(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place  # noqa: F811
) -> None:
    """The same call made again would tell nothing either."""
    row = place.lost(daemon, fake, sender, landed=True)
    daemon.spoiled(row["id"])

    said = _refused(daemon, _undo(daemon, row["id"]), "invalid_value")

    assert "by hand" in said and "attach_file the same file" not in said
    assert len(place.held(fake)) == 1


@PLACE
def test_a_file_may_be_that_of_another_write_that_says_nothing(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place  # noqa: F811
) -> None:
    """Both answers lost; the one there may be of either."""
    other = place.lost(daemon, fake, sender, landed=False, name="other.pdf")
    ours = place.lost(daemon, fake, sender, landed=True)
    daemon.spoiled(other["id"])
    held = place.held(fake)

    answer, asked = place.put(daemon, sender)

    said = _refused(daemon, answer, "outcome_unknown")
    assert f"write {other['id']}" in said and answer["write_id"] == ours["id"]
    assert not asked and place.held(fake) == held


def test_a_file_goes_though_the_row_of_the_revert_before_says_nothing(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = in_property._put(daemon, sender)
    fake.fail(in_property.TO_PAGE, 503, times=1, method="PATCH", applied=False)
    fake.fail(in_property.TO_PAGE, 503, times=99, method="GET", after=1)
    assert _undo(daemon, made["write_id"])["code"] == "outcome_unknown"
    fake.clear_failures()
    daemon.spoiled(daemon.writes()[-1]["id"])

    answer = _undo(daemon, made["write_id"])

    assert answer["ok"] is True and in_property._files(fake) == [], answer


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_row_of_blocks_is_not_put_back_by_a_body_before_that_is_lost(
    daemon: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    _done, undone, ids = _undone(daemon, fake, [block("paragraph", "one")], "end")
    daemon.spoiled(undone["write_id"], "before_json")
    daemon.mark = len(fake.requests)

    answer = daemon.revert(undone["write_id"], dry_run=dry_run)

    said = _refused(daemon, answer, "invalid_value")
    assert f"write {undone['write_id']}" in said and "page history" in said
    assert "'before' of write" not in said and fake.block_ids(P1) == ids


def test_a_body_replaced_is_not_brought_back_by_a_body_before_that_is_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "one")])
    made = daemon.call(op="replace_body", profile="editor", page_id=P1, markdown="two\n",
                       expected_body_version=daemon.read_ok()["body_version"])
    daemon.spoiled(made["write_id"], "before_json")
    daemon.mark = len(fake.requests)

    said = _refused(daemon, daemon.revert(made["write_id"]), "invalid_value")

    assert "page history" in said and "'before' of write" not in said


def test_a_file_whose_row_says_what_it_made_goes(
    daemon: Daemon, sender: Any  # noqa: F811
) -> None:
    """Beside a row that says nothing, of another file on the page."""
    other, _ = in_body._again(daemon, sender, name="other.pdf")
    made, _ = in_body._again(daemon, sender)
    daemon.spoiled(other["write_id"])

    _off(daemon, _undo(daemon, made["write_id"]), made)
