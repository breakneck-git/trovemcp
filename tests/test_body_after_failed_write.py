"""The body read after a write of it that failed part way, or whose outcome is not
known: its version is the write's own only where the body is the one the part that
landed left. An edit made in Notion before that read is not taken for the write's:
`version_after` is `unknown` and a `revert` sends nothing. With no edit the version is
known and the revert goes through. Profile `editor` holds `write` on `example_db`.
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_body import block, text
from test_body_after_write import NESTED, _before_the_read_after, _link, _text
from test_read_body import _put

LONG = "\n\n".join(f"p{n}" for n in range(150))  # two requests
DEEP = "- a\n  - b\n    - c\n      - d\n        - e\n\n"  # deeper than one request
EDIT = _text(text("EDITED"))
WHERE = ["written", "beside", "added"]


def _call(daemon: Daemon, op: str, **extra: object) -> dict:
    return daemon.call(op=op, page_id=P1, profile="editor",
                       expected_body_version=daemon.read_ok()["body_version"], **extra)


def _edit(fake: FakeNotion, where: str) -> None:
    """Someone's edit of a body whose first block was there before the write, the
    second written by it: of one of them, or a block more."""
    blocks = fake._children[P1]
    if where == "added":
        blocks.append(block("paragraph", "EDITED"))
    else:
        EDIT(blocks[1 if where == "written" else 0])


def _assert_left_alone(daemon: Daemon, fake: FakeNotion, answer: dict) -> dict:
    """The write is partly written at no known version, and its revert refused, with
    nothing sent: the edit stands. Gives the refusal."""
    assert answer["code"] == "partial_write", answer
    row = daemon.writes()[-1]
    assert (row["state"], row["version_after"]) == ("failed", "unknown"), row
    fake.clear_failures()
    held = daemon.read_ok()
    assert "EDITED" in held["markdown"]
    daemon.mark = len(fake.requests)

    back = daemon.revert(answer["write_id"])

    assert back["ok"] is False and back["code"] == "invalid_value", back
    assert daemon.sent() == []
    assert daemon.read_ok() == held
    return back


# -- an edit made before the body after is read ------------------------------------


@pytest.mark.parametrize("where", WHERE)
def test_an_append_failed_part_way_does_not_take_an_edit_for_its_own(
    daemon: Daemon, fake: FakeNotion, where: str
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    fake.fail(f"/v1/blocks/{P1}/children$", 400, 1, method="PATCH", after=1)
    _before_the_read_after(fake, lambda: _edit(fake, where))

    answer = _call_after_mark(daemon, fake, "append_body", markdown=LONG)

    _assert_left_alone(daemon, fake, answer)


def _call_after_mark(daemon: Daemon, fake: FakeNotion, op: str, **extra: object) -> dict:
    """`op` at the version of the body read with the failures scripted set aside: the
    read the test makes is not one of those they count."""
    held, fake._failures = fake._failures, []
    version = daemon.read_ok()["body_version"]
    fake._failures = held
    return daemon.call(op=op, page_id=P1, profile="editor", expected_body_version=version,
                       **extra)


@pytest.mark.parametrize("where", WHERE)
@pytest.mark.parametrize("fails", ["an append", "a trash", "the look before a repeat"])
def test_a_replace_failed_part_way_does_not_take_an_edit_for_its_own(
    daemon: Daemon, fake: FakeNotion, fails: str, where: str
) -> None:
    old = [block("paragraph", "o0"), block("paragraph", "o1")]
    _put(fake, P1, old[1:] if fails == "an append" else old)
    if fails == "the look before a repeat":
        fake.fail(f"/v1/blocks/{old[1]['id']}$", 429, 1, method="DELETE", retry_after="1")
        # The look reads the body, 500 to the last; the read after it does not.
        fake.fail(rf"^/v1/blocks/{P1}/children", 500, 1, method="GET", after=1,
                  then=lambda: _edit(fake, where))
        fake.fail(rf"^/v1/blocks/{P1}/children", 500, 2, method="GET", after=1)
    else:
        if fails == "an append":
            fake.fail(f"/v1/blocks/{P1}/children$", 400, 1, method="PATCH", after=1)
        else:
            fake.fail(f"/v1/blocks/{old[1]['id']}$", 400, 1, method="DELETE")
        _before_the_read_after(fake, lambda: _edit(fake, where))

    answer = _call_after_mark(daemon, fake, "replace_body",
                              markdown=LONG if fails == "an append" else "new")

    _assert_left_alone(daemon, fake, answer)


def _lost_trash(daemon: Daemon, fake: FakeNotion, landed: bool) -> int:
    """An append of three blocks after one, the first trash of its revert to have no
    outcome known: its answer lost and the block not read. Gives the append's id."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _call(daemon, "append_body", markdown="x\n\ny\n\nz")
    first = fake.block_ids(P1)[1]
    fake.fail(rf"^/v1/blocks/{first}$", 502, 1, method="DELETE", applied=landed)
    fake.fail(rf"^/v1/blocks/{first}$", 500, 3, method="GET")
    return done["write_id"]


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize("where", ["the append's", "added"])
def test_the_revert_of_an_append_with_no_outcome_known_does_not_take_an_edit_for_its_own(
    daemon: Daemon, fake: FakeNotion, where: str, landed: bool
) -> None:
    write_id = _lost_trash(daemon, fake, landed)
    _before_the_read_after(fake, lambda: EDIT(fake._children[P1][-1])
                           if where == "the append's" else _edit(fake, "added"))

    first = daemon.revert(write_id)

    assert first["code"] == "outcome_unknown", first
    row = daemon.writes()[-1]
    assert (row["state"], row["version_after"]) == ("unknown", "unknown"), row
    held = daemon.read_ok()
    daemon.mark = len(fake.requests)
    again = daemon.revert(write_id)
    assert again["ok"] is False and again["code"] == "version_conflict", again
    assert daemon.sent() == []
    assert daemon.read_ok() == held and "EDITED" in held["markdown"]


