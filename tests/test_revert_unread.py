"""The revert of a write that landed, the body after it not read: Notion failed that
read, so the row of the write says `unknown` for the body it left, and keeps what
tells that body (`left_as`). The revert reads the body then: it goes on from the body
the write left, and from any other is `version_conflict`, nothing sent.

- `append_body` and `replace_body`, one that failed part way too.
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
from test_read_body import _put
from test_replace_body import _replace
from test_write_trash_revert import PROFILES_2

from trove.catalog import Catalog
from trove.sync.write_journal import trim_past_keep

BODY = f"^/v1/blocks/{P1}/children"
LONG = "\n\n".join(f"p{n}" for n in range(150)) + "\n"  # two requests
NOT_LEFT = ("the body is not the one write {id} left: it could not be read then, and someone "
            "edited it since, or Notion keeps the text in another form; nothing was written; ")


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


def test_a_write_whose_answer_was_lost_keeps_nothing_to_tell_its_body_by(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The second of its requests landed or not: which body it left is not known."""
    _paragraphs(fake, "kept")
    version = _version(daemon)
    fake.fail(BODY, 502, 1, method="PATCH", after=1, applied=True)
    lost = _unread(fake, lambda: _append(daemon, LONG, expected_body_version=version))
    assert lost["code"] == "outcome_unknown", lost
    assert "left_as" not in _after(daemon, lost["write_id"])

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
