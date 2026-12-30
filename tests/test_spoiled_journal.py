"""A row of the journal of writes that says nothing: what it held could not be read, and a
start of the daemon left `null` in its place (`Daemon.spoiled`).

Whatever goes by such a row is refused in words, with the way on by hand: nothing is sent, and
no file is put on a page twice. The calls go by the socket of the daemon, Notion is the fake
on 127.0.0.1. Every id, name and value is invented.
"""

from __future__ import annotations

import json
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
from test_revert_replace_in_parts import _replaced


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
@pytest.mark.parametrize("spoiled", ["null", '{"name": "o'])
def test_a_file_may_be_that_of_another_write_that_says_nothing(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place, spoiled: str  # noqa: F811
) -> None:
    """Both answers lost; the one there may be of either."""
    other = place.lost(daemon, fake, sender, landed=False, name="other.pdf")
    ours = place.lost(daemon, fake, sender, landed=True)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (spoiled, other["id"]))
    held = place.held(fake)

    answer, asked = place.put(daemon, sender)

    said = _refused(daemon, answer, "outcome_unknown")
    assert f"write {other['id']}" in said and answer["write_id"] == ours["id"]
    assert not asked and place.held(fake) == held


@PLACE
def test_a_file_is_not_that_of_another_write_that_did_not_send_it(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place  # noqa: F811
) -> None:
    """Of the same name, but its row keeps no upload: its request to the page never went."""
    other = place.lost(daemon, fake, sender, landed=False, name="other.pdf")
    ours = place.lost(daemon, fake, sender, landed=True)
    kept = json.loads(ours["after_json"])
    del kept["upload_id"]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(kept), other["id"]))

    answer, asked = place.put(daemon, sender)

    assert answer["ok"] is True and answer["write_id"] == ours["id"], answer
    assert not asked and len(place.held(fake)) == 1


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


TO_BODY = f"^/v1/blocks/{P1}/children$"


def _written(daemon: Daemon, fake: FakeNotion, op: str, *before: str, **asked: Any) -> int:
    """A write of a body of the paragraphs `before`, done: its id."""
    _put(fake, P1, [block("paragraph", text) for text in before])
    made = daemon.call(op=op, profile="editor", page_id=P1, markdown="new\n",
                       expected_body_version=daemon.read_ok()["body_version"], **asked)
    assert made["ok"] is True, made
    return made["write_id"]


def _old_append(daemon: Daemon, fake: FakeNotion, *before: str, **asked: Any) -> int:
    """An append journaled before the ids of its blocks were kept."""
    write_id = _written(daemon, fake, "append_body", *before, **asked)
    kept = json.loads(daemon.writes()[-1]["after_json"])
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?", (
            json.dumps({k: v for k, v in kept.items() if k not in ("made", "made_whole")}),
            write_id))
    return write_id


def _reverted_unread(daemon: Daemon, fake: FakeNotion) -> int:
    """A replace whose revert wrote the body before and could not read it back."""
    write_id = _replaced(daemon, fake, old=3, new=2)[0]
    fake.fail(TO_BODY, 503, 99, method="GET", after=1)
    assert daemon.revert(write_id)["code"] == "partial_write"
    fake.clear_failures()
    return write_id


def _reverted_in_part(daemon: Daemon, fake: FakeNotion) -> int:
    """A replace whose revert wrote a part of the body before, at a version that is known."""
    write_id = _replaced(daemon, fake, old=102, new=1)[0]
    fake.fail(TO_BODY, 400, 1, method="PATCH", after=1)
    assert daemon.revert(write_id)["code"] == "partial_write"
    fake.clear_failures()
    return write_id


def _of_a_block(daemon: Daemon, fake: FakeNotion) -> int:
    _put(fake, P1, [block("paragraph", "one"), block("paragraph", "two")])
    return _written_block(daemon, fake.block_ids(P1)[0])


def _written_block(daemon: Daemon, block_id: str) -> int:
    made = daemon.call(op="update_block", profile="editor", page_id=P1, block_id=block_id,
                       markdown="new", expected_body_version=daemon.read_ok()["body_version"])
    assert made["ok"] is True, made
    return made["write_id"]


def _of_a_template(daemon: Daemon, fake: FakeNotion) -> int:
    """The row an apply_template_destructive leaves."""
    write_id = _written(daemon, fake, "replace_body", "one")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET op = 'apply_template_destructive' WHERE id = ?",
                            (write_id,))
    return write_id


def _of_fields(daemon: Daemon, _fake: FakeNotion) -> int:
    made = daemon.call(op="update_page", profile="editor", page_id=P1, icon="🐳",
                       expected_version=daemon.version(P1))
    assert made["ok"] is True, made
    return made["write_id"]


def _partly(daemon: Daemon, fake: FakeNotion) -> int:
    """A replace that failed part way, the body it left not read."""
    write_id = _replaced(daemon, fake, old=3, new=2)[0]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'failed', reason = 'notion_error', "
                            "version_after = NULL WHERE id = ?", (write_id,))
    return write_id


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("spoiled", ["null", '"one\\n', '"half \\ud83d"', "[" * 200_000],
                         ids=["emptied", "cut short", "half a character", "too deep"])