@pytest.mark.parametrize("landed", [True, False])
def test_the_revert_of_an_append_goes_on_after_a_trash_with_no_outcome_known(
    daemon: Daemon, fake: FakeNotion, landed: bool
) -> None:
    write_id = _lost_trash(daemon, fake, landed)

    first = daemon.revert(write_id)

    assert first["code"] == "outcome_unknown", first
    assert daemon.writes()[-1]["version_after"] == "unknown"
    again = daemon.revert(write_id)
    assert again["ok"] is True, again
    assert daemon.read_ok()["markdown"] == "kept\n"


# -- no edit: the version is the body's, and the revert goes through ----------------


# Each write with the requests of its appends, the first of them sent whole.
@pytest.mark.parametrize(("markdown", "fails"), [
    (LONG, 2),
    *((DEEP + LONG, n) for n in (2, 3)),
    *((NESTED + "\n\n" + LONG, n) for n in (2, 3)),
    *((DEEP * 2, n) for n in (2, 3)),
    (DEEP + LONG, "children"), (NESTED + "\n\n" + LONG, "children"), (DEEP * 2, "children"),
], ids=["long-2", "deep long-2", "deep long-3", "nested long-2", "nested long-3", "deep-2",
        "deep-3", "deep long-children", "nested long-children", "deep-children"])
@pytest.mark.parametrize(("op", "position"), [
    ("append_body", "end"), ("append_body", "start"), ("append_body", "after"),
    ("replace_body", None),
])
def test_the_body_a_write_failed_part_way_left_is_known_and_reverted(
    daemon: Daemon, fake: FakeNotion, op: str, position: str | None, markdown: str,
    fails: int | str
) -> None:
    held = [block("paragraph", "o0"), block("paragraph", "o1")]
    _put(fake, P1, held)
    before = daemon.read_ok()
    extra: dict[str, Any] = {} if position is None else {
        "position": {"after_block": held[0]["id"]} if position == "after" else position}
    if fails == "children":  # the ids of the blocks to append under are not read
        ours = "|".join([P1, *(b["id"] for b in held)])
        fake.fail(rf"^/v1/blocks/(?!{ours})[^/]+/children", 500, 3, method="GET")
    else:
        fake.fail(r"/children$", 400, 1, method="PATCH", after=int(fails) - 1)

    answer = daemon.call(op=op, page_id=P1, profile="editor", markdown=markdown,
                         expected_body_version=before["body_version"], **extra)

    assert answer["code"] == "partial_write", answer
    fake.clear_failures()
    assert daemon.writes()[-1]["version_after"] == daemon.read_ok()["body_version"]
    back = daemon.revert(answer["write_id"])
    assert back["ok"] is True, back
    while back.get("left"):
        back = daemon.revert(answer["write_id"])
        assert back["ok"] is True, back
    assert daemon.read_ok()["markdown"] == before["markdown"]


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_the_blocks_an_answer_did_not_name_are_known_to_have_landed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    real = daemon.client.append_block_children

    def one_short(*args: Any, **kwargs: Any) -> dict:
        answer = real(*args, **kwargs)
        return {**answer, "results": answer["results"][1:]}

    monkeypatch.setattr(daemon.client, "append_block_children", one_short)
    answer = _call(daemon, op, markdown="a\n\nb")
    monkeypatch.undo()

    assert answer["code"] == "partial_write", answer
    assert daemon.read_ok()["markdown"] == "old\n\na\n\nb\n"
    assert daemon.writes()[-1]["version_after"] == daemon.read_ok()["body_version"]
    back = daemon.revert(answer["write_id"])
    if op == "append_body":  # which blocks it made is not known
        assert back["code"] == "invalid_value" and "by hand" in back["error"], back
        assert fake.deletes() == []
    else:
        assert back["ok"] is True, back
        assert daemon.read_ok()["markdown"] == "old\n"


