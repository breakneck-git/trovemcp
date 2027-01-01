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
from test_revert_lands_late import LATE, _first_lost
from test_revert_replace_in_parts import _replaced

from trove.sync.write_journal import trim_past_keep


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
@pytest.mark.parametrize("spoiled", [
    "null", '{"name": "o', '{"past_writes_keep_days": "2100-01-01T00:00:00.000Z"}'])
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
    """Of the same name, but its row says that its request to the page never went."""
    other = place.lost(daemon, fake, sender, landed=False, name="other.pdf")
    ours = place.lost(daemon, fake, sender, landed=True)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(_unsent(ours)), other["id"]))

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


def _reverted_unread(daemon: Daemon, fake: FakeNotion, times: int = 99) -> int:
    """A replace whose revert wrote the body before and could not read it back, for as many
    `times` of asking; at 3 it is read for the version it left."""
    write_id = _replaced(daemon, fake, old=3, new=2)[0]
    fake.fail(TO_BODY, 503, times, method="GET", after=1)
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
    return _failed_part_way(daemon, _replaced(daemon, fake, old=3, new=2)[0])


def _failed_part_way(daemon: Daemon, write_id: int) -> int:
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'failed', reason = 'notion_error', "
                            "version_after = NULL WHERE id = ?", (write_id,))
    return write_id


def test_an_append_in_part_is_taken_out_by_its_blocks_though_the_body_before_is_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its row names what it made: no body before is needed, by hand either."""
    write_id = _failed_part_way(daemon, _written(daemon, fake, "append_body", "one"))
    daemon.spoiled(write_id, "before_json")

    said = daemon.revert(write_id)["error"]

    assert "delete_blocks" in said and "is lost" not in said, said


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("spoiled", ["null", '"one\\n', '"half \\ud83d"', "[" * 200_000],
                         ids=["emptied", "cut short", "half a character", "too deep"])
@pytest.mark.parametrize("wrote", [
    lambda d, f: _written(d, f, "replace_body", "one"),
    lambda d, f: _old_append(d, f, "one"),
    _reverted_in_part, _of_a_block, _of_a_template, _of_fields, _partly,
], ids=["a replace", "an old append", "its revert in part", "a block", "a template",
        "the fields", "a replace in part"])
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


def _sends_to_no_row(said: str) -> None:
    assert "page history in Notion" in said, said
    assert not any(way in said for way in ("in 'before'", "`before`", "list_writes")), said


@LATE
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_replace_that_lost_an_answer_and_its_body_before_is_not_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: bool, dry_run: bool
) -> None:
    write_id = _first_lost(daemon, fake, monkeypatch, late)[0]
    daemon.spoiled(write_id, "before_json")
    daemon.mark = len(fake.requests)

    said = _refused(daemon, daemon.revert(write_id, dry_run=dry_run), "invalid_value")

    assert "is lost" in said, said
    _sends_to_no_row(said)
    assert daemon.sent() == []


def test_a_block_whose_text_is_lost_and_the_body_after_not_known_is_not_reverted(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The text is lost at any version: that is said first."""
    write_id = _of_a_block(daemon, fake)
    daemon.spoiled(write_id, "before_json")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET version_after = 'unknown' WHERE id = ?",
                            (write_id,))
    daemon.mark = len(fake.requests)

    said = _refused(daemon, daemon.revert(write_id), "invalid_value")

    assert "is lost" in said, said
    _sends_to_no_row(said)


def test_an_edit_since_a_write_whose_body_before_is_lost_and_after_was_not_read(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id = _of_a_block(daemon, fake)
    daemon.spoiled(write_id, "before_json")
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET version_after = 'unknown', "
            "after_json = json_set(after_json, '$.left_as', ?) WHERE id = ?",
            ("0" * 64, write_id))
    fake._children[P1].append(block("paragraph", "a person's"))

    _sends_to_no_row(daemon.revert(write_id)["error"])


