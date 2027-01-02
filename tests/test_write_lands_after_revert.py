"""A write whose answer was lost, or whose daemon was stopped, and whose request lands only after
its revert was asked for: the revert that found nothing of it says so, and closes nothing.

What is not known is not said to have failed. The row goes `failed` `not_landed` by one thing
alone, that it says itself that no request went. Every id and text is invented.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append
from test_body import block
from test_delete_blocks import _delete
from test_read_body import _put
from test_write_killed_body import APPENDS, TEXT, _five, _killed, _sent, _undone
from test_write_stopped import _restart, _row, _stopped_after_patch, started  # noqa: F401

from trove import db

SO_FAR = "did not land so far, or was undone since"
HISTORY = "bring it back from the page history in Notion"
MORE = "one more request of write {} may land yet"


def _lost_append(daemon: Daemon, fake: FakeNotion, markdown: str = "x\n", after: int = 0) -> int:
    """An append whose request after the first `after` lost its answer and has not landed."""
    _put(fake, P1, [block("paragraph", "kept")])
    fake.fail(APPENDS, 503, 9, method="PATCH", after=after)
    lost = _append(daemon, markdown)
    fake.clear_failures()
    assert lost["code"] == "outcome_unknown", lost
    daemon.mark = len(fake.requests)
    return int(lost["write_id"])


def _nothing_so_far(d: Daemon, write_id: int) -> str:
    """Two reverts asked for as a dry run and two in earnest: each is refused, sends nothing and
    leaves the row as it is. The refusal, one of all."""
    row, said = _row(d, write_id), set()
    assert row["state"] == "unknown", row
    for dry_run in (True, False, True, False):
        answer = d.revert(write_id, profile="wide", dry_run=dry_run)
        assert answer["code"] == "invalid_value" and SO_FAR in answer["error"], answer
        assert _row(d, write_id) == row
        said.add(answer["error"])
    assert _sent(d) == [] and len(said) == 1, said
    return said.pop()


def _told_by_hand(d: Daemon, write_id: int) -> None:
    """The blocks of the append came: which they are the row does not know, and says so."""
    answer = d.revert(write_id, profile="wide")
    assert answer["code"] == "invalid_value" and _sent(d) == [], answer
    assert f"write {write_id} is unknown: it may or may not have landed" in answer["error"]
    assert "read_body with_ids, then delete_blocks" in answer["error"], answer
    assert "nothing to revert" not in answer["error"], answer
    assert _row(d, write_id)["state"] == "unknown"


def _lands(fake: FakeNotion, *texts: str) -> list[dict]:
    """The blocks `texts` come to the end of the page, as by a request on its way."""
    new = [block("paragraph", text) for text in texts]
    fake.put_children(P1, [*fake._children[P1], *new])
    return new


def test_an_append_whose_answer_was_lost_is_not_closed_and_is_told_once_it_lands(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id = _lost_append(daemon, fake)

    said = _nothing_so_far(daemon, write_id)
    assert "its blocks may come yet" in said and "read_body before the next write" in said, said

    _lands(fake, "x")
    _told_by_hand(daemon, write_id)
    assert daemon.read_ok()["markdown"] == "kept\n\nx\n"


def test_an_append_stopped_at_its_first_request_is_not_closed_and_is_told_once_it_lands(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    d, write_id = _killed(started, short_dir, fake, "PATCH", APPENDS, 1, False,
                          op="append_body", markdown="x\n")
    d.mark = len(fake.requests)
    _nothing_so_far(d, write_id)

    d = _restart(started, short_dir, fake)
    d.mark = len(fake.requests)
    _nothing_so_far(d, write_id)
    _lands(fake, "x")

    _told_by_hand(d, write_id)


def test_an_append_that_landed_and_was_deleted_by_hand_is_not_closed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id = _lost_append(daemon, fake)
    came = _lands(fake, "x")
    _told_by_hand(daemon, write_id)

    fake._trash_block(came[0]["id"])

    _nothing_so_far(daemon, write_id)


@pytest.mark.parametrize("hours", [-3, 24], ids=["set back", "a day later"])
def test_no_clock_closes_a_write_that_may_land(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, hours: int
) -> None:
    write_id = _lost_append(daemon, fake)
    before = _nothing_so_far(daemon, write_id)
    now = db.now_utc() + timedelta(hours=hours)
    monkeypatch.setattr(db, "now_utc", lambda: now)

    assert _nothing_so_far(daemon, write_id) == before


def test_a_delete_stopped_at_its_first_request_is_reverted_once_it_lands(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    ids = [b["id"] for b in _five(fake)]
    before = started[-1].read_ok()["markdown"]
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 1, False,
                          op="delete_blocks", block_ids=[ids[4], ids[3]])
    d.mark = len(fake.requests)

    said = _nothing_so_far(d, write_id)
    assert said.endswith(
        f"; revert it again if block {ids[4]} goes to the trash; if block {ids[3]} goes there, "
        f"{HISTORY}: the answer to the last request sent for these was lost"), said

    fake._trash_block(ids[4])
    _undone(d, write_id)

    assert d.read_ok()["markdown"] == before and fake.block_ids(P1) == ids


def test_the_block_on_its_way_is_named_past_one_someone_brought_back(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    """The first went and was brought back by hand, the second is on its way: by the row it may be
    either. What is said of each is what comes of it once it is there."""
    blocks = _five(fake)
    ids = [b["id"] for b in blocks]
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 2, False,
                          op="delete_blocks", block_ids=[ids[4], ids[3]])
    fake.put_children(P1, blocks)
    d.mark = len(fake.requests)

    said = _nothing_so_far(d, write_id)
    assert f"if block {ids[3]} goes there, {HISTORY}" in said, said

    fake._trash_block(ids[3])
    answer = d.revert(write_id, profile="wide")
    assert "did not stand at the end of their parent" in answer["error"], answer


def test_the_block_whose_answer_was_lost_is_named_alone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its row tells which it is: no request went for those after it."""
    ids = [b["id"] for b in _five(fake)]
    fake.fail(r"^/v1/blocks/[^/]+$", 503, 9, method="DELETE")
    write_id = _delete(daemon, [ids[4], ids[3], ids[2]])["write_id"]
    fake.clear_failures()
    daemon.mark = len(fake.requests)

    assert _nothing_so_far(daemon, write_id).endswith(
        f"nothing to revert; revert it again if block {ids[4]} goes to the trash: the answer to "
        "that was lost")