@pytest.mark.parametrize(("held", "known"), [
    ("https://example.com/", True), ("https://example.org/", False)])
def test_the_form_notion_keeps_an_address_in_is_no_edit_of_a_write_that_failed(
    daemon: Daemon, fake: FakeNotion, held: str, known: bool
) -> None:
    old = [block("paragraph", "o0"), block("paragraph", "o1")]
    _put(fake, P1, old)
    fake.fail(f"/v1/blocks/{old[1]['id']}$", 400, 1, method="DELETE")
    _before_the_read_after(fake, lambda: _link(held)(fake._children[P1][-1]))

    answer = _call_after_mark(daemon, fake, "replace_body", markdown="[link](https://example.com)")

    assert answer["code"] == "partial_write", answer
    assert daemon.writes()[-1]["version_after"] == (
        daemon.read_ok()["body_version"] if known else "unknown")


# -- delete_blocks that took the last children of a block ---------------------------


@pytest.mark.parametrize("says", [True, False], ids=["still has_children", "no has_children"])
@pytest.mark.parametrize("kind", ["bulleted_list_item", "paragraph"])
@pytest.mark.parametrize("edited", [False, True])
def test_a_delete_of_the_last_children_that_failed_after_them(
    daemon: Daemon, fake: FakeNotion, kind: str, says: bool, edited: bool
) -> None:
    """Whether Notion then says the parent has children is not known: neither is an
    edit."""
    child = block("paragraph", "child")
    parent, beside, last = (block(kind, "parent", children=[child]),
                            block("paragraph", "beside"), block("paragraph", "last"))
    _put(fake, P1, [parent, beside, last])

    def then() -> None:
        fake._children[P1][0]["has_children"] = says
        if edited:
            EDIT(fake._children[P1][1])

    fake.fail(f"/v1/blocks/{last['id']}$", 400, 1, method="DELETE", then=then)
    before = daemon.read_ok()["markdown"]
    answer = _call(daemon, "delete_blocks", block_ids=[child["id"], last["id"]])

    if edited:
        _assert_left_alone(daemon, fake, answer)
        return
    assert answer["code"] == "partial_write", answer
    assert daemon.writes()[-1]["version_after"] == daemon.read_ok()["body_version"]
    _before_the_read_after(fake, lambda: fake._children[P1][0].update(has_children=True))
    back = daemon.revert(answer["write_id"])
    assert back["ok"] is True, back
    assert daemon.read_ok()["markdown"] == before


# -- what the refused revert says to do ----------------------------------------------


