"""The revert of a `replace_body` whose old blocks all still stand (it stopped
before the first of them went to the trash): only the new blocks go to the
trash, as many as one call holds, the old ones keep their ids, and nothing is
written. What a call leaves, a revert of the same write again takes up, as
that of an append does; a block of those left that is no longer in the body,
the body reading the same, stops either. Notion is the fake on 127.0.0.1;
every id and text is invented.
"""

from __future__ import annotations

import json

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append, journaled_revert, priced, stopped_revert
from test_body import block
from test_read_body import _put


def _replace(daemon: Daemon, markdown: str) -> dict:
    return daemon.call(op="replace_body", profile="editor", page_id=P1, markdown=markdown,
                       expected_body_version=daemon.read_ok()["body_version"])


def _stopped_before_the_trash(daemon: Daemon, fake: FakeNotion, old: int,
                              new: int) -> tuple[int, list[str], list[str], str]:
    """A replace of `old` blocks by `new` whose first DELETE Notion refused: the
    new blocks stand after the old ones. Its write id, the ids of the old blocks
    and of the new, and the markdown before it."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(old)])
    before = daemon.read_ok()["markdown"]
    stood = fake.block_ids(P1)
    fake.fail(f"/v1/blocks/{stood[0]}$", 400, 1, method="DELETE")
    failed = _replace(daemon, "".join(f"new {n}\n\n" for n in range(new)))
    assert failed["code"] == "partial_write", failed
    assert fake.block_ids(P1)[:old] == stood
    return failed["write_id"], stood, fake.block_ids(P1)[old:], before


def _row(daemon: Daemon, write_id: int) -> dict:
    return next(r for r in daemon.writes() if r["id"] == write_id)


def _moved_away(fake: FakeNotion, block_id: str) -> str:
    """The block goes to another page and one that reads the same stands in its
    place: the id of that one."""
    blocks = fake._children[P1]
    at = next(n for n, b in enumerate(blocks) if b["id"] == block_id)
    copy = {**blocks[at], "id": "00000000-0000-4000-b000-00000000c0de"}
    blocks[at] = copy
    return copy["id"]


def test_a_replace_stopped_before_its_first_trash_is_reverted_by_the_trash_of_its_blocks_alone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, stood, new, before = _stopped_before_the_trash(daemon, fake, old=102, new=100)
    sent = len(fake.requests)

    back = daemon.revert(write_id)

    assert back["ok"] is True, back
    assert (back["written"], back["trashed"], back["left"]) == (0, 100, [])
    assert fake.block_ids(P1) == stood  # the blocks before, their ids as they were
    assert daemon.read_ok()["markdown"] == before
    assert [path for method, path, _body, _ in fake.requests[sent:] if method == "PATCH"] == []
    assert fake.deletes()[1:] == new
    assert _row(daemon, write_id)["reverted_by"] == back["write_id"]


def test_a_replace_with_more_new_blocks_than_a_call_trashes_is_reverted_over_several(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, stood, new, before = _stopped_before_the_trash(daemon, fake, old=2, new=7)
    priced(monkeypatch, 6)  # the reads before (3) and three DELETEs

    answers = []
    for _ in range(3):
        assert _row(daemon, write_id)["reverted_by"] is None
        answers.append(daemon.revert(write_id))
        assert answers[-1]["ok"] is True, answers[-1]

    assert [(a["trashed"], a["left"]) for a in answers] == [
        (3, new[3:]), (3, new[6:]), (1, [])]
    assert fake.deletes()[1:] == new
    assert fake.block_ids(P1) == stood
    assert daemon.read_ok()["markdown"] == before
    assert _row(daemon, write_id)["reverted_by"] == answers[-1]["write_id"]
    assert all(json.loads(_row(daemon, a["write_id"])["after_json"])["left"] == a["left"]
               for a in answers)


def test_an_edit_between_the_parts_of_the_revert_of_a_replace_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _stood, new, _before = _stopped_before_the_trash(daemon, fake, old=2, new=5)
    priced(monkeypatch, 6)
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["left"] == new[3:], first
    assert _append(daemon, "later")["ok"] is True
    sent = fake.deletes()

    answer = daemon.revert(write_id)

    assert answer["code"] == "version_conflict", answer
    assert answer["error"].endswith(
        f"the replace's blocks not yet trashed: {', '.join(new[3:])}"), answer
    assert fake.deletes() == sent


def test_a_block_left_by_the_revert_of_a_replace_moved_away_with_one_like_it_in_its_place(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _stood, new, _before = _stopped_before_the_trash(daemon, fake, old=2, new=5)
    priced(monkeypatch, 6)
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["left"] == new[3:], first
    version = daemon.read_ok()["body_version"]
    copy = _moved_away(fake, new[4])
    assert daemon.read_ok()["body_version"] == version  # the body reads the same
    sent = fake.deletes()

    answer = daemon.revert(write_id)

    assert answer["code"] == "version_conflict", answer
    assert new[4] in answer["error"], answer
    assert fake.deletes() == sent
    assert fake.block_ids(P1)[2:] == [new[3], copy]


def test_a_block_of_an_append_moved_away_with_one_like_it_in_its_place_stops_its_revert(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "x\n\ny\n\nz\n")
    made = fake.block_ids(P1)[1:]
    version = daemon.read_ok()["body_version"]
    copy = _moved_away(fake, made[1])
    assert daemon.read_ok()["body_version"] == version

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert made[1] in answer["error"], answer
    assert fake.deletes() == []
    assert fake.block_ids(P1)[1:] == [made[0], copy, made[2]]


def test_the_first_block_of_an_append_moved_away_stops_a_revert_with_none_before_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """No revert went before it, so no trash of the first block may have landed
    with its answer lost: that block is not passed over."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "x\n\ny\n\nz\n")
    made = fake.block_ids(P1)[1:]
    version = daemon.read_ok()["body_version"]
    copy = _moved_away(fake, made[0])
    assert daemon.read_ok()["body_version"] == version

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert made[0] in answer["error"], answer
    assert fake.deletes() == []
    assert fake.block_ids(P1)[1:] == [copy, *made[1:]]