def test_several_blocks_no_revert_brings_back_are_named_together(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    ids = [b["id"] for b in _five(fake)]
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 1, False,
                          op="delete_blocks", block_ids=ids[:2])
    d.mark = len(fake.requests)

    assert f"; if one of blocks {ids[0]}, {ids[1]} goes to the trash, {HISTORY}: the answer" \
        in _nothing_so_far(d, write_id)


@pytest.mark.parametrize("how", ["lost", "stopped"])
def test_a_block_no_revert_brings_back_is_not_said_to_be_one_for_it(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, how: str  # noqa: F811
) -> None:
    """It stands among others: Notion brings a block out of the trash to the end."""
    ids = [b["id"] for b in _five(fake)]
    if how == "lost":
        d = started[-1]
        fake.fail(r"^/v1/blocks/[^/]+$", 503, 9, method="DELETE")
        write_id = _delete(d, [ids[1]])["write_id"]
        fake.clear_failures()
    else:
        d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 1, False,
                              op="delete_blocks", block_ids=[ids[1]])
    d.mark = len(fake.requests)

    said = _nothing_so_far(d, write_id)
    assert said.endswith(f"nothing to revert; if block {ids[1]} goes to the trash, {HISTORY}: the "
                         "answer to that was lost"), said

    fake._trash_block(ids[1])
    answer = d.revert(write_id, profile="wide")
    assert "did not stand at the end of their parent" in answer["error"], answer


def test_a_delete_all_of_which_was_found_in_the_trash_and_brought_back_by_hand_is_not_closed(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    """Its row names no block left, as a revert that did not read them all leaves it."""
    blocks = _five(fake)
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 1, True,
                          op="delete_blocks", block_ids=[blocks[4]["id"]])
    with d.conn:
        d.conn.execute("UPDATE writes SET after_json = json_set(after_json, '$.trashed_ids', "
                       "json_extract(after_json, '$.left'), '$.left', json('[]')) WHERE id = ?",
                       (write_id,))
    fake.put_children(P1, blocks)
    d.mark = len(fake.requests)

    assert _nothing_so_far(d, write_id).endswith("nothing to revert")


def test_a_delete_stopped_before_any_request_went_is_closed(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    """Its row says so itself (`unsent`): the one thing that closes it."""
    ids = [b["id"] for b in _five(fake)]
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 1, False,
                          op="delete_blocks", block_ids=ids[3:])
    with d.conn:
        d.conn.execute("UPDATE writes SET after_json = json_set(after_json, '$.unsent', "
                       "json('true')) WHERE id = ?", (write_id,))

    answer = d.revert(write_id, profile="wide")

    assert answer["code"] == "invalid_value", answer
    assert f"write {write_id} did not land, or was undone since: nothing of it stands; " \
        "nothing to revert" in answer["error"], answer
    row = _row(d, write_id)
    assert (row["state"], row["reason"]) == ("failed", "not_landed"), row


