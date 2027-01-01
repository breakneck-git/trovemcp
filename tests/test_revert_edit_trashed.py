"""A block goes to the trash by a request whose outcome no answer told, and someone edited it
first: the edit goes there with it, and the revert that finds the block there says so. Notion is
the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import _ARCHIVED, FakeNotion, _Rejected
from test_body import block
from test_read_body import _put
from test_revert_by_hand_walked import _edit
from test_revert_edited_by_hand import _write
from test_revert_lands_after_asked import _lost_on_the_way, _stopped_on_the_way
from test_revert_of_a_reverted_revert import OPS
from test_revert_replace_in_place import _row
from test_write_moved_then_trashed import ANOTHER_PAGE, _moved

from trove import write_protocol

EDITED, MOVED = "someone edited block {}", "someone moved block {}"
NOT_KNOWN = "whether someone edited block {}"
# What a call says of a block by what the row of one before keeps of it.
EITHER = "someone edited or moved block {}"
SAID = re.compile(r"(?:whether )?someone (?:edited|moved)")
HISTORY = "page history in Notion"

Late = tuple[Any, ...]
# What someone did to the block: whether it was written with a block in it, and what is said.
EDITS: dict[str, tuple[bool, str | None]] = {
    "none": (False, None), "changed": (False, EDITED), "inside": (False, EDITED),
    "moved": (False, MOVED), "none, with a block in it": (True, NOT_KNOWN),
    "changed, with a block in it": (True, EDITED), "one beside that in it": (True, NOT_KNOWN),
    "that in it changed": (True, NOT_KNOWN), "moved, with a block in it": (True, MOVED)}
EVERY_EDIT = pytest.mark.parametrize("edit", EDITS)
HOW = pytest.mark.parametrize("how", ["lost", "stopped"])


def _markdown(word: str, count: int, nested: bool) -> str:
    return "".join(f"- {word} {n}\n" + (f"    - under {n}\n" if nested else "")
                   for n in range(count))


def _by_someone(fake: FakeNotion, edit: str, block_id: str) -> None:
    theirs = block("paragraph", "theirs")
    if edit.startswith("moved"):
        _moved(fake, block_id, ANOTHER_PAGE, trashed=False)
    elif edit == "one beside that in it":
        fake.put_children(block_id, [*fake._children[block_id], theirs])
    elif edit == "that in it changed":
        fake.put_children(block_id, [
            {**under, under["type"]: {**under[under["type"]],
                                      "rich_text": theirs["paragraph"]["rich_text"]}}
            for under in fake._children[block_id]])
    else:
        _edit(fake, edit.split(",")[0], fake.block_ids(P1).index(block_id))


def _sent(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, how: str,
          count: int, nested: bool) -> tuple[str, str, Late]:
    """Write 1, and a DELETE no answer told the outcome of, not carried out yet: the first of its
    revert, or of the write itself (`op` "the replace"). The body before the write, the block
    that DELETE is of, and it."""
    _put(fake, P1, [block("paragraph", "old")])
    if op == "the replace":
        assert _write(daemon, "replace_body", markdown=_markdown("old", count, nested))["ok"]
        with daemon.conn:
            daemon.conn.execute("DELETE FROM writes")
        before = daemon.read_ok()["markdown"]
        late = _lost(fake, monkeypatch,
                     lambda: daemon.call(
                         op="replace_body", profile="editor", page_id=P1, markdown="new\n",
                         expected_body_version=daemon.read_ok()["body_version"]))
        assert daemon.writes()[0]["id"] == 1
    else:
        before = daemon.read_ok()["markdown"]
        assert _write(daemon, op, markdown=_markdown("new", count, nested))["write_id"] == 1
        late = _lost_on_the_way(daemon, fake, monkeypatch, 1, "DELETE") if how == "lost" \
            else _stopped_on_the_way(daemon, fake, monkeypatch, 1,
                                     1 if op == "append_body" else 2)
    assert late[0] == "DELETE"
    return before, late[1].rsplit("/", 1)[1], late


def _lost(fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, call: Callable[[], dict]) -> Late:
    """The first DELETE of `call`, its answers lost and it not carried out yet."""
    real, held = fake._route, list[Late]()

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        if method == "DELETE":
            held.append((method, path, query, body))
            raise _Rejected(502, "bad_gateway", "no answer")
        return real(method, path, query, body)

    with monkeypatch.context() as going:
        going.setattr(fake, "_route", route)
        assert call()["code"] == "outcome_unknown"
    return held[0]


def _at_the_delete(fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, late: Late,
                   then: Callable[[], object], status: int = 0) -> None:
    """`then` is done as the next DELETE of that block comes in, which is answered `status`
    (0: as Notion answers it after that)."""
    real, done = fake._route, list[bool]()

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        if (method, path) == late[:2] and not done:
            done.append(True)
            then()
            if status:
                raise _Rejected(status, *(
                    ("validation_error", _ARCHIVED) if status == 400
                    else ("object_not_found", "Could not find block")))
        return real(method, path, query, body)

    monkeypatch.setattr(fake, "_route", route)


def _said(answer: dict) -> str:
    return str(answer.get("warning") or "") if answer["ok"] else str(answer["error"])


def _tells(answer: dict, told: str | None, block_id: str) -> None:
    """`answer` is the end of the revert, and says of the block what `told` is, and no more."""
    assert answer["ok"] is True and answer.get("left", []) == [], answer
    if told is None:
        assert "warning" not in answer, answer
        return
    assert told.format(block_id) in _said(answer) and HISTORY in _said(answer), answer
    assert [told.split(" block")[0]] == SAID.findall(_said(answer)), answer


@pytest.mark.parametrize("op, how", [
    ("append_body", "lost"), ("append_body", "stopped"), ("replace_body", "lost"),
    ("replace_body", "stopped"), ("the replace", "lost")])
@pytest.mark.parametrize("moment", ["before the read", "before the DELETE", "as it waits",
                                    "before the DELETE, 404"])
@EVERY_EDIT
def test_the_revert_that_finds_the_block_in_the_trash_says_what_went_there_with_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, how: str,
    moment: str, edit: str
) -> None:
    nested, told = EDITS[edit]
    # With one block to trash the revert stopped at it leaves the body before.
    count = 1 if (how, moment) == ("stopped", "before the read") else 3
    before, gone, late = _sent(daemon, fake, monkeypatch, op, how, count, nested)

    def lands() -> None:
        _by_someone(fake, edit, gone)
        fake._route(*late)

    if moment == "before the read":
        lands()
    elif moment == "as it waits":
        fake.fail(late[1] + "$", 429, 1, method="DELETE", code="rate_limited", retry_after="0",
                  then=lands)
    else:
        _at_the_delete(fake, monkeypatch, late, lands, 404 if moment.endswith("404") else 0)
    answer = daemon.revert(1)

    _tells(answer, told, gone)
    assert gone in fake._trashed_blocks and daemon.read_ok()["markdown"] == before
    # That answer lost, the call made again tells it still.
    again = daemon.revert(1)
    assert again["ok"] is False and "already reverted" in again["error"], again
    assert bool(SAID.search(again["error"])) is (told is not None), again
    if told is not None:
        by_row = NOT_KNOWN if told == NOT_KNOWN else EITHER
        assert by_row.format(gone) in again["error"] and HISTORY in again["error"], again


@HOW
@OPS
@EVERY_EDIT
def test_a_block_the_trash_of_the_revert_itself_took_is_told_by_its_answer(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, how: str,
    edit: str
) -> None:
    """The one before never lands. The blocks in it were read a moment before: whether someone
    edited those is not put in doubt."""
    nested, told = EDITS[edit]
    _before, gone, late = _sent(daemon, fake, monkeypatch, op, how, 3, nested)
    _at_the_delete(fake, monkeypatch, late, lambda: _by_someone(fake, edit, gone))

    _tells(daemon.revert(1), None if told == NOT_KNOWN else told, gone)

    assert gone in fake._trashed_blocks


@HOW
@OPS
@pytest.mark.parametrize("edit", ["none", "changed"])
@pytest.mark.parametrize("moment", ["before the call", "before the DELETE"])
def test_of_a_page_in_the_trash_the_page_alone_is_told(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, how: str,
    moment: str, edit: str
) -> None:
    """The block goes there and comes back with it: nothing is known of its own trash."""
    count = 1 if (how, moment) == ("stopped", "before the call") else 3
    before, gone, late = _sent(daemon, fake, monkeypatch, op, how, count, False)
    if moment == "before the call":
        fake.trash(P1)
    else:
        # That Notion answers a block of such a page in these words is taken, not measured.
        _at_the_delete(fake, monkeypatch, late, lambda: fake.trash(P1), 400)
    answer = daemon.revert(1)

    assert answer["ok"] is False and not SAID.search(answer["error"]), answer
    assert P1 in answer["error"] and "in the trash" in answer["error"], answer
    assert all("edit_trashed" not in (row["after_json"] or "") for row in daemon.writes())
    fake.restore(P1)
    _by_someone(fake, edit, gone)
    fake._route(*late)
    _tells(daemon.revert(1), EDITS[edit][1], gone)
    assert daemon.read_ok()["markdown"] == before


@OPS
@pytest.mark.parametrize("status", [400, 403, 404])
def test_a_block_notion_refuses_out_of_the_trash_is_refused_as_before(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, status: int
) -> None:
    _before, gone, late = _sent(daemon, fake, monkeypatch, op, "lost", 3, False)
    fake.fail(late[1] + "$", status, 1, method="DELETE", code="validation_error")

    answer = daemon.revert(1)

    assert answer["ok"] is False and not SAID.search(answer["error"]), answer
    assert f"Notion refuses the trash of block {gone}: trash it in Notion" in answer["error"], \
        answer


@OPS
@pytest.mark.parametrize("edit", ["none", "changed", "moved", "that in it changed"])
def test_what_went_with_the_block_is_told_after_the_daemon_stopped_right_after_it_was_seen(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edit: str
) -> None:
    """Its next DELETE is on its way then: what was seen stands in the row by that."""
    nested, told = EDITS[edit]
    _before, gone, late = _sent(daemon, fake, monkeypatch, op, "lost", 2, nested)
    notion = fake._route

    def lands() -> None:
        _by_someone(fake, edit, gone)
        notion(*late)

    _at_the_delete(fake, monkeypatch, late, lands)
    after = _stopped_on_the_way(daemon, fake, monkeypatch, 1, 2)
    assert after[0] == "DELETE" and after[1] != late[1]
    fake._route(*after)

    for _ in range(2):
        answer = daemon.revert(1)
        if told in (EDITED, MOVED):
            # By the row, or by the block where the revert looks at it once more.
            assert any(word.format(gone) in _said(answer) for word in (EITHER, told)), answer
        else:
            assert bool(SAID.search(_said(answer))) is (told is not None), answer


@OPS
@pytest.mark.parametrize("edit", ["none", "changed"])
def test_what_the_first_revert_read_tells_the_edit_past_one_stopped_with_nothing_in_its_row(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edit: str
) -> None:
    _before, gone, late = _sent(daemon, fake, monkeypatch, op, "lost", 3, False)
    _stopped_on_the_way(daemon, fake, monkeypatch, 1, 1)
    _by_someone(fake, edit, gone)
    fake._route(*late)

    answer = daemon.revert(1)

    assert SAID.findall(_said(answer)) == (["someone edited"] if edit == "changed" else []), answer
    assert edit == "none" or EDITED.format(gone) in _said(answer), answer


@OPS
def test_a_refusal_after_a_revert_stopped_part_way_says_that_an_edit_may_have_gone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The block was not the last of that call, and its row does not say how it was."""
    _before, gone, late = _sent(daemon, fake, monkeypatch, op, "stopped", 3, False)
    _by_someone(fake, "changed", gone)
    fake._route(*late)

    for _ in range(2):  # the second time by the row alone
        answer = daemon.revert(1)
        assert answer["ok"] is False and NOT_KNOWN.format(gone) in answer["error"], answer


