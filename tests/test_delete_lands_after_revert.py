"""A DELETE of a `delete_blocks` that had no answer and lands only after the `revert` brought its
block back: the block goes to the trash again, with no write of anybody's to tell it.

A block comes back under the id it had, so each DELETE of it still on its way takes it there. The
row names those blocks (`late_trash`), and the dry run of the revert, the revert and each one asked
for after it say the same of them. Every id and text is invented.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append
from test_body import block
from test_delete_blocks import _delete
from test_read_body import _put
from test_revert_lands_late import _dear, _puts, late_words
from test_write_killed_body import APPENDS, TEXT, _five, _killed
from test_write_stopped import _row, started  # noqa: F401

from trove.sync import body_revert, body_write

DELETES = r"^/v1/blocks/[^/]+$"
MAY = "may land yet"


def _ids(fake: FakeNotion) -> list[str]:
    return [b["id"] for b in _five(fake)]


def _lost(daemon: Daemon, fake: FakeNotion, block_ids: list[str], *, after: int = 1,
          times: int = 2, then: int | None = None) -> int:
    """A delete of `block_ids` whose requests past the first `after` lost `times` answers, none of
    them carried out; `then`: what each one after those is answered with."""
    fake.fail(DELETES, 503, times, method="DELETE", after=after)
    if then is not None:
        fake.fail(DELETES, then, 30, method="DELETE", after=after, retry_after="0",
                  code="rate_limited")
    answer = _delete(daemon, block_ids)
    fake.clear_failures()
    return int(answer["write_id"])


def _late(daemon: Daemon, write_id: int) -> object:
    """What the row names of it; "none" where it has no such key."""
    return json.loads(_row(daemon, write_id)["after_json"]).get("late_trash", "none")


def _alter(daemon: Daemon, write_id: int, change: Callable[[dict], object]) -> None:
    after = json.loads(_row(daemon, write_id)["after_json"])
    change(after)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(after), write_id))


def _said(daemon: Daemon, write_id: int) -> list[str]:
    """What the dry run says, the revert, and the one asked for after it, which sends nothing."""
    shown = daemon.revert(write_id, profile="wide", dry_run=True)
    done = daemon.revert(write_id, profile="wide")
    assert shown["ok"] is True and done["ok"] is True and done["left"] == [], (shown, done)
    return [shown.get("warning") or "", done.get("warning") or "", _again(daemon, write_id)]


def _again(daemon: Daemon, write_id: int) -> str:
    """The refusal of a revert already made, after the words it always had."""
    daemon.mark = len(daemon.fake.requests)
    answer = daemon.revert(write_id, profile="wide")
    assert answer["code"] == "invalid_value" and daemon.since_mark() == [], answer
    known = re.match(
        rf"invalid_value: write {write_id} is already reverted by write \d+; (to trash the blocks "
        r"again, delete_blocks them|revert that one to do it again)(; )?", answer["error"])
    assert known is not None, answer
    return str(answer["error"][known.end():])


@pytest.mark.parametrize("gone", [False, True], ids=["stands", "went before the revert"])
def test_a_block_whose_trash_lost_both_answers_is_named_before_and_after_it_lands(
    daemon: Daemon, fake: FakeNotion, gone: bool
) -> None:
    ids = _ids(fake)
    before = daemon.read_ok()["markdown"]
    write_id = _lost(daemon, fake, [ids[4], ids[3]])
    if gone:
        fake._trash_block(ids[3])

    assert _said(daemon, write_id) == [late_words(write_id, ids[3])] * 3
    assert daemon.read_ok()["markdown"] == before
    assert _late(daemon, write_id) == [ids[3]]

    fake._trash_block(ids[3])  # the other of the two
    assert daemon.read_ok()["markdown"] == "a\n\nb\n\nc\n\ne\n"
    assert _again(daemon, write_id) == late_words(write_id, ids[3])


def test_each_block_whose_second_trash_was_answered_is_named(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """An answer to the second says that the block stood: the first is still on its way."""
    ids = _ids(fake)
    before = daemon.read_ok()["markdown"]
    for n in (0, 1):  # the first DELETE of each of the two
        fake.fail(DELETES, 503, 1, method="DELETE", after=1 + n)
    done = _delete(daemon, ids[:1:-1])
    fake.clear_failures()
    write_id = done["write_id"]
    assert done["ok"] is True and [fake.deletes().count(i) for i in ids[2:]] == [2, 2, 1]
    assert _row(daemon, write_id)["state"] == "done" and _late(daemon, write_id) == [ids[3], ids[2]]

    assert _said(daemon, write_id) == [late_words(write_id, ids[3], ids[2])] * 3
    assert daemon.read_ok()["markdown"] == before


def test_a_block_late_from_the_start_stays_named_by_one_that_lost_both_answers_after_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Each answer that closes the row of the delete adds to what it names, and takes none off."""
    ids = _ids(fake)
    fake.fail(DELETES, 503, 1, method="DELETE")
    write_id = _lost(daemon, fake, [ids[4], ids[3]])
    assert _late(daemon, write_id) == [ids[4], ids[3]]

    assert _said(daemon, write_id) == [late_words(write_id, ids[4], ids[3])] * 3
    assert _late(daemon, write_id) == [ids[4], ids[3]]


