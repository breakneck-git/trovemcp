"""A revert of a body killed with its daemon before it sent its first request to
Notion, and the body edited since: its row says that no request went, so it
moved nothing, and the revert after it is the version_conflict any revert of a
body edited since is; not a refusal that leaves the write to the caller. Once
the body is back at the version the write left, the revert goes on as usual.
A revert killed after a request went is refused as before. Notion is the fake
on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest
from fake_notion import FakeNotion
from test_append_body import _append, _read
from test_body import block
from test_delete_blocks import _delete
from test_read_body import _put
from test_revert_replace_in_parts import _edited, _replaced
from test_revert_replace_in_place import _revert, _row, _stopped_before_the_trash
from test_write_daemon import P1, Daemon

from trove.sync import write_journal


class _Killed(Exception):
    """The process killed here: the row is put back as it then stood."""


def _killed(daemon: Daemon, monkeypatch: pytest.MonkeyPatch, write_id: int, at: str) -> int:
    """A revert of write `write_id` killed with its daemon `at` "before" its
    first request to Notion, the body read, or "after" that request landed: its
    row as the process left it, `pending`, then closed by the next daemon at its
    start. The id of that row."""
    held: dict = {}
    client = daemon.client

    def kill() -> None:
        row = daemon.conn.execute(
            "SELECT * FROM writes WHERE state = 'pending' ORDER BY id DESC").fetchone()
        held.update(dict(row))
        raise _Killed

    with monkeypatch.context() as m:
        if at == "before":
            look = client.look_if_paused

            def looked() -> None:
                row = daemon.conn.execute(
                    "SELECT version_before FROM writes WHERE state = 'pending'").fetchone()
                if not held and row is not None and row[0] is not None:
                    kill()
                look()

            m.setattr(client, "look_if_paused", looked)
        else:
            def landed(send: Callable[..., dict]) -> Callable[..., dict]:
                def sent(*args: object) -> dict:
                    answer = send(*args)
                    if not held:
                        kill()
                    return answer
                return sent

            for name in ("delete_block", "append_block_children", "update_block"):
                m.setattr(client, name, landed(getattr(client, name)))
        sent = [method for method, _path, _body, _ in daemon.fake.requests]
        _revert(daemon, write_id)
    assert held, "the revert was not killed"
    went = [method for method, _path, _body, _ in daemon.fake.requests][len(sent):]
    assert bool({"PATCH", "DELETE"} & set(went)) is (at == "after"), went
    with daemon.conn:
        columns = [c for c in held if c != "id"]
        daemon.conn.execute(
            f"UPDATE writes SET {', '.join(f'{c} = ?' for c in columns)} WHERE id = ?",
            (*(held[c] for c in columns), held["id"]))
    assert write_journal.close_stopped(daemon.conn) == 1
    return held["id"]


def _appended(daemon: Daemon, fake: FakeNotion) -> tuple[int, str, list[str]]:
    """An append of two blocks after one kept: its write id, the kept block's id
    and those it made."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n")
    assert done["ok"] is True, done
    kept, *made = fake.block_ids(P1)
    return done["write_id"], kept, made


def _undo(fake: FakeNotion, block_id: str, was: dict) -> None:
    next(b for b in fake._children[P1] if b["id"] == block_id)["paragraph"] = was


def _conflict(daemon: Daemon, fake: FakeNotion, write_id: int, stopped: int) -> None:
    """A revert of write `write_id` now is version_conflict, nothing sent; revert
    `stopped` is closed as one that sent nothing, and the write is not reverted."""
    since = len(fake.requests)
    answer = _revert(daemon, write_id)
    assert answer["code"] == "version_conflict", answer
    assert {m for m, _p, _b, _ in fake.requests[since:]} <= {"GET"}
    row = _row(daemon, stopped)
    assert (row["state"], row["reason"], row["version_after"]) == (
        "failed", "not_landed", None), row
    assert _row(daemon, write_id)["reverted_by"] is None


def test_a_revert_of_an_append_killed_before_its_first_trash_then_an_edit_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, kept, made = _appended(daemon, fake)
    stopped = _killed(daemon, monkeypatch, write_id, "before")
    _edited(fake, kept)

    _conflict(daemon, fake, write_id, stopped)

    assert fake.block_ids(P1) == [kept, *made] and fake.deletes() == []


