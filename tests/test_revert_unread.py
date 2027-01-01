"""The revert of a write that landed, the body after it not read: Notion failed that
read, so the row of the write says `unknown` for the body it left, and keeps what
tells that body (`left_as`). The revert reads the body then: it goes on from the body
the write left, and from any other is `version_conflict`, nothing sent.

- `append_body` and `replace_body`, one that failed part way too; the revert of a
  `replace_body` broken off where it read back the body before.
- `create_page`: its page goes to the trash.
- A body that was read and is another, and a write whose answer was lost, keep none.

Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append
from test_body import block
from test_delete_blocks import _delete
from test_read_body import _put
from test_replace_body import _replace
from test_revert_append_put_back import _past_keep
from test_update_block import _update
from test_write_trash_revert import PROFILES_2

from trove import body, write_protocol
from trove.catalog import Catalog
from trove.sync import body_read
from trove.sync.write_journal import trim_past_keep

BODY = f"^/v1/blocks/{P1}/children"
ANY_BODY = r"^/v1/blocks/[^/]+/children"
LONG = "\n\n".join(f"p{n}" for n in range(150)) + "\n"  # two requests
NOT_LEFT = ("the body is not the one write {id} left: it could not be read then, and someone "
            "edited it since, or Notion keeps the text in another form; nothing was written; ")
NOT_KNOWN = ("the body write {id} left is not known: it could not be read then, or was not as "
             "the write leaves it, so whether it has changed since is not known either; "
             "nothing was written; ")


@pytest.fixture
def daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(PROFILES_2)
    yield d
    d.close()


def _paragraphs(fake: FakeNotion, *words: str) -> None:
    _put(fake, P1, [block("paragraph", w) for w in words])


def _unread(fake: FakeNotion, call: Callable[[], dict], *, reads: int = 1,
            path: str = BODY) -> dict:
    """The call, with each read of the body after the first `reads` refused."""
    fake.fail(path, 401, 99, method="GET", after=reads)
    answer = call()
    fake.clear_failures()
    return answer


def _row(daemon: Daemon, write_id: int) -> dict:
    return next(r for r in daemon.writes() if r["id"] == write_id)


def _after(daemon: Daemon, write_id: int) -> dict:
    return json.loads(_row(daemon, write_id)["after_json"])


def _markdown(daemon: Daemon) -> str:
    return daemon.read_ok()["markdown"]


def _version(daemon: Daemon, pid: str = P1) -> str:
    return daemon.read_ok(pid)["body_version"]


def _write(daemon: Daemon, op: str, version: str) -> dict:
    if op == "append_body":
        return _append(daemon, "x\n\n- y\n\n  - z\n", expected_body_version=version)
    return _replace(daemon, "**x** http://e.example\n\n1. y\n", expected_body_version=version)


def _refused(daemon: Daemon, write_id: int, **extra: Any) -> str:
    """What the revert says, `version_conflict` with nothing but reads sent."""
    daemon.mark = len(daemon.fake.requests)
    answer = daemon.revert(write_id, **extra)
    assert answer["code"] == "version_conflict", answer
    assert daemon.sent() == []
    return answer["error"].removeprefix("version_conflict: ")


# -- an append_body and a replace_body ----------------------------------------


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_write_whose_body_was_not_read_after_is_reverted(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _paragraphs(fake, "kept", "k2")
    before, version = _markdown(daemon), _version(daemon)

    done = _unread(fake, lambda: _write(daemon, op, version))

    assert done["ok"] and done["body_version"] is None and "warning" not in done, done
    assert _row(daemon, done["write_id"])["version_after"] == "unknown"
    left = _version(daemon)
    assert daemon.revert(done["write_id"], dry_run=True)["ok"]
    assert _version(daemon) == left
    back = daemon.revert(done["write_id"])
    assert back["ok"], back
    assert _markdown(daemon) == before
    # What the revert learnt of the body the write left is kept.
    assert _row(daemon, done["write_id"])["version_after"] == left


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_write_whose_body_was_not_read_after_then_an_edit_is_not_reverted(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    _paragraphs(fake, "kept", "k2")
    version = _version(daemon)
    done = _unread(fake, lambda: _write(daemon, op, version))
    assert _append(daemon, "mine\n")["ok"]

    for dry_run in (True, False):
        error = _refused(daemon, done["write_id"], dry_run=dry_run)

        assert error.startswith(NOT_LEFT.format(id=done["write_id"])), error
        if op == "append_body":
            made = _after(daemon, done["write_id"])["made"]
            assert "to trash by hand" in error and ", ".join(made) in error
        else:
            assert f"the body before is in 'before' of write {done['write_id']}" in error
        assert _row(daemon, done["write_id"])["version_after"] == "unknown"


SET_BACK = ("which did not hold it; set the list to start at 1 in numbers in Notion, call again, "
            "and set it back; nothing was written")


@pytest.mark.parametrize("call", [_append, _replace], ids=["append_body", "replace_body"])
def test_a_list_counted_from_elsewhere_since_the_body_was_not_read_is_told_the_way_that_goes(
    daemon: Daemon, fake: FakeNotion, call: Callable[..., dict]
) -> None:
    _paragraphs(fake, "kept", "k2")
    before, version = _markdown(daemon), _version(daemon)
    done = _unread(fake, lambda: call(daemon, "1. y\n", expected_body_version=version))
    assert done["ok"] and done["body_version"] is None, done
    listed = fake._children[P1][-1]["numbered_list_item"]
    listed["list_start_index"] = 4

    for dry_run in (True, False):
        assert _refused(daemon, done["write_id"], dry_run=dry_run).endswith(SET_BACK)

    del listed["list_start_index"]
    assert daemon.revert(done["write_id"])["ok"] is True
    assert _markdown(daemon) == before


def test_so_is_that_of_an_append_with_the_answer_to_its_last_request_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _paragraphs(fake, "kept")
    before, version = _markdown(daemon), _version(daemon)
    fake.fail(BODY, 502, 1, method="PATCH", after=1)
    lost = _unread(fake, lambda: _append(daemon, f"1. y\n\n{LONG}",
                                         expected_body_version=version))
    assert lost["code"] == "outcome_unknown", lost
    listed = fake._children[P1][1]["numbered_list_item"]
    listed["list_start_index"] = 4
    held, sent = _row(daemon, lost["write_id"]), sum(q[0] != "GET" for q in fake.requests)

    for dry_run in (True, False):
        assert _refused(daemon, lost["write_id"], dry_run=dry_run).endswith(SET_BACK)

    assert sum(q[0] != "GET" for q in fake.requests) == sent and _row(daemon, lost["write_id"]) == held
    del listed["list_start_index"]
    assert daemon.revert(lost["write_id"])["ok"] is True
    assert _markdown(daemon) == before


def test_a_list_counted_from_elsewhere_beside_a_block_put_anew_is_told_the_way_by_hand(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """With the list set back the revert would not find by its id the block it is to trash."""
    _paragraphs(fake, "kept")
    version = _version(daemon)
    done = _unread(fake, lambda: _append(daemon, "1. y\n\nmine\n",
                                         expected_body_version=version))
    made = _after(daemon, done["write_id"])["made"]
    fake._children[P1][-2]["numbered_list_item"]["list_start_index"] = 4
    fake.put_children(P1, [*fake._children[P1][:-1], block("paragraph", "mine")])

    for dry_run in (True, False):
        said = _refused(daemon, done["write_id"], dry_run=dry_run)
        assert "set the list" not in said and "to trash by hand" in said, said
        assert ", ".join(made) in said, said


def test_so_is_such_a_list_beside_a_block_put_anew_where_the_last_answer_was_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _paragraphs(fake, "kept")
    version = _version(daemon)
    fake.fail(BODY, 502, 1, method="PATCH", after=1)
    lost = _unread(fake, lambda: _append(daemon, f"1. y\n\n{LONG}",
                                         expected_body_version=version))
    assert lost["code"] == "outcome_unknown", lost
    _kept, listed, first, *rest = fake._children[P1]
    listed["numbered_list_item"]["list_start_index"] = 4
    fake.put_children(P1, [_kept, listed, block("paragraph", "p0"), *rest])
    assert first["id"] in _after(daemon, lost["write_id"])["made"]

    for dry_run in (True, False):
        daemon.mark = len(fake.requests)
        said = daemon.revert(lost["write_id"], dry_run=dry_run)
        assert (said["code"], daemon.sent()) == ("invalid_value", []), said
        assert "set the list" not in said["error"] and "by hand" in said["error"], said


@pytest.mark.parametrize("call", [_append, _replace], ids=["append_body", "replace_body"])
def test_a_write_that_failed_part_way_its_body_not_read_after_is_reverted(
    daemon: Daemon, fake: FakeNotion, call: Callable[..., dict]
) -> None:
    _paragraphs(fake, "kept")
    before, version = _markdown(daemon), _version(daemon)
    fake.fail(BODY, 401, 99, method="PATCH", after=1)
    failed = _unread(fake, lambda: call(daemon, LONG, expected_body_version=version))
    assert failed["code"] == "partial_write", failed

    back = daemon.revert(failed["write_id"])

    assert back["ok"], back
    assert _markdown(daemon) == before


def test_blocks_put_back_with_the_body_not_read_after_are_taken_out_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The revert of the revert of an append puts its blocks back by an append."""
    _paragraphs(fake, "kept")
    before = _markdown(daemon)
    gone = daemon.revert(_append(daemon, "x\n")["write_id"])
    back = _unread(fake, lambda: daemon.revert(gone["write_id"]))
    assert back["ok"] and back["body_version"] is None, back

    again = daemon.revert(back["write_id"])

    assert again["ok"], again
    assert _markdown(daemon) == before


