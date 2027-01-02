"""A block goes to the trash by a request whose outcome no answer told, and someone edited it
first: the edit goes there with it, and the revert that finds the block there says so. Notion is
the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Collection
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
from trove.sync.write_journal import Journal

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


def _markdown(word: str, count: int, nested: bool | Collection[int]) -> str:
    """`nested`: whether there is a block in each, or which of them have one."""
    under = range(count) if nested is True else nested or ()
    return "".join(f"- {word} {n}\n" + (f"    - under {n}\n" if n in under else "")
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


def _to_trash(daemon: Daemon, fake: FakeNotion, op: str, count: int,
              nested: bool | Collection[int]) -> tuple[str, Callable[[], dict]]:
    """A body with `count` blocks to trash, and the call that trashes them: the revert of write 1,
    or write 1 itself (`op` "the replace"). The body before write 1, and that call."""
    _put(fake, P1, [block("paragraph", "old")])
    if op == "the replace":
        assert _write(daemon, "replace_body", markdown=_markdown("old", count, nested))["ok"]
        with daemon.conn:
            daemon.conn.execute("DELETE FROM writes")
        now = daemon.read_ok()
        return now["markdown"], lambda: daemon.call(
            op="replace_body", profile="editor", page_id=P1, markdown="new\n",
            expected_body_version=now["body_version"])
    before = daemon.read_ok()["markdown"]
    assert _write(daemon, op, markdown=_markdown("new", count, nested))["write_id"] == 1
    return before, lambda: daemon.revert(1)


def _sent(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, how: str,
          count: int, nested: bool) -> tuple[str, str, Late]:
    """Write 1, and a DELETE no answer told the outcome of, not carried out yet: the first of its
    revert, or of the write itself (`op` "the replace"). The body before the write, the block
    that DELETE is of, and it."""
    before, call = _to_trash(daemon, fake, op, count, nested)
    if op == "the replace":
        late = _lost(fake, monkeypatch, call)
        assert daemon.writes()[0]["id"] == 1
    else:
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


@pytest.mark.parametrize("op", ["append_body", "replace_body", "the replace"])
@pytest.mark.parametrize("nth", [1, 3])
@pytest.mark.parametrize("moment", ["before the look", "before it is sent again"])
@EVERY_EDIT
def test_the_call_that_lost_the_answer_itself_says_what_went_with_the_block(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, nth: int,
    moment: str, edit: str
) -> None:
    """The request landed after the edit, and the same call finds the block in the trash."""
    nested, told = EDITS[edit]
    before, call = _to_trash(daemon, fake, op, 3, nested)
    real, sent = fake._route, list[Late]()

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        if method == "DELETE" and len(sent) <= nth:
            sent.append((method, path, query, body))
            if len(sent) == nth + (moment == "before it is sent again"):
                _by_someone(fake, edit, path.rsplit("/", 1)[1])
                real(*sent[nth - 1])
            if len(sent) == nth:
                raise _Rejected(502, "bad_gateway", "no answer")
        return real(method, path, query, body)

    monkeypatch.setattr(fake, "_route", route)
    answer = call()

    gone = sent[nth - 1][1].rsplit("/", 1)[1]
    assert moment == "before the look" or sent[nth][1] == sent[nth - 1][1]
    _tells(answer, told, gone)
    assert gone in fake._trashed_blocks
    assert daemon.read_ok()["markdown"] == ("new\n" if op == "the replace" else before)
    # That answer lost, the next call tells it still.
    again = _said(daemon.revert(1))
    assert bool(SAID.search(again)) is (told is not None), again
    if told is not None:
        by_row = NOT_KNOWN if told == NOT_KNOWN else EITHER
        assert by_row.format(gone) in again and HISTORY in again, again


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
def test_a_block_someone_trashed_themselves_is_not_taken_for_one_the_revert_did(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """No request for it was on its way: the words of Notion are of what someone else did."""
    _before, call = _to_trash(daemon, fake, op, 3, False)
    real, sent = fake._route, list[str]()

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        if method == "DELETE":
            sent.append(path)
            if len(sent) == 2:
                fake._trash_block(path.rsplit("/", 1)[1])
        return real(method, path, query, body)

    monkeypatch.setattr(fake, "_route", route)
    answer = call()

    assert answer["code"] == "partial_write" and _ARCHIVED in answer["error"], answer
    assert len(sent) == 2 and "1 of the 3 blocks were trashed" in answer["error"], answer


@OPS
def test_a_block_moved_before_its_trash_landed_is_said_to_go_there_yet(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    _before, gone, late = _sent(daemon, fake, monkeypatch, op, "stopped", 3, False)
    _by_someone(fake, "moved", gone)

    answer = daemon.revert(1)

    assert answer["ok"] is False and gone not in fake._trashed_blocks, answer
    assert f"someone moved block {gone} to another place, and its trash may land there yet" \
        in answer["error"], answer
    fake._route(*late)
    assert gone in fake._trashed_blocks


@OPS
def test_a_call_with_no_right_to_the_page_is_told_nothing_of_its_blocks(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    _before, gone, late = _sent(daemon, fake, monkeypatch, op, "lost", 3, False)
    _by_someone(fake, "changed", gone)
    fake._route(*late)
    with monkeypatch.context() as in_parts:
        in_parts.setattr(write_protocol, "trashes_max", lambda: 1)
        part = daemon.revert(1)
    assert part["left"] and EDITED.format(gone) in _said(part), part

    answer = daemon.revert(1, profile="bystander")

    assert answer["code"] == "forbidden" and not SAID.search(answer["error"]), answer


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
    assert not {"as_read", "edit_trashed", "edit_unsure"} & json.loads(_row(daemon, 2)["after_json"]).keys()


EVERY_OP = pytest.mark.parametrize("op", ["append_body", "replace_body", "the replace"])


def _two_lost(fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, call: Callable[[], dict],
              second: str | None) -> tuple[dict, str, Late]:
    """`call`, the answers to the trashes of its first two blocks lost. The first landed, after
    someone changed what is in the block; the second too, after the edit `second`, or (None) is
    on its way still. The answer, the first block, and the request for the second."""
    real, sent = fake._route, dict[str, Late]()

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        if method != "DELETE":
            return real(method, path, query, body)
        new = path not in sent
        sent.setdefault(path, (method, path, query, body))
        nth = list(sent).index(path)
        if nth > 1 or not new and (nth == 0 or second is not None):
            return real(method, path, query, body)
        edit = "that in it changed" if nth == 0 else second
        if edit is not None:
            _by_someone(fake, edit, path.rsplit("/", 1)[1])
            real(method, path, query, body)
        raise _Rejected(502, "bad_gateway", "no answer")

    with monkeypatch.context() as going:
        going.setattr(fake, "_route", route)
        answer = call()
    first, then = [*sent.values()][:2]
    return answer, first[1].rsplit("/", 1)[1], then


def _names(answer: dict, told: dict[str, str]) -> None:
    """`answer` says of each block, by its id, what `told` has for it, and of no other."""
    said = _said(answer)
    assert all(word.format(block_id) in said for block_id, word in told.items()), answer
    assert len(SAID.findall(said)) == len(told), answer


@EVERY_OP
@pytest.mark.parametrize("edit", ["that in it changed", "changed"])
def test_each_block_of_a_call_that_lost_two_answers_is_named_by_it_and_by_the_next(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edit: str
) -> None:
    _before, call = _to_trash(daemon, fake, op, 4, True)

    answer, first, late = _two_lost(fake, monkeypatch, call, edit)

    second = late[1].rsplit("/", 1)[1]
    assert answer["ok"] is True, answer
    _names(answer, {first: NOT_KNOWN, second: str(EDITS[edit][1])})
    _names(daemon.revert(1), {first: NOT_KNOWN,
                              second: EITHER if edit == "changed" else NOT_KNOWN})


@EVERY_OP
@pytest.mark.parametrize("nested, edit, told, by_row", [
    (True, "changed", EDITED, EITHER), (True, "none", NOT_KNOWN, NOT_KNOWN),
    ([0], "changed", EDITED, EITHER), ([0], "none", None, None)])
def test_a_block_told_not_known_leaves_the_one_still_on_its_way_to_be_told_apart(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str,
    nested: bool | list[int], edit: str, told: str | None, by_row: str | None
) -> None:
    _before, call = _to_trash(daemon, fake, op, 4, nested)
    answer, first, late = _two_lost(fake, monkeypatch, call, None)
    second = late[1].rsplit("/", 1)[1]
    assert answer["code"] == "outcome_unknown", answer
    _names(answer, {first: NOT_KNOWN})
    row = 1 if op == "the replace" else 2
    kept = json.loads(_row(daemon, row)["after_json"])
    assert (kept["as_read"]["id"], kept["edit_unsure"]) == (second, [first]), kept
    if edit != "none":
        _by_someone(fake, edit, second)
    fake._route(*late)

    answer = daemon.revert(1)

    assert answer["ok"] is True, answer
    _names(answer, {first: NOT_KNOWN, **({second: told} if told else {})})
    if op == "the replace":  # its own row is closed by that revert
        assert "as_read" not in json.loads(_row(daemon, 1)["after_json"])
    again = daemon.revert(1)
    assert "already reverted" in again["error"], again
    _names(again, {first: NOT_KNOWN, **({second: by_row} if by_row else {})})


@EVERY_OP
@pytest.mark.parametrize("held, named", [
    (None, False), ("first", False), ({"first": True}, False), ([5, None, "x"], False),
    ([5, "first", None], True)])
def test_a_spoiled_list_of_blocks_not_known_refuses_nothing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, held: Any,
    named: bool
) -> None:
    before, call = _to_trash(daemon, fake, op, 4, [0])
    _answer, first, late = _two_lost(fake, monkeypatch, call, None)
    fake._route(*late)
    spoiled = [first if one == "first" else one for one in held] if isinstance(held, list) \
        else first if held == "first" else held
    rows = [row for row in daemon.writes() if "edit_unsure" in (row["after_json"] or "")]
    assert len(rows) == 1
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET after_json = ? WHERE id = ?",
            (json.dumps({**json.loads(rows[0]["after_json"]), "edit_unsure": spoiled}),
             rows[0]["id"]))

    answer = daemon.revert(1)

    assert answer["ok"] is True and daemon.read_ok()["markdown"] == before, answer
    _names(answer, {first: NOT_KNOWN} if named else {})


@OPS
@pytest.mark.parametrize("edit", ["changed", "that in it changed"])
@pytest.mark.parametrize("nth, count", [(2, 2), (2, 3), (3, 3), (3, 4)])
@pytest.mark.parametrize("lands", [True, False], ids=["it lands", "it does not"])
def test_a_block_whose_answer_was_lost_is_told_past_the_stop_of_the_daemon_in_the_same_call(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, edit: str,
    nth: int, count: int, lands: bool
) -> None:
    """The daemon stopped with the trash of a block after it on its way, the last or not."""
    _to_trash(daemon, fake, op, count, True)
    real, first = fake._route, list[str]()

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        if method == "DELETE" and not first:
            first.append(path.rsplit("/", 1)[1])
            _by_someone(fake, edit, first[0])
            real(method, path, query, body)
            raise _Rejected(502, "bad_gateway", "no answer")
        return real(method, path, query, body)

    with monkeypatch.context() as going:
        going.setattr(fake, "_route", route)
        # The revert of a replace writes the body before back first.
        late = _stopped_on_the_way(daemon, fake, monkeypatch, 1,
                                   nth if op == "append_body" else nth + 1)
    assert late[0] == "DELETE" and not late[1].endswith(first[0])
    if lands:
        fake._route(*late)

    told = {first[0]: EITHER if edit == "changed" else NOT_KNOWN}
    if lands:  # what the daemon stopped at went too, with a block in it
        told[late[1].rsplit("/", 1)[1]] = NOT_KNOWN
    for _ in range(3):
        answer = daemon.revert(1)
        assert all(word.format(one) in _said(answer) for one, word in told.items()), answer
    stopped = json.loads(_row(daemon, 2)["after_json"])
    assert "as_read" not in stopped, stopped
    named = [*stopped.get("edit_trashed", []), *stopped["edit_unsure"]] if lands else []
    assert sorted({*named}) == sorted(told if lands else []), stopped
    for key in ("edit_trashed", "edit_unsure"):
        assert len({*stopped.get(key, [])}) == len(stopped.get(key, [])), stopped


@pytest.mark.parametrize("edit", EDITS)
@pytest.mark.parametrize("count", [2, 3], ids=["at the last block", "before it"])
@pytest.mark.parametrize("lands", [True, False], ids=["it lands", "it does not"])
def test_a_replace_that_lost_an_answer_tells_of_that_block_past_the_stop_of_its_daemon(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, edit: str, count: int,
    lands: bool
) -> None:
    """Its daemon stopped with the trash of the second block on its way."""
    nested, told = EDITS[edit]
    _before, call = _to_trash(daemon, fake, "the replace", count, nested)
    real, first = fake._route, list[str]()

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        if method == "DELETE" and not first:
            first.append(path.rsplit("/", 1)[1])
            _by_someone(fake, edit, first[0])
            real(method, path, query, body)
            raise _Rejected(502, "bad_gateway", "no answer")
        return real(method, path, query, body)

    with monkeypatch.context() as going:
        going.setattr(fake, "_route", route)
        late = _stopped_on_the_way(daemon, fake, monkeypatch, 1, 3, call)  # the PATCH is one
    assert late[0] == "DELETE" and not late[1].endswith(first[0])
    assert _row(daemon, 1)["reason"] == "daemon_stopped"
    if lands:
        fake._route(*late)

    for _ in range(2):
        answer = daemon.revert(1)
        assert answer["ok"] is False and "may have gone to the trash" in answer["error"], answer
        _names(answer, {} if told is None else
               {first[0]: NOT_KNOWN if told == NOT_KNOWN else EITHER})


def test_a_replace_that_lost_no_answer_keeps_nothing_in_its_row_till_it_ends(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nor does it write to the journal at any of its requests: the row stands as it was."""
    _before, call = _to_trash(daemon, fake, "the replace", 3, True)
    real, rows = fake._route, list[tuple[Any, ...]]()

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        if method in ("PATCH", "DELETE"):
            rows.append(tuple(daemon.writes()[0]))
        return real(method, path, query, body)

    monkeypatch.setattr(fake, "_route", route)
    updates = list[str]()

    def told(name: str) -> None:
        kept = getattr(Journal, name)

        def write(*given: Any, **fields: Any) -> Any:
            updates.append(name)
            return kept(*given, **fields)

        monkeypatch.setattr(Journal, name, write)

    for name in ("update", "sending"):
        told(name)

    assert call()["ok"] is True

    assert len(rows) == 4 and len(set(rows)) == 1, rows
    assert updates == ["update"]  # the body it read