def test_the_refused_revert_of_a_replace_says_to_carry_the_edit_over(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    fake.fail(f"/v1/blocks/{P1}/children$", 400, 1, method="PATCH", after=1)
    _before_the_read_after(fake, lambda: _edit(fake, "added"))

    failed = _call_after_mark(daemon, fake, "replace_body", markdown=LONG)
    back = _assert_left_alone(daemon, fake, failed)

    assert _carried_over(failed["write_id"]) in back["error"], back



def _carried_over(write_id: int) -> str:
    return (f"read_body, then replace_body with 'before' of write {write_id} (tool list_writes), "
            "any edit of the body carried over into it")


UNEDITED = "those nobody edited since, themselves or a block inside them, of the blocks "
MADE = f'read_body with_ids, then delete_blocks {UNEDITED}"made" in the row\'s `after` names'
BY_HAND = f"read_body and remove by hand {UNEDITED}it wrote"


@pytest.mark.parametrize(("kept", "said"), [
    ({}, MADE),
    # Which blocks it made is not known whole, or may name those beside them.
    ({"made_whole": False}, BY_HAND),
    ({"made_whole": None}, BY_HAND),
    # A row of before the ids were kept.
    ({"made": None, "made_whole": None}, None),
])
def test_the_refused_revert_of_an_append_says_which_blocks_to_delete(
    daemon: Daemon, fake: FakeNotion, kept: dict, said: str | None
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    fake.fail(f"/v1/blocks/{P1}/children$", 400, 1, method="PATCH", after=1)
    _before_the_read_after(fake, lambda: _edit(fake, "written"))
    answer = _call_after_mark(daemon, fake, "append_body", markdown=LONG)
    row = daemon.writes()[-1]
    after = {k: v for k, v in {**json.loads(row["after_json"]), **kept}.items() if v is not None}
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(after), row["id"]))

    back = _assert_left_alone(daemon, fake, answer)

    assert (said or _carried_over(answer["write_id"])) in back["error"], back
    if not kept:
        assert "before_json" not in back["error"], back
        # The step it names can be taken, and the edit stands.
        made = after["made"][1:]
        for at in range(0, len(made), 33):
            done = _call(daemon, "delete_blocks", block_ids=made[at:at + 33])
            assert done["ok"] is True and not done["left"], done
        assert daemon.read_ok()["markdown"] == "old\n\nEDITED\n"


@pytest.mark.parametrize("told", ["whole", "in part"])
def test_a_block_someone_put_inside_one_of_an_append_stays_by_the_way_the_refusal_names(
    daemon: Daemon, fake: FakeNotion, told: str
) -> None:
    """The block of the append it is in reads as it was written, and would take it along."""
    _put(fake, P1, [block("paragraph", "old")])
    fake.fail(f"/v1/blocks/{P1}/children$", 400, 1, method="PATCH", after=1)

    def inside() -> None:
        holds = fake._children[P1][1]
        holds["has_children"] = True
        fake.put_children(holds["id"], [block("paragraph", "EDITED")])

    _before_the_read_after(fake, inside)
    answer = _call_after_mark(daemon, fake, "append_body", markdown=LONG)
    row = daemon.writes()[-1]
    after = json.loads(row["after_json"])
    if told == "in part":
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                                (json.dumps({**after, "made_whole": False}), row["id"]))

    back = _assert_left_alone(daemon, fake, answer)

    assert (MADE if told == "whole" else BY_HAND) in back["error"], back
    gone = [i for i in after["made"] if not fake._children.get(i)]
    assert len(gone) == len(after["made"]) - 1
    for at in range(0, len(gone), 33):
        done = _call(daemon, "delete_blocks", block_ids=gone[at:at + 33])
        assert done["ok"] is True and not done["left"], done
    now = daemon.read_ok()["markdown"]
    assert now.startswith("old\n\np0\n") and now.count("EDITED") == 1 and "p1" not in now, now


def test_a_delete_and_its_revert_whose_body_after_was_edited_each_say_how_to_undo_them(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The delete, by the page history: which block it trashed is known. Its revert, by a
    delete again: the blocks are back, and the page history has nothing to give."""
    child = block("paragraph", "child")
    _put(fake, P1, [block("bulleted_list_item", "parent", children=[child]),
                    block("paragraph", "beside")])
    done = _call(daemon, "delete_blocks", block_ids=[child["id"]])
    assert done["ok"] is True, done
    _before_the_read_after(fake, lambda: _edit(fake, "added"))
    back = daemon.revert(done["write_id"])
    assert back["ok"] is True and "warning" in back, back

    again = daemon.revert(back["write_id"])

    assert again["code"] == "invalid_value", again
    assert again["error"].endswith("to trash them again, delete_blocks them"), again

    _before_the_read_after(fake, lambda: _edit(fake, "added"))
    last = _call_after_mark(daemon, fake, "delete_blocks", block_ids=[child["id"]])
    assert last["ok"] is True and "warning" in last, last
    held, daemon.mark = daemon.read_ok(), len(fake.requests)

    refused = daemon.revert(last["write_id"])

    assert refused["code"] == "version_conflict", refused
    assert f"the body write {last['write_id']} left is not known: it could not be read then, or " \
        "was not as the write leaves it" in refused["error"], refused
    assert "nothing was written; read_body, then see that none of them stands on another page now" \
        in refused["error"], refused
    assert refused["error"].endswith("then bring back from the page history in Notion what is "
                                     f"left of the delete: {child['id']}"), refused
    assert daemon.sent() == [] and daemon.read_ok() == held