def test_a_body_not_read_at_the_revert_either_is_a_failure_to_call_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _paragraphs(fake, "kept")
    before, version = _markdown(daemon), _version(daemon)
    done = _unread(fake, lambda: _append(daemon, "x\n", expected_body_version=version))
    held = _row(daemon, done["write_id"])

    broke = _unread(fake, lambda: daemon.revert(done["write_id"]), reads=0)

    assert broke["code"] == "notion_error", broke
    assert _row(daemon, done["write_id"]) == held
    assert daemon.revert(done["write_id"])["ok"]
    assert _markdown(daemon) == before


def test_an_append_whose_last_request_landed_with_its_answer_lost_has_no_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its row tells the body the first of its two requests left, and the body is another."""
    _paragraphs(fake, "kept")
    version = _version(daemon)
    fake.fail(BODY, 502, 1, method="PATCH", after=1, applied=True)
    lost = _unread(fake, lambda: _append(daemon, LONG, expected_body_version=version))
    assert lost["code"] == "outcome_unknown", lost
    assert "left_as" in _after(daemon, lost["write_id"])

    answer = daemon.revert(lost["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert f"write {lost['write_id']} is unknown" in answer["error"]


def test_a_body_read_after_and_not_the_one_left_keeps_nothing_to_tell_it_by(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _paragraphs(fake, "kept")
    version = _version(daemon)

    def edited() -> None:
        fake.put_children(P1, [*fake._children[P1], block("paragraph", "mine")])

    fake.fail(BODY, 503, 1, method="GET", after=1, then=edited)
    done = _append(daemon, "x\n", expected_body_version=version)

    assert done["ok"] and "someone edited it" in done["warning"], done
    assert "left_as" not in _after(daemon, done["write_id"])
    assert daemon.revert(done["write_id"])["code"] == "version_conflict"


def test_past_the_keep_a_write_whose_body_was_not_read_after_has_no_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _paragraphs(fake, "kept")
    version = _version(daemon)
    fake.fail(BODY, 401, 99, method="PATCH", after=1)
    failed = _unread(fake, lambda: _append(daemon, LONG, expected_body_version=version))
    assert "left_as" in _after(daemon, failed["write_id"])

    assert trim_past_keep(daemon.conn, "9999-01-01T00:00:00.000Z", "2026-10-17T07:00:00.000Z")

    assert "left_as" not in _after(daemon, failed["write_id"])
    answer = daemon.revert(failed["write_id"])
    assert answer["code"] == "invalid_value", answer
    assert f"journal row {failed['write_id']} past writes_keep_days" in answer["error"]


def test_the_journal_as_answered_does_not_show_what_tells_the_body(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _paragraphs(fake, "kept")
    version = _version(daemon)
    done = _unread(fake, lambda: _append(daemon, "x\n", expected_body_version=version))
    kept = _after(daemon, done["write_id"])
    assert "left_as" in kept

    catalog = Catalog(daemon.settings, now=lambda: datetime.now(UTC))
    (row,) = catalog.answer().writes(None, None, None, 1, row_id=done["write_id"])

    assert row["after"] == {k: v for k, v in kept.items() if k != "left_as"}


# -- the revert of a replace_body, broken off at the read of the body before --


def _broken_off(daemon: Daemon, fake: FakeNotion) -> tuple[int, dict, str]:
    """A replace_body, the answer of its revert that wrote the body before and could
    not read it back, and that body."""
    _paragraphs(fake, "a", "b", "c")
    before = _markdown(daemon)
    done = _replace(daemon, "new\n\nmore\n")
    assert done["ok"], done
    broke = _unread(fake, lambda: daemon.revert(done["write_id"]))
    assert broke["code"] == "partial_write", broke
    return done["write_id"], broke, before


def test_a_revert_that_did_not_read_back_the_body_before_goes_on_by_trashes_alone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, broke, before = _broken_off(daemon, fake)
    assert f"revert write {write_id} again to trash them" in broke["error"], broke
    daemon.mark = len(fake.requests)

    again = daemon.revert(write_id)

    assert again["ok"] and again["left"] == [], again
    assert [m for m, _p in daemon.sent()] == ["DELETE", "DELETE"]
    assert _markdown(daemon) == before
    forth = daemon.revert(again["write_id"])
    assert forth["ok"], forth
    assert _markdown(daemon) == "new\n\nmore\n"


def test_a_revert_reads_back_the_body_before_twice_at_most(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _paragraphs(fake, "a", "b")
    done = _replace(daemon, "new\n")
    daemon.mark = len(fake.requests)

    _unread(fake, lambda: daemon.revert(done["write_id"]))

    reads = [p for m, p in daemon.since_mark()
             if m == "GET" and p.startswith(f"/v1/blocks/{P1}/children")]
    assert len(reads) == 3, reads  # the body before the write, then the two


def test_an_edit_after_the_body_before_was_not_read_back_is_not_trashed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, broke, _before = _broken_off(daemon, fake)
    assert _append(daemon, "mine\n")["ok"]

    error = _refused(daemon, write_id)

    by = broke["write_id"]
    assert error.startswith(
        NOT_LEFT.format(id=by)
        + f"write {by}, a revert of write {write_id} broken off, left all of the body before at "
        "the end of the page, to trash with the blocks that stood before it: the body before is "
        f"in 'before' of write {write_id} "), error


@pytest.mark.parametrize("beside", [False, True], ids=["alone", "beside a block put anew"])
def test_a_list_counted_from_elsewhere_after_the_body_before_was_not_read_back_is_told_one_way(
    daemon: Daemon, fake: FakeNotion, beside: bool
) -> None:
    """With the list set back the revert goes on, but where it would not find by its id a block
    it is to trash: the body but for the list is the one it left then too."""
    _put(fake, P1, [block("numbered_list_item", "a"), block("paragraph", "b")])
    before = _markdown(daemon)
    write_id = _replace(daemon, "new\n\nmore\n")["write_id"]
    broke = _unread(fake, lambda: daemon.revert(write_id))
    assert broke["code"] == "partial_write", broke
    left = _after(daemon, broke["write_id"])["left"]
    assert left == fake.block_ids(P1)[:2], broke
    listed = fake._children[P1][2]["numbered_list_item"]
    listed["list_start_index"] = 4
    if beside:
        first, _more, *back = fake._children[P1]
        fake.put_children(P1, [first, block("paragraph", "more"), *back])

    for dry_run in (True, False):
        said = _refused(daemon, write_id, dry_run=dry_run)
        assert said.endswith(SET_BACK) is not beside, said
        assert ("to trash with the blocks that stood before it" in said) is beside, said

    del listed["list_start_index"]
    if beside:
        assert "moved or trashed" in _refused(daemon, write_id)
    else:
        assert daemon.revert(write_id)["ok"] is True
        assert _markdown(daemon) == before


def test_a_revert_that_did_not_read_back_the_body_before_is_itself_reverted(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _write_id, broke, _before = _broken_off(daemon, fake)

    back = daemon.revert(broke["write_id"])

    assert back["ok"], back
    assert _markdown(daemon) == "new\n\nmore\n"


def _part_broken_off(daemon: Daemon, fake: FakeNotion) -> tuple[int, dict, str]:
    """As `_broken_off`, where only a part of the body before was written."""
    _paragraphs(fake, *(f"p{n}" for n in range(102)))
    before = _markdown(daemon)
    done = _replace(daemon, "new\n")
    fake.fail(BODY, 401, 99, method="PATCH", after=1)
    broke = _unread(fake, lambda: daemon.revert(done["write_id"]))
    assert broke["code"] == "partial_write", broke
    return done["write_id"], broke, before


def test_a_revert_that_wrote_a_part_of_the_body_before_and_did_not_read_it_goes_on(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, broke, before = _part_broken_off(daemon, fake)
    assert f"revert write {write_id} again to write the body before back anew" \
        in broke["error"], broke

    answer = daemon.revert(write_id)
    while answer["ok"] and answer["left"]:
        answer = daemon.revert(write_id)

    assert answer["ok"], answer
    assert _markdown(daemon) == before


def test_a_part_of_the_body_before_not_read_then_an_edit_is_called_a_part(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, broke, _before = _part_broken_off(daemon, fake)
    assert _append(daemon, "mine\n")["ok"]

    error = _refused(daemon, write_id)

    assert (f"write {broke['write_id']}, a revert of write {write_id} broken off, left a part "
            "of the body before at the end of the page") in error, error


# -- a create_page ------------------------------------------------------------


def _made_unread(daemon: Daemon, fake: FakeNotion, body: str = "One.\n\n- two\n"
                 ) -> tuple[int, str]:
    """A page made with a body that could not be read after."""
    made = _unread(fake, lambda: daemon.call(
        op="create_page", profile="keeper", parent={"collection": "example_db"},
        properties={"Name": "Made", "Amount": 1}, body=body),
        reads=0, path=ANY_BODY)
    assert made["ok"], made
    assert _after(daemon, made["write_id"])["body_version"] == "unknown"
    return made["write_id"], made["id"]


def test_a_page_made_with_its_body_not_read_after_goes_to_the_trash(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, pid = _made_unread(daemon, fake)
    held, body_version = _row(daemon, write_id)["version_after"], _version(daemon, pid)

    dry = daemon.revert(write_id, profile="keeper", dry_run=True)
    assert dry["ok"] and not fake.page(pid)["in_trash"], dry
    back = daemon.revert(write_id, profile="keeper")

    assert back["ok"], back
    assert fake.page(pid)["in_trash"]
    # The version of the row is that of the fields: the body has its own.
    assert _row(daemon, write_id)["version_after"] == held
    assert _after(daemon, write_id)["body_version"] == body_version


def test_a_page_made_with_its_body_not_read_after_then_edited_stays(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, pid = _made_unread(daemon, fake)
    fake.put_children(pid, [*fake._children[pid], block("paragraph", "mine")])

    for dry_run in (True, False):
        assert _refused(daemon, write_id, profile="keeper", dry_run=dry_run) == (
            NOT_LEFT.format(id=write_id) + f"to trash it all the same, trash_page page_id={pid} "
            "with expected_version from query")
    assert not fake.page(pid)["in_trash"]
    assert _after(daemon, write_id)["body_version"] == "unknown"


def test_a_page_made_whose_list_is_counted_from_elsewhere_since_is_told_the_way_that_goes(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, pid = _made_unread(daemon, fake, "1. one\n")
    listed = fake._children[pid][0]["numbered_list_item"]
    listed["list_start_index"] = 4

    assert _refused(daemon, write_id, profile="keeper").endswith(SET_BACK)

    del listed["list_start_index"]
    assert daemon.revert(write_id, profile="keeper")["ok"] is True
    assert fake.page(pid)["in_trash"]


def test_a_page_made_whose_body_is_not_read_at_the_revert_either_stays_for_a_call_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, pid = _made_unread(daemon, fake)
    held = _row(daemon, write_id)

    broke = _unread(fake, lambda: daemon.revert(write_id, profile="keeper"), reads=0,
                    path=ANY_BODY)

    assert broke["code"] == "notion_error", broke
    assert _row(daemon, write_id) == held and not fake.page(pid)["in_trash"]
    assert daemon.revert(write_id, profile="keeper")["ok"]
    assert fake.page(pid)["in_trash"]


# -- the writes that keep nothing to tell their body by -------------------------


def test_the_revert_of_an_update_block_whose_body_after_is_not_known_says_so(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _paragraphs(fake, "one")
    (held,) = fake._children[P1]
    done = _update(daemon, held["id"], "two")
    daemon.conn.execute("UPDATE writes SET version_after = 'unknown' WHERE id = ?",
                        (done["write_id"],))
    daemon.conn.commit()

    assert _refused(daemon, done["write_id"]) == (
        NOT_KNOWN.format(id=done["write_id"])
        + f"to put it back by hand, read_body, then update_block block {held['id']} with 'before' "
        f"of write {done['write_id']} (tool list_writes), any edit of it carried over into it; "
        "where the body holds that block no more, append_body that text where it stood, or, where "
        "that was inside another block, add it there by hand in Notion")


def test_the_revert_of_a_delete_blocks_whose_body_after_was_not_read_says_so(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The last child of a block goes to the trash: the body is read after it."""
    under = block("paragraph", "under")
    _put(fake, P1, [block("toggle", "top", children=[under])])
    version = _version(daemon)
    done = _unread(fake, lambda: _delete(daemon, [under["id"]], expected_body_version=version))
    assert done["ok"] and done["body_version"] is None and not done["revertible"], done
    assert "left_as" not in _after(daemon, done["write_id"])

    assert _refused(daemon, done["write_id"]) == (
        NOT_KNOWN.format(id=done["write_id"])
        + "read_body, then see that none of them stands on another page now (brought back, it "
        "would be there twice), then bring back from the page history in Notion what is left of "
        f"the delete: {under['id']}")


