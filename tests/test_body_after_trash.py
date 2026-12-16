"""The body read after a `delete_blocks` that trashed the last children of a block, and
after the `revert` of a `delete_blocks`: its version is given only where the body is the
one the write left. An edit made in Notion before that read is in no `body_version`: a
`replace_body` written at it would take the edit away unseen. Profile `editor` holds
`write` on `example_db`. Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fake_notion import FakeNotion
from test_body import block, text
from test_body_after_write import WARNING, _before_the_read_after, _text
from test_delete_blocks_own_content import _read, _sent
from test_read_body import _put
from test_server_write import CALLER, _config, _session
from test_write_daemon import P1, Daemon

EDIT = _text(text("EDITED"))
# The revert of a delete_blocks has no revert of its own to speak of.
ITS_REVERTS = WARNING.removesuffix(" revert does not undo this write.")


def _delete(daemon: Daemon, fake: FakeNotion, *gone: dict,
            then: Callable[[], object] | None = None) -> dict:
    """`then`: what happens before the body after it is read."""
    version = _read(daemon)["body_version"]
    if then is not None:
        _before_the_read_after(fake, then)
    return daemon.call(op="delete_blocks", page_id=P1, profile="editor",
                       block_ids=[b["id"] for b in gone], expected_body_version=version)


def _revert(daemon: Daemon, write_id: int) -> dict:
    return daemon.call(op="revert", profile="editor", write_id=write_id)


def _family(fake: FakeNotion, kind: str) -> tuple[dict, dict]:
    """A body of a block with one child, and a block beside it. Gives the two ids'
    blocks: the parent, the child."""
    child = block("paragraph", "child")
    parent = block(kind, "parent", children=[child])
    _put(fake, P1, [parent, block("paragraph", "beside")])
    return parent, child


def _top(fake: FakeNotion, at: int) -> dict:
    return fake._children[P1][at]


def _assert_own(daemon: Daemon, answer: dict) -> None:
    assert answer["ok"] is True and "warning" not in answer, answer
    assert answer["body_version"] == _read(daemon)["body_version"]
    assert daemon.writes()[-1]["version_after"] == answer["body_version"]


def _assert_edited(daemon: Daemon, answer: dict, warning: str) -> None:
    assert answer["ok"] is True and answer["body_version"] is None, answer
    assert answer["warning"] == warning
    row = daemon.writes()[-1]
    assert (row["state"], row["version_after"]) == ("done", "unknown"), row
    assert "EDITED" in _read(daemon)["markdown"]


# -- delete_blocks that takes the last children of a block ---------------------------


KINDS = pytest.mark.parametrize("kind", ["bulleted_list_item", "paragraph"])
SAYS = pytest.mark.parametrize("says", [True, False],
                               ids=["still has_children", "no has_children"])


@SAYS
@KINDS
def test_the_body_a_delete_of_the_last_children_left_is_known_and_so_is_its_reverts(
    daemon: Daemon, fake: FakeNotion, kind: str, says: bool
) -> None:
    """Whether Notion says a block emptied so has children is not known: neither way is
    an edit, nor is that it says so again once they are back."""
    _parent, child = _family(fake, kind)
    before = _read(daemon)["markdown"]

    answer = _delete(daemon, fake, child,
                     then=lambda: _top(fake, 0).update(has_children=says))

    _assert_own(daemon, answer)
    assert answer["revertible"] is True
    _before_the_read_after(fake, lambda: _top(fake, 0).update(has_children=True))
    back = _revert(daemon, answer["write_id"])
    _assert_own(daemon, back)
    assert _read(daemon)["markdown"] == before


@SAYS
@KINDS
@pytest.mark.parametrize("where", ["beside", "the parent", "added"])
def test_an_edit_made_before_the_body_after_a_delete_is_read_is_in_no_version(
    daemon: Daemon, fake: FakeNotion, where: str, kind: str, says: bool
) -> None:
    _parent, child = _family(fake, kind)

    def then() -> None:
        _top(fake, 0)["has_children"] = says
        if where == "added":
            fake._children[P1].append(block("paragraph", "EDITED"))
        else:
            EDIT(_top(fake, 1 if where == "beside" else 0))

    answer = _delete(daemon, fake, child, then=then)

    _assert_edited(daemon, answer, WARNING)
    assert answer["revertible"] is False  # as the warning says
    held = _read(daemon)
    daemon.mark = len(fake.requests)
    back = _revert(daemon, answer["write_id"])
    assert back["ok"] is False and back["code"] == "version_conflict", back
    assert _sent(daemon) == []
    assert _read(daemon) == held


# -- the revert of a delete_blocks -----------------------------------------------------


def _deleted(daemon: Daemon, fake: FakeNotion) -> tuple[list[dict], dict]:
    """A body of four blocks, the last two in the trash."""
    blocks = [block("paragraph", f"p{n}") for n in range(4)]
    _put(fake, P1, blocks)
    done = _delete(daemon, fake, *blocks[2:])
    assert done["ok"] is True and done["revertible"] is True, done
    return blocks, done


@pytest.mark.parametrize("where", ["beside", "added", "a block back gone"])
def test_an_edit_made_before_the_body_after_the_revert_of_a_delete_is_read(
    daemon: Daemon, fake: FakeNotion, where: str
) -> None:
    _blocks, done = _deleted(daemon, fake)

    def then() -> None:
        if where == "added":
            fake._children[P1].append(block("paragraph", "EDITED"))
        elif where == "beside":
            EDIT(_top(fake, 0))
        else:
            fake._children[P1].pop()

    _before_the_read_after(fake, then)
    answer = _revert(daemon, done["write_id"])

    assert answer["ok"] is True and answer["body_version"] is None, answer
    assert answer["warning"] == ITS_REVERTS
    assert daemon.writes()[-1]["version_after"] == "unknown"


def test_the_revert_of_a_delete_whose_body_after_is_not_read_has_no_warning(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _blocks, done = _deleted(daemon, fake)
    fake.fail(rf"^/v1/blocks/{P1}/children", 404, 1, method="GET", after=1)

    answer = _revert(daemon, done["write_id"])

    assert answer["ok"] is True and answer["body_version"] is None, answer
    assert "warning" not in answer


# -- a replace_body at the version of the answer -----------------------------------------


@pytest.mark.parametrize("write", ["delete_blocks", "revert"])
def test_a_replace_at_the_version_of_the_answer_does_not_take_the_edit_away(
    daemon: Daemon, fake: FakeNotion, write: str
) -> None:
    if write == "delete_blocks":
        _parent, child = _family(fake, "bulleted_list_item")
        answer = _delete(daemon, fake, child, then=lambda: EDIT(_top(fake, 1)))
    else:
        _blocks, done = _deleted(daemon, fake)
        _before_the_read_after(fake, lambda: EDIT(_top(fake, 0)))
        answer = _revert(daemon, done["write_id"])
    assert answer["ok"] is True, answer

    daemon.call(op="replace_body", page_id=P1, profile="editor", markdown="new",
                expected_body_version=answer["body_version"])

    assert "EDITED" in _read(daemon)["markdown"]


# -- the descriptions ---------------------------------------------------------------------


def test_the_description_of_delete_blocks_says_when_there_is_no_version(daemon: Daemon) -> None:
    async def body(s):
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="editor", TROVE_CALLER=CALLER)

    said = tools["delete_blocks"].description or ""
    assert "'body_version' is null" in said and "'warning'" in said