@OPS
@pytest.mark.parametrize("edit", ["changed", "moved"])
def test_a_refusal_for_another_edit_tells_of_the_block_gone_too(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edit: str
) -> None:
    _before, gone, late = _sent(daemon, fake, monkeypatch, op, "lost", 3, False)
    _by_someone(fake, edit, gone)
    fake._route(*late)
    _edit(fake, "added")

    answer = daemon.revert(1)

    assert answer["code"] == "version_conflict", answer
    assert str(EDITS[edit][1]).format(gone) in answer["error"], answer


@OPS
@pytest.mark.parametrize("edit", ["none", "changed"])
def test_with_no_time_to_look_at_the_block_the_revert_after_says_what_went_with_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edit: str
) -> None:
    """The refusal of Notion stands then: no block is taken for gone that was not read there."""
    before, gone, late = _sent(daemon, fake, monkeypatch, op, "lost", 3, False)
    with monkeypatch.context() as slow:
        def lands() -> None:
            _by_someone(fake, edit, gone)
            fake._route(*late)
            slow.setattr(write_protocol, "call_seconds", lambda *_: 10.0 ** 6)

        _at_the_delete(fake, slow, late, lands)
        answer = daemon.revert(1)
    assert answer["ok"] is False and "revert write 1 again" in answer["error"], answer

    _tells(daemon.revert(1), EDITS[edit][1], gone)
    assert daemon.read_ok()["markdown"] == before


