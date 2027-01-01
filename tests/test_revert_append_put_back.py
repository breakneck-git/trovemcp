"""The revert of the revert of an `append_body`: that revert only took the row
of blocks the append made out of the body, and its revert puts that row back
where it stood, by one append at that place, the blocks around it left as they
are, their ids too. It is journaled as an append (`made`), and its own revert
trashes the blocks it made, by their ids. A revert that wrote a body back
(`copied`) is reverted as before: by the body before it, written whole.
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append, priced
from test_body import block, other
from test_read_body import _put
from test_revert_replace_broken_off import _left_open
from test_revert_replace_in_place import _replace, _row

from trove.sync.body_write import FROM_HISTORY
from trove.sync.write_journal import trim_past_keep

_RUN = "a\n\nb\n\nc\n"

# Where the append put its row, by the blocks that stood: the place to give it.
_PLACES: dict[str, Callable[[list[str]], Any]] = {
    "end": lambda stood: "end",
    "start": lambda stood: "start",
    "after_block": lambda stood: {"after_block": stood[0]},
}


def _undone(daemon: Daemon, fake: FakeNotion, stood: list[dict], place: str,
            markdown: str = _RUN) -> tuple[dict, dict, list[str]]:
    """`stood` put, the row (`markdown`) appended at `place` and that append
    reverted: the append's answer, its revert's, and the ids of the blocks that
    stood."""
    _put(fake, P1, stood)
    ids = fake.block_ids(P1)
    done = _append(daemon, markdown, position=_PLACES[place](ids))
    assert done["ok"] is True, done
    made = len(fake.block_ids(P1)) - len(ids)
    undone = daemon.revert(done["write_id"])
    assert undone["ok"] is True and undone["trashed"] == made, undone
    assert fake.block_ids(P1) == ids
    return done, undone, ids


@pytest.mark.parametrize("place", list(_PLACES))
def test_the_revert_of_the_revert_of_an_append_puts_the_row_back_where_it_stood(
    daemon: Daemon, fake: FakeNotion, place: str
) -> None:
    done, undone, ids = _undone(
        daemon, fake, [block("paragraph", "one"), block("paragraph", "two")], place)
    daemon.mark = len(fake.requests)

    again = daemon.revert(undone["write_id"])

    assert again["ok"] is True, again
    assert again["written"] == 3 and again.get("trashed", 0) == 0, again
    assert daemon.sent() == [("PATCH", f"/v1/blocks/{P1}/children")]
    assert len(fake.appends()[-1][1]["children"]) == 3
    assert again["body_version"] == done["body_version"]
    now = fake.block_ids(P1)
    assert [i for i in now if i in ids] == ids  # the blocks that stood, their ids kept
    at = {"end": 2, "start": 0, "after_block": 1}[place]
    assert now[:at] + now[at + 3:] == ids
    progress = json.loads(_row(daemon, again["write_id"])["after_json"])
    assert progress["made"] == now[at:at + 3] and progress["made_whole"] is True
    assert (progress["written"], progress.get("trashed", 0)) == (3, 0)


def _holding() -> list[dict]:
    """A toggle and a table, each with what is under it: none is of the subset an
    append takes, so they only stand beside the row."""
    cells = [[{"type": "text", "text": {"content": w}, "plain_text": w}] for w in ("k", "v")]
    return [block("toggle", "more", children=[block("paragraph", "inside")]),
            {**other("table", {"table_width": 2, "has_column_header": False,
                               "has_row_header": False}),
             "has_children": True, "children": [other("table_row", {"cells": cells})]}]


@pytest.mark.parametrize("place", list(_PLACES))
@pytest.mark.parametrize(("markdown", "blocks", "requests"), [
    ("- a\n\n- b\n", 2, 1),
    ("- a\n  - b\n", 2, 1),
    ("- a\n  - b\n    - c\n- d\n", 4, 1),
    ("- a\n  - b\n    - c\n      - d\n", 4, 2),
    ("1. a\n   - b\n", 2, 1),
    ("- [ ] a\n  - [x] b\n", 2, 1),
    ("> a\n>\n> b\n", 2, 1),
], ids=["flat", "nested", "two levels", "three levels", "numbered", "to-do", "quote"])
def test_a_row_that_holds_blocks_under_its_own_goes_back_with_none_around_it_written(
    daemon: Daemon, fake: FakeNotion, place: str, markdown: str, blocks: int, requests: int
) -> None:
    done, undone, ids = _undone(daemon, fake, _holding(), place, markdown)
    trashed = fake.deletes()
    daemon.mark = len(fake.requests)

    again = daemon.revert(undone["write_id"])

    assert again["ok"] is True, again
    assert (again["written"], again.get("trashed", 0)) == (blocks, 0), again
    assert [method for method, _path in daemon.sent()] == ["PATCH"] * requests
    assert fake.deletes() == trashed
    now = fake.block_ids(P1)
    at = {"end": 2, "start": 0, "after_block": 1}[place]
    assert now[:at] + now[at + len(now) - len(ids):] == ids
    assert again["body_version"] == done["body_version"]


def test_a_dry_run_of_the_row_put_back_counts_its_blocks(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _done, undone, ids = _undone(daemon, fake, [block("paragraph", "one")], "end")
    daemon.mark = len(fake.requests)

    dry = daemon.revert(undone["write_id"], dry_run=True)

    assert dry["ok"] is True and dry["dry_run"] is True, dry
    assert dry["blocks"] == 3, dry
    assert daemon.sent() == [] and fake.block_ids(P1) == ids


def test_the_row_is_put_back_on_a_body_that_markdown_does_not_carry_all_of(
    daemon: Daemon, fake: FakeNotion
) -> None:
    callout = block("callout", "Note this",
                    icon={"type": "emoji", "emoji": "\N{ELECTRIC LIGHT BULB}"})
    done, undone, ids = _undone(daemon, fake, [callout], "end")
    assert daemon.read_ok()["lossless"] is False

    again = daemon.revert(undone["write_id"])

    assert again["ok"] is True, again
    assert again["written"] == 3 and fake.deletes()[3:] == []
    assert fake.block_ids(P1)[0] == ids[0]
    assert again["body_version"] == done["body_version"]


def test_the_row_goes_back_where_it_stood_not_where_one_that_reads_the_same_would(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Two blocks that read the same, the first with a colour markdown does not
    carry, and the row appended between them: put at the start, it would read
    the same, but the colour would be on the second block. The version tells."""
    done, undone, ids = _undone(
        daemon, fake, [block("paragraph", "x", color="red_background"),
                       block("paragraph", "x")], "after_block", "x\n")

    again = daemon.revert(undone["write_id"])

    assert again["ok"] is True and again["written"] == 1, again
    assert again["body_version"] == done["body_version"]
    now = fake.block_ids(P1)
    assert now[0] == ids[0] and now[2] == ids[1] and now[1] not in ids