@EVERY_OP
def test_a_journal_that_cannot_keep_what_went_with_a_block_does_not_end_the_call_half_way(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """It is words alone: the answer has them, and the row once it is closed."""
    before, call = _to_trash(daemon, fake, op, 4, True)
    real = Journal.sending

    def sending(journal: Journal, **learnt: Any) -> None:
        if "edit_unsure" in learnt:
            raise sqlite3.OperationalError("database is locked")
        real(journal, **learnt)

    monkeypatch.setattr(Journal, "sending", sending)

    answer, first, late = _two_lost(fake, monkeypatch, call, "that in it changed")

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == ("new\n" if op == "the replace" else before)
    told = {first: NOT_KNOWN, late[1].rsplit("/", 1)[1]: NOT_KNOWN}
    _names(answer, told)
    _names(daemon.revert(1), told)


@EVERY_OP
def test_a_journal_that_keeps_nothing_to_the_end_leaves_the_words_to_the_answer(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """No row tells of the block after it: the one answer that can, be it that of an error, does."""
    _before, call = _to_trash(daemon, fake, op, 3, True)
    real, first = fake._route, list[str]()

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        if method == "DELETE" and not first:
            first.append(path.rsplit("/", 1)[1])
            _by_someone(fake, "changed", first[0])
            real(method, path, query, body)
            daemon.conn.execute("PRAGMA query_only = 1")
            raise _Rejected(502, "bad_gateway", "no answer")
        return real(method, path, query, body)

    monkeypatch.setattr(fake, "_route", route)
    answer = call()
    daemon.conn.execute("PRAGMA query_only = 0")

    assert answer["code"] == "outcome_unknown" and "internal error" in answer["error"], answer
    _names(answer, {first[0]: EDITED})


@EVERY_OP
def test_a_block_whose_lost_trash_took_no_edit_is_not_told_of_in_the_row(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """There is nothing to say of it: the row goes on as if no answer had been lost."""
    _before, call = _to_trash(daemon, fake, op, 3, False)
    real, rows, lost = fake._route, list[str | None](), list[str]()

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        if method == "DELETE":
            rows.append(daemon.writes()[-1]["after_json"])
            if len(rows) == 1:
                lost.append(path)
                real(method, path, query, body)
                raise _Rejected(502, "bad_gateway", "no answer")
        return real(method, path, query, body)

    monkeypatch.setattr(fake, "_route", route)
    assert call()["ok"] is True

    assert len(rows) == 3 and len({*rows[1:]}) == 1, rows
    assert rows[1] == rows[0] if op == "the replace" else "edit_" not in str(rows[1]), rows


@pytest.mark.parametrize("moment", ["before its trash", "after it", "it cannot be read"])
def test_a_block_a_stopped_revert_did_not_come_to_is_not_told_as_gone_by_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    """A revert that only trashes, in several calls, its row naming the last block of the first
    call alone: someone edited that one and trashed it. The daemon stopped at the trash of the
    block before it, which stands, or is in the trash by now, or is not to be read: then it may
    have gone on."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    fake.fail(r"/blocks/[^/]+$", 400, 1, method="DELETE", code="validation_error")
    part = daemon.call(op="replace_body", profile="editor", page_id=P1,
                       markdown=_markdown("new", 4, False),
                       expected_body_version=daemon.read_ok()["body_version"])
    fake.clear_failures()
    assert part["code"] == "partial_write", part
    with monkeypatch.context() as in_parts:
        in_parts.setattr(write_protocol, "trashes_max", lambda: 2)
        late = _stopped_on_the_way(daemon, fake, monkeypatch, 1, 1)
    first, last = fake.block_ids(P1)[3:5]
    assert late[0] == "DELETE" and late[1].endswith(first)
    _by_someone(fake, "changed", last)
    fake._trash_block(last)
    if moment == "after it":
        fake._route(*late)
    if moment == "it cannot be read":
        fake.fail(f"^/v1/blocks/{first}$", 404, 9, method="GET", code="object_not_found")

    answer = daemon.revert(1)

    assert answer["ok"] is False, answer
    _names(answer, {} if moment == "before its trash" else {last: EDITED})


@pytest.mark.parametrize("edit", ["none", "changed"])
def test_how_the_last_block_of_a_call_that_leaves_more_was_read_tells_an_edit_of_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, edit: str
) -> None:
    """A revert in several calls, its daemon stopped at the last trash of the first of them."""
    _to_trash(daemon, fake, "append_body", 4, False)
    with monkeypatch.context() as in_parts:
        in_parts.setattr(write_protocol, "trashes_max", lambda: 2)
        late = _stopped_on_the_way(daemon, fake, monkeypatch, 1, 2)
    gone = late[1].rsplit("/", 1)[1]
    assert gone == fake.block_ids(P1)[1]
    _by_someone(fake, edit, gone)
    fake._route(*late)

    answer = daemon.revert(1)

    _names(answer, {gone: EDITED} if edit == "changed" else {})


def test_the_revert_of_a_replace_by_nothing_has_no_block_to_trash(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    assert _write(daemon, "replace_body", markdown="")["ok"] and fake.block_ids(P1) == []

    _tells(daemon.revert(1), None, "")

    assert daemon.read_ok()["markdown"] == "old\n"


@pytest.mark.parametrize("edit", ["none", "changed"])
def test_a_block_told_not_known_leaves_the_last_to_be_told_past_the_stop_of_the_daemon(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, edit: str
) -> None:
    """The replace lost the answer to a trash, which lands as its revert sends that one again; the
    revert writes the body before, and its daemon stops at the last block to trash."""
    _before, call = _to_trash(daemon, fake, "the replace", 2, [0])
    late = _lost(fake, monkeypatch, call)
    first, last = late[1].rsplit("/", 1)[1], fake.block_ids(P1)[-1]
    _at_the_delete(fake, monkeypatch, late, lambda: fake._route(*late))
    after = _stopped_on_the_way(daemon, fake, monkeypatch, 1, 4)
    assert after[0] == "DELETE" and after[1].endswith(last)
    _by_someone(fake, edit, last)
    fake._route(*after)

    answer = daemon.revert(1)

    assert answer["ok"] is True and answer["left"] == [], answer
    _names(answer, {first: NOT_KNOWN, **({last: EDITED} if edit == "changed" else {})})


def test_a_block_trashed_by_hand_as_a_stopped_revert_wrote_is_not_told_as_its_own(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It had sent no trash by then: what someone did to the last of the blocks is theirs."""
    _to_trash(daemon, fake, "replace_body", 3, False)
    last = fake.block_ids(P1)[-1]
    late = _stopped_on_the_way(daemon, fake, monkeypatch, 1, 1)
    assert late[0] == "PATCH"
    _by_someone(fake, "changed", last)
    fake._trash_block(last)

    _names(daemon.revert(1), {})


@EVERY_OP
def test_a_block_trashed_by_a_lost_request_that_cannot_be_read_is_not_taken_for_gone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Notion refuses the request sent again: no other of this call or before tells why."""
    _before, call = _to_trash(daemon, fake, op, 3, False)
    real, sent = fake._route, list[str]()

    def route(method: str, path: str, query: Any, body: Any) -> Any:
        if method == "DELETE":
            sent.append(path)
            if len(sent) == 1:
                raise _Rejected(502, "bad_gateway", "no answer")
            if len(sent) == 2:
                raise _Rejected(404, "object_not_found", "Could not find block")
        if method == "GET" and len(sent) > 1 and path == sent[0]:
            raise _Rejected(404, "object_not_found", "Could not find block")
        return real(method, path, query, body)

    monkeypatch.setattr(fake, "_route", route)
    answer = call()

    assert answer["ok"] is False and len(sent) == 2, answer