@pytest.mark.parametrize("wrote", [
    lambda d, f: _written(d, f, "replace_body", "one"),
    lambda d, f: _old_append(d, f, "one"),
    _reverted_unread, _reverted_in_part, _of_a_block, _of_a_template, _of_fields, _partly,
], ids=["a replace", "an old append", "its revert not read back", "its revert in part",
        "a block", "a template", "the fields", "a replace in part"])
def test_a_refusal_does_not_send_to_a_before_that_is_lost(
    daemon: Daemon, fake: FakeNotion, wrote: Callable[..., int], spoiled: str, dry_run: bool
) -> None:
    write_id = wrote(daemon, fake)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?", (spoiled, write_id))
    daemon.mark = len(fake.requests)

    said = _refused(daemon, daemon.revert(write_id, dry_run=dry_run), "invalid_value")

    assert "page history in Notion" in said, said
    assert not any(way in said for way in (
        "in 'before'", "before_json", "`before`", "list_writes", "markdown must be")), said


def test_a_body_before_that_is_lost_is_said_whoever_edited_the_page_since(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """It is lost at any version: no `version_conflict`, which sends to read and call again."""
    write_id = _written(daemon, fake, "replace_body", "one")
    daemon.spoiled(write_id, "before_json")
    fake._children[P1].append(block("paragraph", "a person's"))
    daemon.mark = len(fake.requests)

    said = _refused(daemon, daemon.revert(write_id), "invalid_value")

    assert "is lost" in said and "page history in Notion" in said


def test_the_part_of_a_body_left_by_a_revert_is_told_where_the_body_before_is_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id = _reverted_in_part(daemon, fake)
    daemon.spoiled(write_id, "before_json")

    said = daemon.revert(write_id)["error"]

    assert f"write {write_id + 1}, a revert of write {write_id} broken off, left a part" in said


def test_an_edit_beside_a_part_of_a_body_before_that_is_lost_sends_to_the_page_history(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The blocks before an old append stand, so its revert needs no body before; the revert
    that found them otherwise wrote a part of it."""
    write_id = _old_append(daemon, fake, *(f"old {n}" for n in range(102)), position="start")
    with daemon.conn:  # as an append that says how many blocks it found
        daemon.conn.execute("UPDATE writes SET after_json = json_set(after_json, '$.of_old', 102)"
                            " WHERE id = ?", (write_id,))
    fake.fail(TO_BODY, 400, 1, method="PATCH", after=1)
    assert daemon.revert(write_id)["code"] == "partial_write"
    fake.clear_failures()
    daemon.spoiled(write_id, "before_json")
    fake._children[P1].append(block("paragraph", "a person's"))
    daemon.mark = len(fake.requests)

    said = _refused(daemon, daemon.revert(write_id), "version_conflict")

    assert "left a part" in said and "page history in Notion" in said
    assert "in 'before'" not in said


def test_a_revert_that_needs_no_body_before_goes_though_it_is_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Of an empty body nothing was sent to the trash: only what was written goes there."""
    write_id = _written(daemon, fake, "replace_body")
    daemon.spoiled(write_id, "before_json")

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and fake.block_ids(P1) == [], answer


@PLACE
@pytest.mark.parametrize("spoiled", ['{"name": "q', "[" * 200_000, '{"name": "\\ud83d"}', "[]", "5"],
                         ids=["cut short", "too deep", "half a character", "a list", "a number"])
@pytest.mark.parametrize("landed", [None, True, False], ids=["done", "landed", "lost"])
def test_a_file_whose_row_cannot_be_read_is_as_of_a_row_that_says_nothing(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place, landed: bool | None,  # noqa: F811
    spoiled: str
) -> None:
    """No start looks into it: it names neither a person nor a link."""
    write_id = place.put(daemon, sender)[0]["write_id"] if landed is None \
        else place.lost(daemon, fake, sender, landed=landed)["id"]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?", (spoiled, write_id))
    held = place.held(fake)

    again, asked = place.put(daemon, sender)
    said = _refused(daemon, again, "invalid_value" if landed is None else "outcome_unknown")
    assert f"write {write_id} says nothing" in said and not asked, said
    said = _refused(daemon, _undo(daemon, write_id), "invalid_value")
    assert f"write {write_id} says nothing" in said and "by hand" in said, said
    assert place.held(fake) == held
    # Another file goes there all the same.
    assert place.put(daemon, sender, name="third.pdf")[0]["created"] is True


def test_a_file_whose_row_says_what_it_made_goes(
    daemon: Daemon, sender: Any  # noqa: F811
) -> None:
    """Beside a row that says nothing, of another file on the page."""
    other, _ = in_body._again(daemon, sender, name="other.pdf")
    made, _ = in_body._again(daemon, sender)
    daemon.spoiled(other["write_id"])

    _off(daemon, _undo(daemon, made["write_id"]), made)