@OPS
@pytest.mark.parametrize("moment", ["before the DELETE", "as it waits"])
def test_a_block_in_the_trash_that_cannot_be_read_is_not_known_to_be_as_it_was(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, moment: str
) -> None:
    _before, gone, late = _sent(daemon, fake, monkeypatch, op, "lost", 3, False)

    def lands() -> None:
        fake._route(*late)
        fake.fail(late[1] + "$", 404, 1, method="GET", code="object_not_found")

    if moment == "as it waits":
        fake.fail(late[1] + "$", 429, 1, method="DELETE", code="rate_limited", retry_after="0",
                  then=lands)
    else:
        _at_the_delete(fake, monkeypatch, late, lands)

    _tells(daemon.revert(1), NOT_KNOWN, gone)


def test_the_refusal_of_a_replace_stopped_part_way_says_that_an_edit_may_have_gone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its row keeps nothing of the blocks it sent to the trash."""
    _before, gone, late = _sent(daemon, fake, monkeypatch, "the replace", "lost", 3, False)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = NULL, version_after = NULL, "
                            "reason = 'daemon_stopped' WHERE id = 1")
    _by_someone(fake, "changed", gone)
    fake._route(*late)

    answer = daemon.revert(1)

    assert answer["ok"] is False and "an edit someone made" in answer["error"], answer
    assert HISTORY in answer["error"], answer


def _as_read_spoiled(daemon: Daemon, held: Any) -> None:
    """`as_read` in every row taken out (`held` None), as an older version left it, or spoiled."""
    for row in daemon.writes():
        after = json.loads(row["after_json"] or "{}")
        if after.pop("as_read", None) is not None:
            with daemon.conn:
                daemon.conn.execute(
                    "UPDATE writes SET after_json = ? WHERE id = ?",
                    (json.dumps(after if held is None else {**after, "as_read": held}),
                     row["id"]))


@pytest.mark.parametrize("op", ["append_body", "replace_body", "the replace"])
@pytest.mark.parametrize("held", [
    None, [], {"id": 5, "own": "a"}, {"own": "a"}, {"id": P1, "own": "a", "inside": "no"}],
    ids=["of an older version", "a list", "no id", "without the id", "no flag"])
@pytest.mark.parametrize("edit", ["none", "changed"])
def test_a_row_that_does_not_say_how_the_block_was_read_leaves_it_not_known(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, held: Any,
    edit: str
) -> None:
    before, gone, late = _sent(daemon, fake, monkeypatch, op, "lost", 3, False)
    _as_read_spoiled(daemon, held)
    _by_someone(fake, edit, gone)
    fake._route(*late)

    answer = daemon.revert(1)

    assert answer["ok"] is True and "whether someone edited" in _said(answer), answer
    assert daemon.read_ok()["markdown"] == before


@OPS
@pytest.mark.parametrize("edit", ["none", "changed", "that in it changed"])
def test_a_dry_run_says_what_is_to_be_seen_and_leaves_the_rows_as_they_are(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edit: str
) -> None:
    nested, told = EDITS[edit]
    _before, gone, late = _sent(daemon, fake, monkeypatch, op, "lost", 3, nested)
    _by_someone(fake, edit, gone)
    fake._route(*late)
    rows = [tuple(_row(daemon, n)) for n in (1, 2)]

    dry = daemon.revert(1, dry_run=True)

    assert dry["ok"] is True and bool(SAID.search(_said(dry))) is (told is not None), dry
    assert [tuple(_row(daemon, n)) for n in (1, 2)] == rows
    _tells(daemon.revert(1), told, gone)


@OPS
def test_a_healthy_revert_keeps_nothing_of_it_in_its_row(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    _write(daemon, op, markdown=_markdown("new", 3, True))

    answer = daemon.revert(1)

    assert answer["ok"] is True and "warning" not in answer, answer
    assert not {"as_read", "edit_trashed"} & json.loads(_row(daemon, 2)["after_json"]).keys()