def test_a_body_before_that_stands_already_needs_no_text(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The revert before wrote it back whole and only its read failed: `left_as` tells it."""
    write_id = _reverted_unread(daemon, fake)
    (before,) = (json.loads(r["before_json"]) for r in daemon.writes() if r["id"] == write_id)
    daemon.spoiled(write_id, "before_json")

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["written"] == 0, answer
    assert daemon.read_ok()["markdown"] == before


def test_an_edit_since_a_revert_not_read_back_of_a_write_whose_body_before_is_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id = _reverted_unread(daemon, fake)
    daemon.spoiled(write_id, "before_json")
    fake._children[P1].append(block("paragraph", "a person's"))
    daemon.mark = len(fake.requests)

    _sends_to_no_row(_refused(daemon, daemon.revert(write_id), "version_conflict"))


def test_the_text_of_a_block_that_is_lost_is_named_as_that(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id = _of_a_block(daemon, fake)
    daemon.spoiled(write_id, "before_json")

    said = daemon.revert(write_id)["error"]

    assert f"the text of the block before write {write_id} is lost" in said, said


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


@pytest.mark.parametrize("dry_run", [False, True])
def test_the_blocks_before_a_copy_are_not_told_by_a_row_whose_before_is_lost(
    daemon: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    """The revert broken off wrote all of the body before; which blocks stood before that copy
    its own row said."""
    write_id = _reverted_unread(daemon, fake, times=3)
    daemon.spoiled(write_id, "before_json")
    assert f"in 'before' of write {write_id + 1}" in daemon.revert(write_id, dry_run=True)["error"]
    daemon.spoiled(write_id + 1, "before_json")
    daemon.mark = len(fake.requests)

    said = _refused(daemon, daemon.revert(write_id, dry_run=dry_run), "invalid_value")

    assert "page history in Notion" in said and "'before' of write" not in said, said
    # The copy is whole all the same.
    assert "left all of that body at the end of the page" in said and "a part" not in said, said


def test_a_copy_written_to_an_empty_page_is_told_by_the_row_that_says_it_was_empty(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id = _replaced(daemon, fake, old=3, new=0)[0]
    # The body it finds is empty, and is listed twice.
    fake.fail(TO_BODY, 503, 3, method="GET", after=2)
    assert daemon.revert(write_id)["code"] == "partial_write"
    fake.clear_failures()
    assert json.loads(daemon.writes()[-1]["before_json"]) == ""
    daemon.spoiled(write_id, "before_json")

    said = daemon.revert(write_id)["error"]

    assert f"in 'before' of write {write_id + 1}" in said, said


@pytest.mark.parametrize(("wrote", "spoiled"), [
    (_reverted_in_part, False), (lambda d, f: _old_append(d, f, "one"), True),
], ids=["kept", "lost and not needed"])
def test_an_edit_since_is_told_with_no_word_of_a_body_before_that_is_lost(
    daemon: Daemon, fake: FakeNotion, wrote: Callable[..., int], spoiled: bool
) -> None:
    write_id = wrote(daemon, fake)
    if spoiled:
        daemon.spoiled(write_id, "before_json")
    fake._children[P1].append(block("paragraph", "a person's"))
    daemon.mark = len(fake.requests)

    said = _refused(daemon, daemon.revert(write_id), "version_conflict")

    assert "is lost" not in said, said


def test_an_edit_beside_a_part_of_a_body_before_that_is_lost_sends_to_the_page_history(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The blocks before an old append stand, so its revert needs no body before; the revert
    that found them otherwise wrote a part of it. Refused as with no edit: none brings it back."""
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

    said = _refused(daemon, daemon.revert(write_id), "invalid_value")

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


@PLACE
@pytest.mark.parametrize("spoiled", ["null", '{"name": "q'])
def test_a_file_whose_row_could_not_be_read_is_not_put_there_past_the_keep_of_the_journal(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place, spoiled: str  # noqa: F811
) -> None:
    """The trim leaves in it only when it came: that names no file either."""
    write_id = place.put(daemon, sender)[0]["write_id"]
    _trimmed(daemon, write_id, spoiled)
    held = place.held(fake)

    again, asked = place.put(daemon, sender)

    said = _refused(daemon, again, "invalid_value")
    assert f"write {write_id} says nothing" in said and "under another name" in said
    assert not asked and len(held) == 1 and place.held(fake) == held


@pytest.mark.parametrize("spoiled", ["null", '{"name": "q'])
def test_a_file_that_may_be_there_is_not_put_there_past_the_keep_of_the_journal(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    spoiled: str
) -> None:
    """It came to the page, the journal could not be told, and its row could not be read."""
    write_id = in_body._put_and_not_kept(daemon, sender, monkeypatch)["id"]
    _trimmed(daemon, write_id, spoiled)

    again, asked = in_body._again(daemon, sender)

    said = _refused(daemon, again, "outcome_unknown")
    assert f"write {write_id} says nothing" in said and "under another name" in said
    assert not asked and len(fake.block_ids(P1)) == 1


def _trimmed(daemon: Daemon, write_id: int, spoiled: str) -> None:
    """The row of the write, `spoiled`, as the keep of the journal leaves it."""
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?", (spoiled, write_id))
    assert trim_past_keep(daemon.conn, "2100-01-01T00:00:00.000Z", "2100-01-01T00:00:00.000Z") == 1


def _unsent(row: dict[str, Any]) -> dict[str, Any]:
    """What the row held before its request went."""
    kept = json.loads(row["after_json"])
    return {**{k: v for k, v in kept.items() if k != "upload_id"}, "unsent": True}


@PLACE
@pytest.mark.parametrize("held", [
    lambda row: None, lambda row: json.dumps(_unsent(row)),
], ids=["nothing", "unsent"])
def test_a_file_whose_row_says_that_it_never_went_is_put_there(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place,  # noqa: F811
    held: Callable[[dict[str, Any]], str | None]
) -> None:
    """A row that holds nothing yet was not spoiled: no request was made of it."""
    row = place.lost(daemon, fake, sender, landed=False)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (held(row), row["id"]))

    answer, asked = place.put(daemon, sender)

    assert (answer.get("created"), asked) == (True, True), answer
    assert answer["write_id"] != row["id"] and len(place.held(fake)) == 1