def _second_refused(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
                    block_id: str) -> None:
    """The first DELETE of the block lands right before the second is sent: refused, archived."""
    real, sent = daemon.client.delete_block, []

    def send(asked: str) -> dict:
        sent.append(asked)
        if sent.count(block_id) == 2:
            fake._trash_block(block_id)
        return real(asked)

    monkeypatch.setattr(daemon.client, "delete_block", send)


def _look_late(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
               block_id: str) -> None:
    """It lands right before the look at the body that goes ahead of the second."""
    real = daemon.client.look_before_repeat

    def look() -> None:
        fake._trash_block(block_id)
        real()

    monkeypatch.setattr(daemon.client, "look_before_repeat", look)


@pytest.mark.parametrize("lands", [_second_refused, _look_late])
def test_a_block_whose_one_lost_trash_is_known_to_have_landed_is_not_named(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, lands: Callable
) -> None:
    ids = _ids(fake)
    with monkeypatch.context() as patched:
        lands(daemon, fake, patched, ids[3])
        write_id = _lost(daemon, fake, [ids[4], ids[3]], times=1)

    assert _row(daemon, write_id)["state"] == "done" and _late(daemon, write_id) == "none"
    assert _said(daemon, write_id) == ["", "", ""]


def test_a_block_found_in_the_trash_after_one_lost_answer_is_not_named(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ids = _ids(fake)
    fake.fail(DELETES, 503, 1, method="DELETE", after=1, applied=True)
    write_id = _delete(daemon, [ids[4], ids[3]])["write_id"]

    assert _late(daemon, write_id) == "none" and _said(daemon, write_id) == ["", "", ""]


def test_a_block_found_in_the_trash_after_two_lost_answers_is_named(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """One of the two landed: which, nothing tells, and the other may."""
    ids = _ids(fake)
    fake.fail(DELETES, 503, 1, method="DELETE", after=1)
    fake.fail(DELETES, 503, 1, method="DELETE", after=1, applied=True)
    done = _delete(daemon, [ids[4], ids[3]])
    fake.clear_failures()
    assert done["ok"] is True and fake.deletes().count(ids[3]) == 2

    assert _said(daemon, done["write_id"]) == [late_words(done["write_id"], ids[3])] * 3


def test_a_block_told_to_wait_after_a_lost_answer_is_named(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ids = _ids(fake)
    write_id = _lost(daemon, fake, [ids[4], ids[3]], times=1, then=429)
    assert _row(daemon, write_id)["reason"] == "outcome_unknown"

    assert _said(daemon, write_id) == [late_words(write_id, ids[3])] * 3


def test_a_block_that_could_not_be_read_after_a_lost_answer_is_named(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ids = _ids(fake)
    fake.fail(rf"^/v1/blocks/{ids[3]}$", 400, 1, method="GET", code="validation_error")
    write_id = _lost(daemon, fake, [ids[4], ids[3]], times=1)
    assert _late(daemon, write_id) == [ids[3]]

    assert _said(daemon, write_id) == [late_words(write_id, ids[3])] * 3


@pytest.mark.parametrize("landed", [False, True])
def test_a_daemon_stopped_at_the_second_trash_leaves_the_block_named(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, landed: bool  # noqa: F811
) -> None:
    ids = _ids(fake)
    fake.fail(DELETES, 503, 1, method="DELETE", after=1)
    d, write_id = _killed(started, short_dir, fake, "DELETE", DELETES, 2, landed,
                          op="delete_blocks", block_ids=[ids[4], ids[3]])
    assert fake.deletes().count(ids[3]) == 2 and _late(d, write_id) == [ids[3]]

    assert _said(d, write_id) == [late_words(write_id, ids[3])] * 3


def test_a_block_late_and_one_a_stopped_daemon_was_at_are_both_named(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    ids = _ids(fake)
    fake.fail(DELETES, 503, 1, method="DELETE", after=1)
    d, write_id = _killed(started, short_dir, fake, "DELETE", DELETES, 3, False,
                          op="delete_blocks", block_ids=[ids[4], ids[3], ids[2]])

    assert _said(d, write_id) == [late_words(write_id, ids[3], ids[2])] * 3


@pytest.mark.parametrize("old", [False, True], ids=["this version", "a row of an older one"])
@pytest.mark.parametrize("next_by", ["the write", "its revert"])
@pytest.mark.parametrize("times", [1, 2])
def test_the_trash_a_revert_sends_again_and_loses_is_named_by_the_next(
    daemon: Daemon, fake: FakeNotion, times: int, next_by: str, old: bool
) -> None:
    """The row of the delete names the block before that trash goes: that of the revert does not."""
    ids = _ids(fake)
    write_id = _lost(daemon, fake, [ids[4], ids[3]])
    if old:
        _alter(daemon, write_id, lambda after: after.pop("late_trash"))
    fake.fail(DELETES, 503, times, method="DELETE")
    first = daemon.revert(write_id, profile="wide")
    fake.clear_failures()
    assert _late(daemon, write_id) == [ids[3]] and _late(daemon, first["write_id"]) == "none"
    if times == 2:
        assert first["code"] == "outcome_unknown", first
        first = daemon.revert(write_id if next_by == "the write" else first["write_id"],
                              profile="wide")
        assert _row(daemon, first["write_id"])["reverts"] == write_id

    assert first["ok"] is True and first["warning"] == late_words(write_id, ids[3]), first
    assert _late(daemon, write_id) == [ids[3]]
    assert _again(daemon, write_id) == late_words(write_id, ids[3])


def test_a_row_an_older_version_closed_after_a_revert_of_this_one_names_the_block(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That one takes `may_go` out as it closes the row, and leaves the keys it does not know."""
    ids = _ids(fake)
    write_id = _lost(daemon, fake, [ids[4], ids[3]])
    _alter(daemon, write_id, lambda after: after.pop("late_trash"))
    fake.fail(DELETES, 503, 2, method="DELETE")
    assert daemon.revert(write_id, profile="wide")["code"] == "outcome_unknown"
    fake.clear_failures()
    real = body_revert._told_of

    def older(progress: dict, gone: set[str], version: str) -> tuple[bool, dict]:
        whole, fields = real(progress, gone, version)
        after = json.loads(fields["after_json"])
        after.pop("late_trash")
        if "late_trash" in progress:
            after["late_trash"] = progress["late_trash"]
        return whole, {**fields, "after_json": json.dumps(after)}

    with monkeypatch.context() as patched:
        patched.setattr(body_revert, "_told_of", older)
        assert daemon.revert(write_id, profile="wide")["ok"] is True

    assert _again(daemon, write_id) == late_words(write_id, ids[3])


def test_a_revert_that_brought_the_blocks_back_has_no_revert_that_trashes_them(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """So no DELETE but those of a delete_blocks is ever on its way: its row names them all."""
    ids = _ids(fake)
    write_id = _lost(daemon, fake, [ids[4], ids[3]])
    back = daemon.revert(write_id, profile="wide")["write_id"]
    daemon.mark = len(fake.requests)

    for dry_run in (True, False):
        answer = daemon.revert(back, profile="wide", dry_run=dry_run)
        assert answer["code"] == "invalid_value", answer
        assert "took blocks out of the trash" in answer["error"], answer
    assert daemon.sent() == []


def test_a_block_left_for_the_next_call_is_named_once_it_is_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One call brings one back: the first, which stood first, and the late one after it."""
    ids = _ids(fake)
    write_id = _lost(daemon, fake, [ids[3], ids[4]], times=1)
    assert _late(daemon, write_id) == [ids[4]]
    in_time = body_write.Writer.in_time

    with monkeypatch.context() as patched:
        patched.setattr(body_write.Writer, "in_time", lambda self, cost: self.trashed < 1
                        and in_time(self, cost))
        part = daemon.revert(write_id, profile="wide")
    assert part["ok"] is True and part["left"] == [ids[4]], part
    assert MAY not in (part.get("warning") or ""), part

    assert _said(daemon, write_id) == [late_words(write_id, ids[4])] * 3


def test_a_dry_run_leaves_out_the_block_its_revert_leaves_for_the_next_call(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The late one stood last, so the last of the calls brings it back."""
    clock, write_id, before = _dear(daemon, fake, monkeypatch, 0, 34, 0.77, onwards=True)
    lost = json.loads(_row(daemon, write_id)["after_json"])["late_trash"]
    fake._trash_block(*lost)

    named: list[bool] = []
    while not named or not named[-1]:
        clock.now = 0
        dry = daemon.revert(write_id, dry_run=True)
        clock.now = 0
        answer = daemon.revert(write_id)
        assert (dry["restore"], dry.get("left", 0)) == (answer["restored"], len(answer["left"]))
        assert dry.get("warning") == answer.get("warning") == (
            None if answer["left"] else late_words(write_id, *lost)), (dry, answer)
        named.append(not answer["left"])

    assert len(named) > 1 and daemon.read_ok()["markdown"] == before


def test_a_row_of_an_older_version_names_the_block(daemon: Daemon, fake: FakeNotion) -> None:
    ids = _ids(fake)
    write_id = _lost(daemon, fake, [ids[4], ids[3]])
    _alter(daemon, write_id, lambda after: after.pop("late_trash"))

    assert _said(daemon, write_id) == [late_words(write_id, ids[3])] * 3
    assert _late(daemon, write_id) == [ids[3]]


@pytest.mark.parametrize("spoiled", ["no list", None, 7, {"a": 1}, [None, 7, "no id"]])
def test_a_spoiled_list_says_nothing_and_stops_nothing(
    daemon: Daemon, fake: FakeNotion, spoiled: object
) -> None:
    ids = _ids(fake)
    before = daemon.read_ok()["markdown"]
    write_id = _lost(daemon, fake, [ids[4], ids[3]], times=1)
    _alter(daemon, write_id, lambda after: after.update(late_trash=spoiled))

    assert _said(daemon, write_id) == ["", "", ""]
    assert daemon.read_ok()["markdown"] == before


def test_a_block_among_what_is_spoiled_is_named(daemon: Daemon, fake: FakeNotion) -> None:
    ids = _ids(fake)
    write_id = _lost(daemon, fake, [ids[4], ids[3]], times=1)
    _alter(daemon, write_id, lambda after: after.update(late_trash=[None, ids[3], "no id"]))

    assert _said(daemon, write_id) == [late_words(write_id, ids[3])] * 3


def test_a_block_left_where_it_stands_is_told_of_once(daemon: Daemon, fake: FakeNotion) -> None:
    """It holds a page now, so the revert does not send it to the trash again, and says so."""
    ids = _ids(fake)
    write_id = _lost(daemon, fake, [ids[4], ids[3]])
    _puts(fake, ids[3], "child_page", "in it")()

    for dry_run in (True, False):
        answer = daemon.revert(write_id, profile="wide", dry_run=dry_run)
        assert answer["ok"] is True, answer
        assert f"block {ids[3]} stands in the body and may go to the trash yet" in answer["warning"]
        assert MAY not in answer["warning"], answer
    assert _again(daemon, write_id) == late_words(write_id, ids[3])
    # As an older version closes it: `may_go` alone.
    _alter(daemon, write_id, lambda after: after.pop("late_trash"))
    assert _again(daemon, write_id) == late_words(write_id, ids[3])


# -- a part of it landed, and what writes blocks ----------------------------------------------


def test_an_append_whose_second_request_may_land_is_told_of_by_each_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    fake.fail(APPENDS, 503, 9, method="PATCH", after=1)
    write_id = _append(daemon, TEXT)["write_id"]
    fake.clear_failures()
    told = (f"one more request of write {write_id} {MAY}, and put blocks of it in the body: "
            "read_body before the next write")

    assert daemon.revert(write_id, profile="wide", dry_run=True)["warning"] == told
    while (answer := daemon.revert(write_id, profile="wide"))["ok"]:
        assert answer["warning"] == told, answer
        if not answer["left"]:
            break
    assert _again(daemon, write_id) == told


def test_the_text_of_a_revert_that_may_land_is_told_of_by_each_after_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The revert of a revert writes the blocks of the append again, and loses the answer."""
    _put(fake, P1, [block("paragraph", "kept")])
    write_id = _append(daemon, "x\n")["write_id"]
    out = daemon.revert(write_id, profile="wide")["write_id"]
    fake.fail(APPENDS, 503, 9, method="PATCH")
    lost = daemon.revert(out, profile="wide")
    fake.clear_failures()
    assert lost["code"] == "outcome_unknown", lost
    told = f"write {lost['write_id']}, a revert of write {out} before "

    shown = daemon.revert(out, profile="wide", dry_run=True)
    assert told in shown["warning"], shown
    done = daemon.revert(out, profile="wide")
    assert done["ok"] is True and told in done["warning"], done
    assert told in _again(daemon, out)


def test_a_write_that_left_nothing_on_its_way_says_nothing_in_any_of_the_three(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ids = _ids(fake)
    assert _said(daemon, _append(daemon, "x\n")["write_id"]) == ["", "", ""]
    assert _said(daemon, _delete(daemon, [ids[4], ids[3]])["write_id"]) == ["", "", ""]

    fake.fail(DELETES, 400, 1, method="DELETE", after=1, code="validation_error")
    part = _delete(daemon, [ids[4], ids[3]])
    fake.clear_failures()
    assert part["code"] == "partial_write", part
    assert _said(daemon, part["write_id"]) == ["", "", ""]


@pytest.mark.parametrize("lost", [0, 1])
def test_a_delete_whose_journal_keeps_nothing_to_the_end_names_the_block_in_its_answer(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, lost: int
) -> None:
    """No row names it after: of what its revert could say, this answer alone tells."""
    ids = _ids(fake)
    real, sent = daemon.client.delete_block, list[str]()

    def send(asked: str) -> dict:
        sent.append(asked)
        daemon.conn.execute("PRAGMA query_only = 1")
        return real(asked)

    monkeypatch.setattr(daemon.client, "delete_block", send)
    fake.fail(DELETES, 503, lost, method="DELETE")
    answer = _delete(daemon, [ids[4], ids[3]])
    fake.clear_failures()
    daemon.conn.execute("PRAGMA query_only = 0")

    assert sent == [*[ids[4]] * (1 + lost), ids[3]]
    assert answer["code"] == "outcome_unknown" and "internal error" in answer["error"], answer
    told = f"; once it is reverted, {late_words(answer['write_id'], ids[4])}"
    assert answer["error"].endswith(told) if lost else MAY not in answer["error"], answer


# -- the refusals, and a request nobody knows the block of -------------------------------------


def _back(fake: FakeNotion, *block_ids: str) -> None:
    """A person brings the blocks back, each to the end of the page."""
    for block_id in block_ids:
        fake._route("PATCH", f"/v1/blocks/{block_id}", "", {"in_trash": False})


def _refused(daemon: Daemon, write_id: int) -> str:
    """The refusal of a revert, its dry run's too, which sends nothing."""
    daemon.mark = len(daemon.fake.requests)
    said = {daemon.revert(write_id, profile="wide", dry_run=dry_run)["error"]
            for dry_run in (True, False)}
    assert daemon.sent() == [] and len(said) == 1, said
    return str(said.pop())


def test_a_delete_all_of_which_stands_names_each_block_that_may_go(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The first went by its second request and was brought back by hand: its first may land."""
    ids = _ids(fake)
    fake.fail(DELETES, 503, 1, method="DELETE")
    write_id = _lost(daemon, fake, [ids[4], ids[3]])
    _back(fake, ids[4])

    assert _refused(daemon, write_id).endswith(
        f"nothing to revert; revert it again if block {ids[4]} goes to the trash; if block "
        f"{ids[3]} goes there, bring it back from the page history in Notion: requests sent for "
        "these had no answer")


def test_a_delete_no_revert_brings_back_names_each_block_that_may_go(
    daemon: Daemon, fake: FakeNotion
) -> None:
    ids = _ids(fake)
    write_id = _lost(daemon, fake, [ids[2], ids[3]], times=1)

    said = _refused(daemon, write_id)
    assert "did not stand at the end of their parent" in said, said
    assert said.endswith(f"; {late_words(write_id, ids[3])}"), said


def test_a_healthy_delete_no_revert_brings_back_names_none(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id = _delete(daemon, [_ids(fake)[1]])["write_id"]

    assert _refused(daemon, write_id).endswith(
        "then bring back from the page history in Notion what is left of the delete")


def test_a_delete_whose_last_block_is_left_standing_names_each_block_that_may_go(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The last holds a page now: it is not sent to the trash again, and the first stood before."""
    ids = _ids(fake)
    fake.fail(DELETES, 503, 1, method="DELETE")
    write_id = _lost(daemon, fake, [ids[3], ids[4]])
    _puts(fake, ids[4], "child_page", "in it")()

    said = _refused(daemon, write_id)
    assert f"did not stand at the end of their parent ({ids[3]})" in said, said
    assert said.endswith(f"; {late_words(write_id, ids[3], ids[4])}"), said


def _one_of(write_id: int, *block_ids: str, each: str = "") -> str:
    """What is said of the one request a stopped daemon had sent last, of a block not known."""
    return late_words(write_id, "{}").replace("block {}", f"{each}one of blocks "
                                              f"{', '.join(block_ids)}")


def test_a_stopped_delete_names_each_block_its_last_request_may_have_been_for(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    """The second went, and a person brought it back; the third is on its way: by the row it may
    be either."""
    ids = _ids(fake)
    d, write_id = _killed(started, short_dir, fake, "DELETE", DELETES, 3, False,
                          op="delete_blocks", block_ids=[ids[4], ids[3], ids[2]])
    _back(fake, ids[3])

    assert _said(d, write_id) == [_one_of(write_id, ids[3], ids[2])] * 3


def test_a_stopped_delete_names_a_block_late_beside_those_its_last_request_may_be_for(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    ids = _ids(fake)
    fake.fail(DELETES, 503, 1, method="DELETE")
    d, write_id = _killed(started, short_dir, fake, "DELETE", DELETES, 3, False, op="delete_blocks",
                          block_ids=[ids[4], ids[3], ids[2], ids[1]])
    _back(fake, ids[3])
    left = [b for b in ids[3:0:-1] if b in fake.block_ids(P1)]

    told = _one_of(write_id, *left, each=f"block {ids[4]} and ").replace(
        "one more request", "more requests").replace("if it went", "if one went")
    assert _said(d, write_id) == [told] * 3


def test_a_delete_that_broke_at_its_first_request_names_that_block_alone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No request went for the one after it, and none is on its way once the first is there."""
    ids = _ids(fake)

    def broke(_block_id: str) -> dict:
        raise ValueError("not of Notion")

    with monkeypatch.context() as patched:
        patched.setattr(daemon.client, "delete_block", broke)
        write_id = _delete(daemon, [ids[4], ids[3]])["write_id"]
    assert _row(daemon, write_id)["state"] == "unknown"

    assert _refused(daemon, write_id).endswith(
        f"nothing to revert; revert it again if block {ids[4]} goes to the trash: the answer to "
        "that was lost")
    fake._trash_block(ids[4])
    assert _said(daemon, write_id) == ["", "", ""]


def test_a_delete_stopped_with_nothing_sent_and_closed_by_an_older_version_names_no_block(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """That one read the body though the row says that no request went: a person had deleted one of
    the blocks, which it took for a part of the delete."""
    ids = _ids(fake)
    write_id = _delete(daemon, [ids[4], ids[3]])["write_id"]
    _back(fake, ids[3])
    _alter(daemon, write_id, lambda after: after.update(
        trashed_ids=[ids[4]], left=[ids[3]], unsent=True))
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET state = 'failed', reason = 'daemon_stopped', version_after = ? "
            "WHERE id = ?", (daemon.read_ok()["body_version"], write_id))

    assert _said(daemon, write_id) == ["", "", ""]