@pytest.mark.parametrize("place", list(_PLACES))
def test_the_revert_of_the_row_put_back_trashes_the_blocks_it_made_and_only_those(
    daemon: Daemon, fake: FakeNotion, place: str
) -> None:
    done, undone, ids = _undone(
        daemon, fake, [block("paragraph", "one"), block("paragraph", "two")], place)
    before = daemon.read_ok()["markdown"]
    again = daemon.revert(undone["write_id"])
    assert again["ok"] is True, again
    made = [i for i in fake.block_ids(P1) if i not in ids]
    daemon.mark = len(fake.requests)

    back = daemon.revert(again["write_id"])

    assert back["ok"] is True and back["trashed"] == 3, back
    assert daemon.sent() == [("DELETE", f"/v1/blocks/{i}") for i in made]
    assert fake.block_ids(P1) == ids
    assert daemon.read_ok()["markdown"] == before
    refused = daemon.revert(done["write_id"])
    assert refused["ok"] is False, refused
    assert (f"write {done['write_id']} is already reverted by write "
            f"{undone['write_id']}") in refused["error"]


def test_the_revert_of_a_revert_that_wrote_the_body_before_back_writes_it_whole_as_before(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    done = _replace(daemon, "new\n")
    assert done["ok"] is True, done
    undone = daemon.revert(done["write_id"])
    assert undone["ok"] is True, undone
    assert json.loads(_row(daemon, undone["write_id"])["after_json"])["copied"] is True
    standing = fake.block_ids(P1)

    again = daemon.revert(undone["write_id"])

    assert again["ok"] is True, again
    assert (again["written"], again["trashed"]) == (1, 1), again
    assert "made" not in json.loads(_row(daemon, again["write_id"])["after_json"])
    assert fake.deletes()[-1:] == standing
    assert daemon.read_ok()["markdown"] == "new\n"



# -- the revert of the revert, its outcome not known ----------------------------------

_BARE = ("the body has changed since it was read: read it again with read_body and "
         "write against its body_version; nothing was written")


def _bare_and_by_hand(done: dict, undone: dict) -> str:
    """The conflict of a revert of `undone` with no other revert of it to name."""
    return (f"version_conflict: {_BARE}: read_body, then append_body, where they stood, those "
            f"blocks of write {done['write_id']} that the body holds no more: 'before' of write "
            f"{undone['write_id']} (tool list_writes) has them")


def test_a_revert_whose_put_back_is_unknown_is_named_by_the_conflict_of_the_one_it_reverts(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _done, undone, _ids = _undone(
        daemon, fake, [block("paragraph", "one"), block("paragraph", "two")], "end")
    lost = _lost(daemon, fake, undone)
    assert _row(daemon, lost["write_id"])["state"] == "unknown"
    since = len(fake.requests)

    answer = daemon.revert(undone["write_id"])

    assert answer.get("code") == "version_conflict", answer
    assert answer["error"].startswith(f"version_conflict: {_BARE}; "), answer
    assert (f"write {lost['write_id']}, a revert of write {undone['write_id']} whose "
            "outcome is not known") in answer["error"], answer
    assert "read_body and look at the page" in answer["error"], answer
    assert [r for r in fake.requests[since:] if r[0] in ("PATCH", "DELETE")] == []


def test_a_body_changed_by_someone_else_is_the_conflict_it_was(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done, undone, _ids = _undone(
        daemon, fake, [block("paragraph", "one"), block("paragraph", "two")], "end")
    _put(fake, P1, [block("paragraph", "one"), block("paragraph", "edited")])

    answer = daemon.revert(undone["write_id"])

    assert answer.get("code") == "version_conflict", answer
    assert answer["error"] == _bare_and_by_hand(done, undone), answer


def test_a_revert_whose_put_back_is_done_is_the_one_that_reverted_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _done, undone, _ids = _undone(
        daemon, fake, [block("paragraph", "one"), block("paragraph", "two")], "end")
    again = daemon.revert(undone["write_id"])
    assert again["ok"] is True, again

    answer = daemon.revert(undone["write_id"])

    assert answer.get("code") == "invalid_value", answer
    assert (f"write {undone['write_id']} is already reverted by write "
            f"{again['write_id']}; revert that one to do it again") in answer["error"], answer


def _lost(daemon: Daemon, fake: FakeNotion, undone: dict) -> dict:
    """The revert of `undone` whose append landed with its answer lost: `unknown`."""
    fake.fail(rf"^/v1/blocks/{P1}/children$", 502, 1, method="PATCH", applied=True)
    lost = daemon.revert(undone["write_id"])
    assert lost.get("code") == "outcome_unknown", lost
    return lost


def test_a_put_back_that_failed_is_not_named(daemon: Daemon, fake: FakeNotion) -> None:
    done, undone, _ids = _undone(
        daemon, fake, [block("paragraph", "one"), block("paragraph", "two")], "end")
    fake.fail(rf"^/v1/blocks/{P1}/children$", 400, 1, method="PATCH", code="validation_error")
    failed = daemon.revert(undone["write_id"])
    assert failed.get("code") == "notion_error", failed
    _put(fake, P1, [block("paragraph", "one"), block("paragraph", "edited")])

    answer = daemon.revert(undone["write_id"])

    assert answer.get("code") == "version_conflict", answer
    assert answer["error"] == _bare_and_by_hand(done, undone), answer


def test_a_put_back_unknown_before_a_revert_of_a_later_one_is_not_named(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The unknown put-back dealt with by hand, a later one written in part and
    reverted: the body is as the revert left it again, and a change since is
    not that put-back's."""
    priced(monkeypatch, 1000)
    _put(fake, P1, [block("paragraph", "one"), block("paragraph", "two")])
    done = _append(daemon, "\n\n".join(f"p{n}" for n in range(150)) + "\n")
    undone = daemon.revert(done["write_id"])
    assert undone["ok"] is True and undone["trashed"] == 150, undone
    _lost(daemon, fake, undone)
    _put(fake, P1, [block("paragraph", "one"), block("paragraph", "two")])  # by hand
    fake.fail(rf"^/v1/blocks/{P1}/children$", 400, 1, method="PATCH", after=1,
              code="validation_error")
    part = daemon.revert(undone["write_id"])
    assert part.get("code") == "partial_write", part
    back = daemon.revert(part["write_id"])
    assert back["ok"] is True and back["body_version"] == undone["body_version"], back
    _put(fake, P1, [block("paragraph", "one"), block("paragraph", "edited")])

    answer = daemon.revert(undone["write_id"])

    assert answer.get("code") == "version_conflict", answer
    assert answer["error"] == _bare_and_by_hand(done, undone), answer


def test_an_unknown_revert_that_kept_no_blocks_it_made_is_not_named(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done, undone, _ids = _undone(
        daemon, fake, [block("paragraph", "one"), block("paragraph", "two")], "end")
    lost = _lost(daemon, fake, undone)
    with daemon.conn:  # a row of a revert that keeps no blocks it was to put back
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps({"of": 3, "written": 0}), lost["write_id"]))

    answer = daemon.revert(undone["write_id"])

    assert answer.get("code") == "version_conflict", answer
    assert answer["error"] == _bare_and_by_hand(done, undone), answer


# -- the row of the append past [sync] writes_keep_days ---------------------------------

_KEEP_FROM = "2021-01-01T00:00:00.000Z"
_TRIMMED_AT = "2026-10-17T07:00:00.000Z"


def _past_keep(daemon: Daemon, *write_ids: int) -> None:
    """The rows `write_ids`, and no other, made older than the keep and trimmed."""
    with daemon.conn:
        for write_id in write_ids:
            daemon.conn.execute("UPDATE writes SET created_at = ?, finished_at = ? WHERE id = ?",
                                (*["2020-01-01T00:00:00.000Z"] * 2, write_id))
    assert trim_past_keep(daemon.conn, _KEEP_FROM, _TRIMMED_AT) == len(write_ids)


@pytest.mark.parametrize("place", list(_PLACES))
def test_the_row_is_put_back_where_the_row_of_the_append_is_past_the_keep(
    daemon: Daemon, fake: FakeNotion, place: str
) -> None:
    done, undone, ids = _undone(
        daemon, fake, [block("paragraph", "one"), block("paragraph", "two")], place)
    _past_keep(daemon, done["write_id"])
    daemon.mark = len(fake.requests)

    again = daemon.revert(undone["write_id"])

    assert again["ok"] is True, again
    assert again["written"] == 3 and again.get("trashed", 0) == 0, again
    assert daemon.sent() == [("PATCH", f"/v1/blocks/{P1}/children")]
    assert again["body_version"] == done["body_version"]
    now = fake.block_ids(P1)
    at = {"end": 2, "start": 0, "after_block": 1}[place]
    assert now[:at] + now[at + 3:] == ids
    # Its own revert trashes the blocks it made, and only those.
    back = daemon.revert(again["write_id"])
    assert back["ok"] is True and back["trashed"] == 3, back
    assert fake.block_ids(P1) == ids


def test_past_the_keep_the_row_is_put_back_beside_what_markdown_does_not_carry(
    daemon: Daemon, fake: FakeNotion
) -> None:
    callout = block("callout", "Note this",
                    icon={"type": "emoji", "emoji": "\N{ELECTRIC LIGHT BULB}"})
    done, undone, ids = _undone(daemon, fake, [callout], "end")
    _past_keep(daemon, done["write_id"])

    again = daemon.revert(undone["write_id"])

    assert again["ok"] is True and again["written"] == 3, again
    assert fake.block_ids(P1)[0] == ids[0]
    assert again["body_version"] == done["body_version"]


def test_past_the_keep_a_row_put_back_and_taken_out_again_is_put_back_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done, undone, ids = _undone(
        daemon, fake, [block("paragraph", "one"), block("paragraph", "two")], "after_block")
    again = daemon.revert(undone["write_id"])
    out = daemon.revert(again["write_id"])
    assert out["ok"] is True and out["trashed"] == 3, out
    _past_keep(daemon, done["write_id"], undone["write_id"], again["write_id"])
    daemon.mark = len(fake.requests)

    last = daemon.revert(out["write_id"])

    assert last["ok"] is True and last["written"] == 3, last
    assert daemon.sent() == [("PATCH", f"/v1/blocks/{P1}/children")]
    now = fake.block_ids(P1)
    assert now[:1] + now[4:] == ids
    assert last["body_version"] == done["body_version"]


def _undone_in_parts(daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
                     write: Callable[..., dict], stood: int = 2) -> tuple[dict, list[dict]]:
    """A write of 150 blocks (`write`) on a body of `stood`, reverted in as many calls as
    it takes, more than one: its answer and theirs."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(stood)])
    priced(monkeypatch, 1000)
    done = write(daemon, "\n\n".join(f"p{n}" for n in range(150)) + "\n")
    assert done["ok"] is True, done
    priced(monkeypatch, 100)
    parts = [daemon.revert(done["write_id"])]
    while parts[-1]["left"]:
        parts.append(daemon.revert(done["write_id"]))
        assert parts[-1]["ok"] is True, parts[-1]
    assert len(parts) > 1
    priced(monkeypatch, 1000)
    return done, parts


def test_past_the_keep_a_row_taken_out_in_parts_is_put_back_whole(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    done, parts = _undone_in_parts(daemon, fake, monkeypatch, _append)
    ids = fake.block_ids(P1)
    _past_keep(daemon, done["write_id"])

    again = daemon.revert(parts[-1]["write_id"])

    assert again["ok"] is True and again["written"] == 150, again
    assert fake.block_ids(P1)[:2] == ids
    assert again["body_version"] == done["body_version"]


@pytest.mark.parametrize("write", [_append, _replace])
def test_a_revert_whose_first_part_is_past_the_keep_is_refused_before_any_write(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    write: Callable[..., dict]
) -> None:
    """The last part keeps the body it found, not the one the write left: that one was
    kept by the first, and is gone. Written back, it would be a part of the blocks."""
    done, parts = _undone_in_parts(daemon, fake, monkeypatch, write)
    ids = fake.block_ids(P1)
    _past_keep(daemon, done["write_id"], *(p["write_id"] for p in parts[:-1]))
    since = len(fake.requests)

    answer = daemon.revert(parts[-1]["write_id"])

    assert answer.get("code") == "invalid_value", answer
    assert "past writes_keep_days" in answer["error"], answer
    assert f"write {done['write_id']}" in answer["error"], answer
    assert [r for r in fake.requests[since:] if r[0] in ("PATCH", "DELETE")] == []
    assert fake.block_ids(P1) == ids


@pytest.mark.parametrize("past", [False, True])
def test_the_revert_of_the_revert_of_a_replace_goes_the_same_way_past_the_keep(
    daemon: Daemon, fake: FakeNotion, past: bool
) -> None:
    """A replace stopped before it trashed an old block: its revert trashes only what
    it wrote, and the revert of that one writes the body the replace left whole."""
    _put(fake, P1, [block("paragraph", "one"), block("paragraph", "two")])
    old = fake.block_ids(P1)
    fake.fail(r"^/v1/blocks/[^/]+$", 400, 1, method="DELETE", code="validation_error")
    broken = _replace(daemon, "new\n")
    assert broken.get("code") == "partial_write", broken
    undone = daemon.revert(broken["write_id"])
    assert undone["ok"] is True and undone["trashed"] == 1, undone
    assert fake.block_ids(P1) == old
    if past:
        _past_keep(daemon, broken["write_id"])

    again = daemon.revert(undone["write_id"])

    assert again["ok"] is True, again
    assert (again["written"], again["trashed"]) == (3, 2), again
    assert daemon.read_ok()["markdown"] == "one\n\ntwo\n\nnew\n"


# -- a revert past the keep whose own revert is under way -------------------------------

_APPENDS = rf"^/v1/blocks/{P1}/children$"


def _written_back_past_the_keep(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, seconds: float,
) -> tuple[dict, dict, dict, list[dict]]:
    """A replace of 60 blocks by 150, reverted in parts, and the last part's own revert,
    given `seconds`, that wrote the 150 back; the rows before the last part's trimmed.
    The replace's answer, the last part's, its revert's, and the parts."""
    done, parts = _undone_in_parts(daemon, fake, monkeypatch, _replace, stood=60)
    priced(monkeypatch, seconds)
    back = daemon.revert(parts[-1]["write_id"])
    assert back["ok"] is True and back["written"] == 150 and back["left"], back
    priced(monkeypatch, 1000)
    _past_keep(daemon, done["write_id"], *(p["write_id"] for p in parts[:-1]))
    return done, parts[-1], back, parts


def test_a_revert_that_wrote_the_body_back_goes_on_trashing_past_the_keep(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body the replace left stands written back already: what is left to trash asks
    for no row past the keep."""
    done, last, back, _parts = _written_back_past_the_keep(daemon, fake, monkeypatch, 40)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(last["write_id"])

    assert answer["ok"] is True and answer["left"] == [] and "warning" not in answer, answer
    assert (answer["written"], answer["trashed"]) == (0, len(back["left"])), answer
    assert {m for m, _p in daemon.sent()} == {"DELETE"}
    assert answer["body_version"] == done["body_version"]
    assert len(fake.block_ids(P1)) == 150


@pytest.mark.parametrize(("how", "spoiled"), [
    ("pending", False), ("closed", False), ("pending", True)])
def test_a_revert_stopped_after_its_last_trash_is_closed_past_the_keep(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str, spoiled: bool
) -> None:
    """The daemon stopped once all was trashed: the body is the one the replace left,
    told by the version its row keeps past the keep. So it is where the body the last part
    found is lost too (`spoiled`): none is to write."""
    done, last, back, _parts = _written_back_past_the_keep(daemon, fake, monkeypatch, 40)
    if spoiled:
        daemon.spoiled(last["write_id"], "before_json")
    _left_open(daemon, back["write_id"], how)
    for block_id in back["left"]:
        fake._trash_block(block_id)
    assert daemon.read_ok()["body_version"] == done["body_version"]

    answer = daemon.revert(last["write_id"])

    assert answer["ok"] is True and answer["left"] == [] and "warning" not in answer, answer
    assert (answer["written"], answer["trashed"]) == (0, 0), answer
    assert _row(daemon, back["write_id"])["state"] == "failed"


@pytest.mark.parametrize(("refused", "says", "whole"), [
    # The second of two appends: the first hundred blocks stand at the end.
    ({"method": "PATCH", "after": 1}, "left a part of that body at the end of the page", False),
    # The read back of the whole.
    ({"method": "GET", "after": 1}, "left all of that body at the end of the page", True),
])
def test_a_revert_broken_off_as_it_wrote_the_body_back_is_refused_past_the_keep_saying_so(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, refused: dict, says: str,
    whole: bool,
) -> None:
    """All of the body stands there: the way is to trash what stood before it, told by the
    row of the revert broken off, in a page not edited since. A part is no body to keep:
    nothing is to trash, and the way is the page history."""
    done, parts = _undone_in_parts(daemon, fake, monkeypatch, _replace)
    last = parts[-1]
    fake.fail(_APPENDS, 400, 1, **refused)
    broken = daemon.revert(last["write_id"])
    assert broken["code"] == "partial_write", broken
    _past_keep(daemon, done["write_id"], *(p["write_id"] for p in parts[:-1]))
    there = fake.block_ids(P1)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(last["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert "past writes_keep_days" in answer["error"], answer
    assert f"write {broken['write_id']}, a revert of write {last['write_id']} broken off, " \
        f"{says}" in answer["error"], answer
    assert "nothing was written" not in answer["error"], answer
    assert "this call wrote nothing" in answer["error"], answer
    assert ("delete_blocks" in answer["error"]) is whole, answer
    assert ("if nobody edited the page since" in answer["error"]) is whole, answer
    assert (f"'before' of write {broken['write_id']}" in answer["error"]) is whole, answer
    assert answer["error"].endswith(FROM_HISTORY), answer
    before = _row(daemon, broken["write_id"])["before_json"]
    assert json.loads(before) == "old 0\n\nold 1\n"  # what stood before the copy
    assert daemon.sent() == [] and fake.block_ids(P1) == there


def test_a_first_part_trimmed_before_the_write_itself_is_a_body_lost_too(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The clock went back between the write and its revert: the first part of the revert
    is past the keep, the row of the write is not. That row holds the body before the
    write, not the one it left, so no row does: refused, not a part of it written."""
    done, parts = _undone_in_parts(daemon, fake, monkeypatch, _replace)
    _past_keep(daemon, *(p["write_id"] for p in parts[:-1]))
    assert "past_writes_keep_days" not in _row(daemon, done["write_id"])["after_json"]
    there = fake.block_ids(P1)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(parts[-1]["write_id"])

    assert answer.get("code") == "invalid_value", answer
    assert "past writes_keep_days" in answer["error"], answer
    assert daemon.sent() == [] and fake.block_ids(P1) == there


def test_a_revert_broken_off_with_its_body_not_known_names_no_row_that_lost_the_body(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The way by hand is the page history: the body in the row of the last part is not
    the one the replace left."""
    done, parts = _undone_in_parts(daemon, fake, monkeypatch, _replace)
    last = parts[-1]
    fake.fail(_APPENDS, 502, 1, method="PATCH", applied=True)
    lost = daemon.revert(last["write_id"])
    assert lost["code"] == "outcome_unknown", lost
    _past_keep(daemon, done["write_id"], *(p["write_id"] for p in parts[:-1]))

    answer = daemon.revert(last["write_id"])

    assert answer["code"] == "invalid_value", answer
    assert "'before' of write" not in answer["error"], answer
    assert answer["error"].endswith(FROM_HISTORY), answer


@pytest.mark.parametrize("past", [False, True])
def test_a_body_written_whole_is_no_row_of_blocks_past_the_keep(
    daemon: Daemon, fake: FakeNotion, past: bool
) -> None:
    """Of a replace broken off before its trash, the revert of the revert wrote the body
    whole and was broken off before its own: the revert of that one only trashes, and its
    revert writes the body whole again, as with the rows kept."""
    _put(fake, P1, [block("paragraph", "one"), block("paragraph", "two")])

    def refuse_the_trash() -> None:
        fake.fail(r"^/v1/blocks/[^/]+$", 400, 1, method="DELETE", code="validation_error")

    refuse_the_trash()
    broken = _replace(daemon, "new\n")
    undone = daemon.revert(broken["write_id"])
    assert undone["ok"] is True and undone["trashed"] == 1, undone
    refuse_the_trash()
    whole = daemon.revert(undone["write_id"])
    assert whole["code"] == "partial_write", whole
    out = daemon.revert(whole["write_id"])
    assert out["ok"] is True, out
    if past:
        _past_keep(daemon, broken["write_id"], undone["write_id"], whole["write_id"])

    again = daemon.revert(out["write_id"])

    assert again["ok"] is True, again
    assert again["trashed"] == 2, again
