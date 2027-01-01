"""Blocks inside a copy of a synced block are listed in the body of the page that
holds the copy, but live on the page of the original: update_block and
delete_blocks refuse them, and say where to write them. The copy itself is a
block of its page; an original and what is in it are written as any other block.
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
from typing import Any

from daemon import O21, P1, Daemon
from fake_notion import FakeNotion
from test_body import block, other
from test_read_body import _put

ORIGINAL = "00000000-0000-4000-8000-00000000abcd"


def _copy(original: str = ORIGINAL) -> dict[str, Any]:
    copy = other("synced_block", {"synced_from": {"type": "block_id", "block_id": original}})
    copy["has_children"] = True
    return copy


def _original_on_o21() -> dict[str, Any]:
    """The original synced block on O21 and the one block in it, which a copy lists."""
    inside = block("paragraph", "inside the original")
    original = {**other("synced_block", {"synced_from": None}), "id": ORIGINAL,
                "has_children": True, "children": [inside]}
    return original


def _setup(fake: FakeNotion, *, nested: bool = False,
           copy: dict[str, Any] | None = None) -> tuple[dict, dict]:
    """O21 holds the original; P1 holds a copy of it (in a toggle when `nested`).
    The block inside, and the copy."""
    original = _original_on_o21()
    inside = original["children"][0]
    _put(fake, O21, [original])
    copy = copy if copy is not None else _copy()
    copy["children"] = [inside]
    top = block("toggle", "around", children=[copy]) if nested else copy
    _put(fake, P1, [block("paragraph", "mine"), top])
    return inside, copy


def _version(daemon: Daemon, page_id: str = P1) -> str:
    answer = daemon.call(op="read_body", page_id=page_id, with_ids=True)
    assert answer["ok"] is True, answer
    return str(answer["body_version"])


def _update(daemon: Daemon, block_id: str) -> dict:
    return daemon.call(op="update_block", page_id=P1, block_id=block_id, markdown="new",
                       profile="editor", expected_body_version=_version(daemon))


def _delete(daemon: Daemon, block_ids: list[str]) -> dict:
    return daemon.call(op="delete_blocks", page_id=P1, block_ids=block_ids,
                       profile="editor", expected_body_version=_version(daemon))


def _refused_for_the_copy(answer: dict, inside: dict, copy: dict) -> None:
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    for named in (inside["id"], copy["id"], ORIGINAL):
        assert named in answer["error"], answer


# -- refused ---------------------------------------------------------------------


def test_update_block_refuses_a_block_inside_a_copy(daemon: Daemon, fake: FakeNotion) -> None:
    inside, copy = _setup(fake)
    answer = _update(daemon, inside["id"])
    _refused_for_the_copy(answer, inside, copy)
    assert fake.block_updates() == []


def test_delete_blocks_refuses_a_block_inside_a_copy(daemon: Daemon, fake: FakeNotion) -> None:
    inside, copy = _setup(fake)
    answer = _delete(daemon, [inside["id"]])
    _refused_for_the_copy(answer, inside, copy)
    assert fake.deletes() == []


def test_a_copy_inside_a_toggle_is_refused_the_same(daemon: Daemon, fake: FakeNotion) -> None:
    inside, copy = _setup(fake, nested=True)
    _refused_for_the_copy(_update(daemon, inside["id"]), inside, copy)
    _refused_for_the_copy(_delete(daemon, [inside["id"]]), inside, copy)
    assert fake.block_updates() == [] and fake.deletes() == []


def test_a_synced_block_that_does_not_say_where_it_is_from_is_a_copy(
    daemon: Daemon, fake: FakeNotion
) -> None:
    unsaid = other("synced_block", {})
    unsaid["has_children"] = True
    inside, copy = _setup(fake, copy=unsaid)
    answer = _update(daemon, inside["id"])
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert inside["id"] in answer["error"] and copy["id"] in answer["error"], answer
    assert fake.block_updates() == []


def test_a_synced_block_whose_payload_is_not_an_object_is_a_copy(
    daemon: Daemon, fake: FakeNotion
) -> None:
    unread = other("synced_block")
    unread["synced_block"] = None
    unread["has_children"] = True
    inside, copy = _setup(fake, copy=unread)
    answer = _update(daemon, inside["id"])
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert inside["id"] in answer["error"] and copy["id"] in answer["error"], answer
    assert fake.block_updates() == []


# -- written as before -----------------------------------------------------------


def test_a_block_inside_an_original_on_the_page_is_written(
    daemon: Daemon, fake: FakeNotion
) -> None:
    original = _original_on_o21()
    inside = original["children"][0]
    _put(fake, P1, [block("paragraph", "mine"), original])
    answer = _update(daemon, inside["id"])
    assert answer["ok"] is True, answer
    assert [u[0] for u in fake.block_updates()] == [inside["id"]]


def test_the_copy_itself_goes_to_the_trash(daemon: Daemon, fake: FakeNotion) -> None:
    _inside, copy = _setup(fake)
    answer = _delete(daemon, [copy["id"]])
    assert answer["ok"] is True, answer
    assert fake.deletes() == [copy["id"]]


def test_a_comment_anchored_inside_a_copy_finds_no_block(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _setup(fake)
    answer = daemon.call(op="add_comment", page_id=P1, anchor="inside the original",
                         text="hi", profile="editor")
    assert answer["ok"] is False and "matches 0 blocks" in answer["error"], answer


# -- reverts of rows that name a block inside a copy -----------------------------


def _as_if_on_p1(daemon: Daemon, write_id: int, after: dict | None = None) -> None:
    """The row of a write made on O21, as one made on P1 would read: its page, its
    profile and the body version P1 has now."""
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET target_id = ?, profile = 'editor', version_after = ?"
            + (", after_json = ?" if after is not None else "") + " WHERE id = ?",
            (P1, _version(daemon), *([json.dumps(after)] if after is not None else []),
             write_id))


def test_a_revert_of_an_update_of_a_block_inside_a_copy_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    inside, copy = _setup(fake)
    made = daemon.call(op="update_block", page_id=O21, block_id=inside["id"], markdown="was",
                       profile="bystander", expected_body_version=_version(daemon, O21))
    assert made["ok"] is True, made
    _as_if_on_p1(daemon, made["write_id"])
    sent = len(fake.block_updates())

    answer = daemon.call(op="revert", profile="editor", write_id=made["write_id"])

    _refused_for_the_copy(answer, inside, copy)
    assert len(fake.block_updates()) == sent


def test_a_revert_of_a_delete_of_a_block_inside_a_copy_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    inside, copy = _setup(fake)
    made = daemon.call(op="delete_blocks", page_id=O21, block_ids=[inside["id"]],
                       profile="bystander", expected_body_version=_version(daemon, O21))
    assert made["ok"] is True, made
    # As Notion has it once the block is gone from the original: the copy on P1 is
    # empty, and nothing of P1's body says the block was there.
    copy["has_children"], copy["children"] = False, []
    _put(fake, P1, [block("paragraph", "mine"), copy])
    row = next(r for r in daemon.writes() if r["id"] == made["write_id"])
    after = json.loads(row["after_json"])
    # Where the block stood as P1's body listed it: under the copy.
    after["siblings"] = {copy["id"]: [inside["id"]]}
    after["stood_after"] = {copy["id"]: None}
    _as_if_on_p1(daemon, made["write_id"], after)
    restores = [r for r in fake.requests if r[0] == "PATCH"]

    answer = daemon.call(op="revert", profile="editor", write_id=made["write_id"])

    # No PATCH in_trash: false: the block would be put back on O21, not P1.
    assert [r for r in fake.requests if r[0] == "PATCH"] == restores, answer
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert copy["id"] in answer["error"] and ORIGINAL in answer["error"], answer