@pytest.mark.parametrize("op", ["append_body", "delete_blocks"])
def test_a_write_stopped_as_it_read_the_body_is_closed(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    """No request of it went, whatever came of the body since: there is nothing to look for."""
    ids = [b["id"] for b in _five(fake)]
    asked = {"markdown": "x\n"} if op == "append_body" else {"block_ids": ids[3:]}
    d, write_id = _killed(started, short_dir, fake, "GET", APPENDS, 1, False, op=op, **asked)
    _lands(fake, "someone else's")
    d.mark = len(fake.requests)

    answer = d.revert(write_id, profile="wide")

    assert answer["code"] == "invalid_value" and _sent(d) == [], answer
    assert f"write {write_id} did not land" in answer["error"], answer
    assert "nothing to revert" in answer["error"] and "by hand" not in answer["error"], answer
    row = _row(d, write_id)
    assert (row["state"], row["reason"]) == ("failed", "not_landed"), row


def test_the_refusal_says_that_it_stays_once_the_blocks_were_taken_out_by_hand(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Beside a block of someone's no body tells a revert that it is done: the first says so."""
    write_id = _lost_append(daemon, fake)
    came = _lands(fake, "x", "a person's")
    first = daemon.revert(write_id, profile="wide")["error"]
    assert "then there is nothing more to revert, and a revert again is refused all the same" \
        in first, first

    fake._trash_block(came[0]["id"])

    assert daemon.read_ok()["markdown"] == "kept\n\na person's\n"
    assert daemon.revert(write_id, profile="wide")["error"] == first


def test_a_delete_of_an_older_version_is_not_told_as_an_append(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its row does not say where its blocks stood: it wrote none to take out by hand."""
    ids = [b["id"] for b in _five(fake)]
    fake.fail(r"^/v1/blocks/[^/]+$", 503, 9, method="DELETE")
    write_id = _delete(daemon, ids[3:])["write_id"]
    fake.clear_failures()
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = json_remove(after_json, '$.siblings') "
                            "WHERE id = ?", (write_id,))

    said = daemon.revert(write_id, profile="wide")["error"]

    assert "look at the page first and write what it should hold; then there is nothing more to " \
        "revert" in said and "delete_blocks" not in said, said


# -- a part of it landed, and the last request is on its way ------------------------------


def _warned_all_along(d: Daemon, write_id: int) -> list[str]:
    """The warning of each of the reverts it takes to take the write back."""
    said = []
    for _ in range(5):
        answer = d.revert(write_id, profile="wide")
        assert answer["ok"] is True, answer
        said.append(answer.get("warning") or "")
        if not answer["left"]:
            return said
    raise AssertionError(answer)


def test_the_revert_of_an_append_whose_second_request_may_land_says_so(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id = _lost_append(daemon, fake, TEXT, after=1)
    assert json.loads(_row(daemon, write_id)["after_json"])["written"] == 100

    said = _warned_all_along(daemon, write_id)

    assert daemon.read_ok()["markdown"] == "kept\n"
    for warning in said:
        assert MORE.format(write_id) in warning, warning
        assert "read_body before the next write" in warning, warning


def test_the_revert_of_an_append_stopped_at_its_second_request_says_so(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    d, write_id = _killed(started, short_dir, fake, "PATCH", APPENDS, 2, False,
                          op="append_body", markdown=TEXT)

    assert all(MORE.format(write_id) in said for said in _warned_all_along(d, write_id))


def test_the_revert_of_a_delete_stopped_after_its_first_request_names_those_that_may_go(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    """The second, or the third, the second gone and brought back by hand: the row is the same."""
    ids = [b["id"] for b in _five(fake)]
    before = started[-1].read_ok()["markdown"]
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 2, False,
                          op="delete_blocks", block_ids=[ids[4], ids[3], ids[2]])

    said = _warned_all_along(d, write_id)

    assert d.read_ok()["markdown"] == before
    for warning in said:
        assert MORE.format(write_id) in warning and "page history" in warning, warning
        assert f"send one of blocks {ids[3]}, {ids[2]} to the trash" in warning, warning


def test_the_revert_of_a_write_that_left_nothing_on_its_way_says_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Whole, or refused by Notion in words part way: no request of it can land."""
    ids = [b["id"] for b in _five(fake)]
    whole = _append(daemon, "x\n")
    assert all(said == "" for said in _warned_all_along(daemon, whole["write_id"]))
    gone = _delete(daemon, [ids[4], ids[3]])
    assert all(said == "" for said in _warned_all_along(daemon, gone["write_id"]))

    fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error")
    part = _append(daemon, TEXT)
    fake.clear_failures()
    assert part["code"] == "partial_write", part
    assert all(said == "" for said in _warned_all_along(daemon, part["write_id"]))

    fake.fail(r"^/v1/blocks/[^/]+$", 400, 1, method="DELETE", after=1, code="validation_error")
    part = _delete(daemon, [ids[4], ids[3]])
    fake.clear_failures()
    assert part["code"] == "partial_write", part
    assert all(said == "" for said in _warned_all_along(daemon, part["write_id"]))


# -- the values of a page -----------------------------------------------------------------


def test_an_update_stopped_as_its_request_went_is_not_closed_and_is_told_once_it_lands(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    write_id = _stopped_after_patch(started[-1], 42)
    fake.page(P1)["properties"]["Amount"]["number"] = 1  # as before the write
    d = _restart(started, short_dir, fake)
    d.mark = len(fake.requests)

    said = _nothing_so_far(d, write_id)
    assert "look at the page before the next write" in said, said

    fake.page(P1)["properties"]["Amount"]["number"] = 42
    answer = d.revert(write_id, profile="wide")
    assert answer["code"] == "invalid_value" and "may have landed" in answer["error"], answer
    assert "nothing to revert" not in answer["error"] and _sent(d) == [], answer
