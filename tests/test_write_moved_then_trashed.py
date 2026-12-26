"""A block a write sent to the trash, or was to, that a person moved to another place and
trashed there: a revert does not bring it back where it is now, a page the profile may hold
nothing of, or under another block of this one.

Every id and text is invented.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_body import block
from test_delete_blocks import _delete, _restores
from test_write_killed_body import _five, _killed, _nested, _sent
from test_write_stopped import _row, started  # noqa: F401 - a fixture

ANOTHER_PAGE = "00000000-0000-4000-8000-0000000000aa"
PLACES = pytest.mark.parametrize("place", ["another page", "another block"])


def _moved(fake: FakeNotion, block_id: str, to: str, *, trashed: bool = True) -> None:
    """A person takes the block out of the trash where it is there, moves it under `to` and,
    `trashed`, deletes it there."""
    if block_id in fake._trashed_blocks:
        fake._update_block(block_id, {"in_trash": False})
    under = next(blocks for blocks in fake._children.values()
                 if any(b["id"] == block_id for b in blocks))
    moved = next(b for b in under if b["id"] == block_id)
    under.remove(moved)
    fake._children.setdefault(to, []).append(moved)
    if trashed:
        fake._trash_block(block_id)


@PLACES
def test_a_delete_killed_does_not_bring_back_a_block_trashed_in_another_place(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, place: str  # noqa: F811
) -> None:
    ids = _nested(fake)
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 2, False,
                          op="delete_blocks", block_ids=[ids["d"], ids["c"]])
    _moved(fake, ids["c"], ANOTHER_PAGE if place == "another page" else ids["t"])
    d.mark = len(fake.requests)

    answer = d.revert(write_id, profile="wide")

    assert answer["code"] == "invalid_value" and "is unknown" in answer["error"], answer
    assert f"block {ids['c']} went to the trash from another place" in answer["error"], answer
    assert _sent(d) == [] and _row(d, write_id)["state"] == "unknown"


@pytest.mark.parametrize("dry_run", [False, True])
@PLACES
def test_a_delete_done_does_not_bring_back_a_block_trashed_in_another_place(
    daemon: Daemon, fake: FakeNotion, place: str, dry_run: bool
) -> None:
    ids = _nested(fake)
    write_id = _delete(daemon, [ids["c"], ids["d"]])["write_id"]
    _moved(fake, ids["d"], ANOTHER_PAGE if place == "another page" else ids["t"])

    answer = daemon.call(op="revert", profile="editor", write_id=write_id, dry_run=dry_run)

    assert answer["code"] == "version_conflict", answer
    assert f"block {ids['d']} went to the trash from another place" in answer["error"], answer
    assert "page history" in answer["error"], answer
    assert _restores(fake) == []  # nor `c`, which is in the trash where it went


def test_a_delete_done_does_not_bring_back_a_block_that_stands_on_another_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ids = _nested(fake)
    write_id = _delete(daemon, [ids["c"], ids["d"]])["write_id"]
    _moved(fake, ids["d"], ANOTHER_PAGE, trashed=False)

    answer = daemon.call(op="revert", profile="editor", write_id=write_id)

    assert answer["code"] == "version_conflict", answer
    assert f"block {ids['d']} is neither in the body nor in the trash" in answer["error"], answer
    assert _restores(fake) == []


def test_the_revert_of_a_replace_leaves_a_block_trashed_on_another_page_there(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The blocks before a replace come back as new ones: none is taken out of the trash."""
    ids = [b["id"] for b in _five(fake)]
    before = daemon.read_ok()
    done = daemon.call(op="replace_body", profile="wide", page_id=P1, markdown="new\n",
                       expected_body_version=before["body_version"])
    _moved(fake, ids[4], ANOTHER_PAGE)

    answer = daemon.call(op="revert", profile="wide", write_id=done["write_id"])

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == before["markdown"]
    assert _restores(fake) == [] and fake._children[ANOTHER_PAGE] == []


def test_the_revert_of_an_update_does_not_write_to_a_block_trashed_on_another_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """One like it stands in its place: the body reads as the update left it."""
    ids = [b["id"] for b in _five(fake)]
    done = daemon.call(op="update_block", profile="wide", page_id=P1, block_id=ids[4],
                       markdown="new", expected_body_version=daemon.read_ok()["body_version"])
    left = daemon.read_ok()["body_version"]
    fake._trash_block(ids[4])
    _moved(fake, ids[4], ANOTHER_PAGE)
    fake._children[P1].append(block("paragraph", "new"))
    assert daemon.read_ok()["body_version"] == left
    sent = len(fake.block_updates())

    answer = daemon.call(op="revert", profile="wide", write_id=done["write_id"])

    assert answer["code"] == "invalid_value" and ids[4] in answer["error"], answer
    assert len(fake.block_updates()) == sent
    assert fake._children[ANOTHER_PAGE] == []