def test_the_revert_after_one_killed_before_it_sent_goes_on_once_the_edit_is_taken_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Again: version_conflict while the body holds the edit, for the version the
    revert expects is the one the append left, not the body now (that would
    trash the edit with the append). With the edit taken back, the revert is
    done."""
    write_id, kept, made = _appended(daemon, fake)
    stopped = _killed(daemon, monkeypatch, write_id, "before")
    was = _edited(fake, kept)
    for _ in range(2):
        _conflict(daemon, fake, write_id, stopped)
    _undo(fake, kept, was)

    answer = _revert(daemon, write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert fake.deletes() == made and fake.block_ids(P1) == [kept]
    assert _row(daemon, write_id)["reverted_by"] == answer["write_id"]
    assert _row(daemon, stopped)["reverted_by"] is None


def test_a_revert_of_an_append_killed_after_its_first_trash_then_an_edit_is_refused_as_before(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, kept, made = _appended(daemon, fake)
    stopped = _killed(daemon, monkeypatch, write_id, "after")
    assert fake.deletes() == made[:1]
    _edited(fake, kept)

    answer = _revert(daemon, write_id)

    assert answer["code"] == "invalid_value", answer
    assert (f"by write {stopped}, which was stopped before or while it sent to the trash "
            "the blocks of the append: ") in answer["error"], answer
    assert answer["error"].endswith(f"of the append's blocks not yet trashed: {made[1]}"), answer
    row = _row(daemon, stopped)
    assert (row["state"], row["version_after"]) == ("unknown", "unknown"), row
    assert fake.deletes() == made[:1]


def test_a_revert_of_an_append_killed_before_it_sent_with_the_body_untouched_is_gone_past(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, kept, made = _appended(daemon, fake)
    stopped = _killed(daemon, monkeypatch, write_id, "before")

    answer = _revert(daemon, write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert fake.deletes() == made and fake.block_ids(P1) == [kept]
    row = _row(daemon, stopped)
    assert (row["state"], row["reason"]) == ("failed", "not_landed"), row
    assert _row(daemon, write_id)["reverted_by"] == answer["write_id"]


def test_a_row_kept_before_it_said_whether_a_request_went_is_refused_as_before(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row journaled by a daemon older than the mark keeps nothing of it: it
    may have moved the body, and the revert after an edit is refused."""
    write_id, kept, _made = _appended(daemon, fake)
    stopped = _killed(daemon, monkeypatch, write_id, "before")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = NULL WHERE id = ?", (stopped,))
    _edited(fake, kept)

    answer = _revert(daemon, write_id)

    assert answer["code"] == "invalid_value", answer
    assert f"by write {stopped}, which was stopped before or while" in answer["error"], answer
    assert _row(daemon, stopped)["state"] == "unknown"


def test_a_row_of_a_revert_says_no_request_went_until_the_first_goes(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _kept, _made = _appended(daemon, fake)
    before = _killed(daemon, monkeypatch, write_id, "before")
    assert json.loads(_row(daemon, before)["after_json"]) == {"unsent": True}
    with daemon.conn:  # not this one: a revert stopped is passed over with it
        daemon.conn.execute("UPDATE writes SET state = 'failed' WHERE id = ?", (before,))
    after = _killed(daemon, monkeypatch, write_id, "after")
    assert "unsent" not in json.loads(_row(daemon, after)["after_json"] or "{}")


# -- the revert of a replace ------------------------------------------------------------


def test_a_revert_of_a_replace_whose_old_blocks_stand_killed_before_it_sent_then_an_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old blocks all stand: the revert only trashes the new ones."""
    write_id, stood, new, before = _stopped_before_the_trash(daemon, fake, old=2, new=3)
    stopped = _killed(daemon, monkeypatch, write_id, "before")
    was = _edited(fake, stood[0])

    _conflict(daemon, fake, write_id, stopped)

    assert fake.block_ids(P1) == [*stood, *new]
    _undo(fake, stood[0], was)
    answer = _revert(daemon, write_id)
    assert answer["ok"] is True, answer
    assert _read(daemon)["markdown"] == before


def test_a_revert_of_a_replace_killed_before_it_wrote_the_body_before_then_an_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old blocks are in the trash: the revert writes the body before at the
    end first, and was killed before its first append."""
    write_id, before, _after = _replaced(daemon, fake, old=3, new=2)
    new = fake.block_ids(P1)
    stopped = _killed(daemon, monkeypatch, write_id, "before")
    was = _edited(fake, new[0])

    _conflict(daemon, fake, write_id, stopped)

    assert fake.block_ids(P1) == new
    _undo(fake, new[0], was)
    answer = _revert(daemon, write_id)
    assert answer["ok"] is True, answer
    assert _read(daemon)["markdown"] == before


# -- the revert of a delete_blocks ------------------------------------------------------


def test_a_revert_of_a_delete_killed_before_it_restored_then_an_edit_is_a_version_conflict(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", f"p {n}") for n in range(3)])
    first, *_rest = fake.block_ids(P1)
    done = _delete(daemon, fake.block_ids(P1)[2:])
    assert done["ok"] is True, done
    stopped = _killed(daemon, monkeypatch, done["write_id"], "before")
    _edited(fake, first)

    _conflict(daemon, fake, done["write_id"], stopped)


@pytest.mark.parametrize("sends", ["delete_block", "append_block_children"])
def test_the_row_of_a_revert_says_a_request_went_before_it_goes(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, sends: str
) -> None:
    """A trash for the revert of an append, an append for that of a replace."""
    if sends == "delete_block":
        write_id, _kept, _made = _appended(daemon, fake)
    else:
        write_id, _before, _after = _replaced(daemon, fake, old=3, new=2)
    kept: list[dict[str, object]] = []
    send = getattr(daemon.client, sends)

    def sent(*args: object) -> dict:
        if not kept:
            row = daemon.conn.execute(
                "SELECT after_json FROM writes WHERE state = 'pending'").fetchone()
            kept.append(json.loads(row[0] or "{}"))
        return send(*args)

    monkeypatch.setattr(daemon.client, sends, sent)
    assert _revert(daemon, write_id)["ok"] is True
    assert kept and "unsent" not in kept[0], kept