def test_a_revert_whose_read_of_the_body_notion_fails_names_no_block_to_trash_by_hand(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Nothing is known of the body: the way is the revert again, not by hand."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "x\n\ny\n")
    made = fake.block_ids(P1)[1:]
    fake.fail(rf"^/v1/blocks/{P1}/children", 400, 1, method="GET")

    failed = daemon.revert(done["write_id"])

    assert failed["code"] == "notion_error", failed
    assert "by hand" not in failed["error"], failed
    assert not any(block_id in failed["error"] for block_id in made), failed
    assert daemon.revert(done["write_id"])["trashed"] == 2


def test_a_revert_trashes_as_many_blocks_as_the_call_holds_and_not_one_fewer(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n\nc\n\nd\n")
    made = fake.block_ids(P1)[1:]
    priced(monkeypatch, 6)  # the reads before (3) and three trashes

    answer = daemon.revert(done["write_id"])

    assert answer["ok"] is True and (answer["trashed"], answer["left"]) == (3, made[3:]), answer


def test_a_revert_that_holds_not_one_trash_says_what_one_would_take(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n")
    priced(monkeypatch, 3.4)  # the reads before (3) and a part of a trash

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "body_too_large", answer
    assert ("this revert takes 4 requests to Notion, about 4 s: reading the body, "
            "trashing 1 blocks; one call has 3 s") in answer["error"], answer
    assert fake.deletes() == []


def test_the_revert_of_a_revert_that_took_out_what_a_replace_wrote_writes_the_body_whole(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Only the blocks of an append go back as a row, by one append in their place:
    the body a replace left is written anew, no block that stood kept."""
    write_id, stood, _new, _before = _stopped_before_the_trash(daemon, fake, old=2, new=3)
    left = daemon.read_ok()["markdown"]
    undone = daemon.revert(write_id)
    assert undone["ok"] is True and undone["trashed"] == 3, undone

    again = daemon.revert(undone["write_id"])

    assert again["ok"] is True, again
    assert (again["written"], again["trashed"], again["left"]) == (5, 2, [])
    assert daemon.read_ok()["markdown"] == left
    assert not set(fake.block_ids(P1)) & set(stood)


def test_an_append_journaled_without_its_blocks_is_not_reverted_by_the_trash_alone(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its row says nothing of old blocks, and none of its own: the blocks that
    stood before it are not taken for what it wrote."""
    kept = block("paragraph", "kept")
    _put(fake, P1, [kept])
    done = _append(daemon, "x\n\ny\n")
    with daemon.conn:  # the row as a daemon before `made` left it
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps({"written": 2, "of": 2}), done["write_id"]))

    answer = daemon.revert(done["write_id"])

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == "kept\n"
    # The body before was written anew before the block that held it went to the trash.
    methods = [method for method, path, _body, _ in fake.requests
               if method in ("PATCH", "DELETE") and path.startswith("/v1/blocks/")]
    assert methods[-4:] == ["PATCH", "DELETE", "DELETE", "DELETE"], methods


# -- a block still to trash that is not in the body: where the rule ends -----------


def test_the_first_block_left_moved_away_with_the_body_at_the_version_left_stops_the_revert(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _stood, new, _before = _stopped_before_the_trash(daemon, fake, old=2, new=5)
    priced(monkeypatch, 6)
    first = daemon.revert(write_id)
    assert first["ok"] is True and first["left"] == new[3:], first
    version = daemon.read_ok()["body_version"]
    copy = _moved_away(fake, new[3])
    assert daemon.read_ok()["body_version"] == version
    sent = fake.deletes()

    answer = daemon.revert(write_id)

    assert answer["code"] == "version_conflict", answer
    assert new[3] in answer["error"], answer
    assert fake.deletes() == sent
    assert fake.block_ids(P1)[2:] == [copy, new[4]]


def test_a_first_block_gone_is_passed_over_only_at_the_version_with_its_trash_landed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The answer to a trash is lost and the block cannot be read: the row keeps
    the version of the body with the trash landed and without. It did not land.
    The block then moved away, one like it in its place, the body reads as
    without the trash: the block is not taken for trashed by that request."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "x\n\ny\n\nz\n")
    made = fake.block_ids(P1)[1:]
    fake.fail(f"/v1/blocks/{made[1]}$", 502, 2, method="DELETE")
    fake.fail(f"/v1/blocks/{made[1]}$", 500, 9, method="GET")
    lost = daemon.revert(done["write_id"])
    assert lost["code"] == "outcome_unknown", lost
    row = _row(daemon, lost["write_id"])
    versions = json.loads(row["after_json"])["versions"]
    assert row["version_after"] == "unknown"
    assert daemon.read_ok()["body_version"] == versions[0]
    fake.clear_failures()
    copy = _moved_away(fake, made[1])
    assert daemon.read_ok()["body_version"] == versions[0]
    sent = fake.deletes()

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "version_conflict", answer
    assert made[1] in answer["error"], answer
    assert fake.deletes() == sent
    assert fake.block_ids(P1)[1:] == [copy, made[2]]


def test_a_revert_journaled_without_what_it_left_does_not_hold_back_the_next(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A revert of a replace by a daemon before this one wrote the body before
    again in one call and kept no `left`. One that failed part way, the body
    since put by hand as the replace left it: a revert again starts from the
    replace, not from that row."""
    write_id, stood, _new, before = _stopped_before_the_trash(daemon, fake, old=2, new=3)
    with daemon.conn:
        daemon.conn.execute(
            "INSERT INTO writes(created_at, op, target_kind, target_id, state, reason, "
            "reverts, after_json, version_after) VALUES ('2026-01-01T00:00:00.000Z', "
            "'revert', 'page', ?, 'failed', 'notion_error', ?, ?, 'unknown')",
            (P1, write_id, json.dumps({"written": 2, "of": 2, "trashed": 1, "of_old": 5})))

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert fake.block_ids(P1) == stood
    assert daemon.read_ok()["markdown"] == before


def test_a_revert_stopped_after_one_journaled_without_what_it_left_moved_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The row before it says nothing of the body: the one stopped is told by the
    body the replace left, and closed with nothing said of blocks."""
    write_id, stood, _new, before = _stopped_before_the_trash(daemon, fake, old=2, new=3)
    journaled_revert(daemon, write_id, "failed", reason="notion_error", version_after="unknown",
                     after_json=json.dumps({"written": 2, "of": 2, "trashed": 1, "of_old": 5}))
    stopped = stopped_revert(daemon, write_id)

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert fake.block_ids(P1) == stood
    assert daemon.read_ok()["markdown"] == before
    row = _row(daemon, stopped)
    assert (row["state"], row["reason"], row["after_json"]) == ("failed", "not_landed", None), row


# -- a part of a revert reverted: the write is reverted from its own row again -------


def _to_the_end(daemon: Daemon, write_id: int) -> list[dict]:
    """The answers of the reverts of one write, called until nothing of it is
    left; the body after each is at the version its answer gives."""
    answers: list[dict] = []
    while not answers or answers[-1]["left"]:
        assert len(answers) < 20, answers
        answers.append(daemon.revert(write_id))
        assert answers[-1]["ok"] is True, answers[-1]
        assert answers[-1]["body_version"] == daemon.read_ok()["body_version"]
    return answers


def test_a_replace_is_reverted_anew_once_a_part_of_its_revert_was_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _stood, new, before = _stopped_before_the_trash(daemon, fake, old=2, new=5)
    with_both = daemon.read_ok()["markdown"]
    priced(monkeypatch, 6)
    part = daemon.revert(write_id)
    assert part["ok"] is True and part["left"] == new[3:], part
    priced(monkeypatch, 100)
    _to_the_end(daemon, part["write_id"])
    assert daemon.read_ok()["markdown"] == with_both
    assert _row(daemon, part["write_id"])["reverted_by"] is not None

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert daemon.read_ok()["markdown"] == before
    assert _row(daemon, write_id)["reverted_by"] == answer["write_id"]


def test_a_replace_is_reverted_anew_once_a_second_part_of_its_revert_was_reverted_too(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Twice a part of the revert, each reverted to the end: what counts is the
    last revert of one of them, and the part before it is not gone on from."""
    write_id, _stood, _new, before = _stopped_before_the_trash(daemon, fake, old=2, new=5)
    with_both = daemon.read_ok()["markdown"]
    parts = []
    for _round in range(2):
        priced(monkeypatch, 6)
        part = daemon.revert(write_id)
        assert part["ok"] is True and part["left"], part
        assert daemon.read_ok()["markdown"] != with_both
        priced(monkeypatch, 100)
        _to_the_end(daemon, part["write_id"])
        assert daemon.read_ok()["markdown"] == with_both
        parts.append(part["write_id"])
    first, second = (_row(daemon, part)["reverted_by"] for part in parts)
    assert first < parts[1] < second, (parts, first, second)

    answer = _to_the_end(daemon, write_id)[-1]

    assert daemon.read_ok()["markdown"] == before
    assert _row(daemon, write_id)["reverted_by"] == answer["write_id"]


def test_an_append_is_reverted_anew_once_a_part_of_its_revert_was_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revert of the part writes the body anew: the blocks of the append
    are others now, and its revert goes by the body before it, not by their ids."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n\nc\n\nd\n\ne\n")
    with_all = daemon.read_ok()["markdown"]
    priced(monkeypatch, 6)  # the reads before (3) and three trashes
    part = daemon.revert(done["write_id"])
    assert part["ok"] is True and len(part["left"]) == 2, part
    priced(monkeypatch, 100)
    _to_the_end(daemon, part["write_id"])
    assert daemon.read_ok()["markdown"] == with_all

    answer = _to_the_end(daemon, done["write_id"])[-1]

    assert daemon.read_ok()["markdown"] == "kept\n"
    assert _row(daemon, done["write_id"])["reverted_by"] == answer["write_id"]


# -- dry_run ---------------------------------------------------------------------------


def test_a_dry_run_with_the_blocks_before_in_place_says_it_writes_none(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _stood, new, _before = _stopped_before_the_trash(daemon, fake, old=2, new=5)
    priced(monkeypatch, 6)
    sent = fake.deletes()

    first = daemon.call(op="revert", profile="editor", write_id=write_id, dry_run=True)

    assert first["ok"] is True and first["dry_run"] is True, first
    assert (first["blocks"], first["trash"], first["left"]) == (0, 3, 2)
    assert daemon.revert(write_id)["left"] == new[3:]

    rest = daemon.call(op="revert", profile="editor", write_id=write_id, dry_run=True)

    assert (rest["blocks"], rest["trash"], rest["left"]) == (0, 2, 0), rest
    assert fake.deletes() == [*sent, *new[:3]]


def test_a_dry_run_of_the_revert_of_an_append_says_nothing_of_blocks_written(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revert of an append by its blocks writes none and never could: its
    dry run names the trash and what is left, and no count of blocks."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n\nc\n\nd\n\ne\n")
    priced(monkeypatch, 6)  # the reads before (3) and three trashes

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"], dry_run=True)

    assert answer == {"ok": True, "dry_run": True, "write_id": answer["write_id"],
                      "trash": 3, "left": 2}, answer
    assert list(answer) == ["ok", "dry_run", "write_id", "trash", "left"]
    assert fake.deletes() == []