@PLACE
def test_a_file_whose_write_is_done_is_there_though_its_row_names_no_upload(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place  # noqa: F811
) -> None:
    made, _ = place.put(daemon, sender)
    row = daemon.writes()[-1]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = json_remove(after_json, '$.upload_id') "
                            "WHERE id = ?", (row["id"],))

    answer, asked = place.put(daemon, sender)

    assert (answer.get("created"), answer.get("write_id")) == (False, made["write_id"]), answer
    assert not asked and len(place.held(fake)) == 1


def test_a_file_is_not_that_of_another_write_whose_outcome_is_known(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The block of a write that is done is known: the one looked for is not of it."""
    other, _ = in_body._again(daemon, sender, name="other.pdf")
    ours = in_body._lost(daemon, fake, sender, landed=True)

    answer, asked = in_body._again(daemon, sender)

    assert answer["ok"] is True and answer["write_id"] == ours["id"], answer
    assert not asked and answer["block_id"] != other["block_id"]
    assert len(fake.block_ids(P1)) == 2


def test_a_file_whose_row_says_what_it_made_goes(
    daemon: Daemon, sender: Any  # noqa: F811
) -> None:
    """Beside a row that says nothing, of another file on the page."""
    other, _ = in_body._again(daemon, sender, name="other.pdf")
    made, _ = in_body._again(daemon, sender)
    daemon.spoiled(other["write_id"])

    _off(daemon, _undo(daemon, made["write_id"]), made)