# -- the way by hand beside a revert made in several calls --


def _taken_out_in_two(daemon: Daemon, fake: FakeNotion,
                      monkeypatch: pytest.MonkeyPatch) -> tuple[int, int]:
    """An append of three blocks, its revert R1 that stopped at one block, and R2 that took the
    rest; the row of R2 made to say that the body after it was not read. A revert that only
    trashes reads no body after, so the row is written here."""
    _paragraphs(fake, "kept")
    wrote = _append(daemon, "a\n\nb\n\nc\n")["write_id"]
    monkeypatch.setattr(write_protocol, "trashes_max", lambda: 1)
    first = daemon.revert(wrote)
    monkeypatch.undo()
    second = daemon.revert(wrote)
    assert first["left"] and second["ok"] and not second["left"], (first, second)
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET version_after = 'unknown', after_json = "
            "json_set(after_json, '$.left_as', ?) WHERE id = ?",
            (body.kept_as(body_read.tree(daemon.conn, daemon.client, P1)), second["write_id"]))
    fake.put_children(P1, [*fake._children[P1], block("paragraph", "mine")])
    return first["write_id"], second["write_id"]


def test_the_way_by_hand_of_a_revert_in_two_calls_names_the_row_of_the_first(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body before the revert is whole in that row alone."""
    first, second = _taken_out_in_two(daemon, fake, monkeypatch)

    said = _refused(daemon, second)

    assert f"in 'before' of write {first} " in said, said


def test_the_way_by_hand_does_not_name_a_first_row_past_the_keep(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _taken_out_in_two(daemon, fake, monkeypatch)
    _past_keep(daemon, first)

    said = _refused(daemon, second)

    assert "in 'before' of write" not in said, said


@pytest.mark.parametrize("past", [False, True], ids=["kept", "past the keep"])
def test_the_way_by_hand_of_a_broken_off_revert_of_a_later_part_names_a_row_kept(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, past: bool
) -> None:
    """A `replace_body` reverted in two calls, the revert of the second of them not read: the
    rows before it are named while the keep holds the first."""
    _paragraphs(fake, "a", "b")
    wrote = _replace(daemon, "n1\n\nn2\n")["write_id"]
    monkeypatch.setattr(write_protocol, "trashes_max", lambda: 1)
    first = daemon.revert(wrote)
    monkeypatch.undo()
    second = daemon.revert(wrote)
    assert first["left"] and not second["left"], (first, second)
    third = _unread(fake, lambda: daemon.revert(second["write_id"]))
    assert "left_as" in _after(daemon, third["write_id"]), third
    if past:
        _past_keep(daemon, first["write_id"])
    fake.put_children(P1, [*fake._children[P1], block("paragraph", "mine")])

    said = _refused(daemon, second["write_id"])
    _refused(daemon, third["write_id"])

    assert ("in 'before' of write" in said) is not past, said
