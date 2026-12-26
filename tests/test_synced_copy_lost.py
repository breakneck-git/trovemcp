"""A copy of a synced block whose original is not there: Notion says the copy has
children and answers 404 `object_not_found` to the listing of them. The copy is read
as one with no children, and the page round it is read and written as any other.
Only a copy that names its original, and only that answer: whatever else fails under
a block refuses the read. What Notion answers of such a copy was not seen live. Notion is
the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

from typing import Any

import pytest
from daemon import P1, Daemon
from db_fixtures import page_id
from fake_notion import FakeNotion
from support import FakeClock
from test_body import block, other
from test_read_body import _put
from test_sync_bodies import (
    DS_A,
    T0,
    loan,
    put_body,
    run_once,
    runner_for,
    settings_for,
    stored,
)
from test_sync_bodies import fake as sync_fake  # noqa: F401
from test_write_synced_copy import _copy, _setup, _version


def _lost(fake: FakeNotion, held: dict[str, Any], status: int = 404, **how: Any) -> None:
    """The children of the block `held` are answered `status` from here on."""
    fake.fail(f"/blocks/{held['id']}/children", status, times=999, method="GET",
              code="object_not_found" if status == 404 else "scripted_failure", **how)


def _write(daemon: Daemon, op: str, **args: Any) -> dict[str, Any]:
    return daemon.call(op=op, profile="editor", page_id=P1,
                       expected_body_version=_version(daemon), **args)


def _refused_as_unread(answer: dict[str, Any], status: int = 404) -> None:
    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert f"HTTP {status}" in answer["error"], answer


# -- read ------------------------------------------------------------------------


@pytest.mark.parametrize("nested", [False, True])
def test_read_body_gives_the_page_round_the_copy(
    daemon: Daemon, fake: FakeNotion, nested: bool
) -> None:
    _inside, copy = _setup(fake, nested=nested)
    whole = daemon.call(op="read_body", page_id=P1, with_ids=True)
    _lost(fake, copy)

    answer = daemon.call(op="read_body", page_id=P1, with_ids=True)

    assert answer["ok"] is True, answer
    assert "mine" in answer["markdown"] and copy["id"] in answer["markdown"]
    # The text of a copy is in no markdown: nothing of it is lost with the original.
    assert (answer["markdown"], answer["lossless"]) == (whole["markdown"], False)


def test_the_sync_keeps_the_body_round_the_copy(conn, sync_fake) -> None:  # noqa: F811
    copy = _copy()
    sync_fake.put_page(DS_A, loan(1))
    put_body(sync_fake, page_id(1), [block("paragraph", "mine"), copy])
    _lost(sync_fake, copy)
    clock = FakeClock(T0, stop_after=1)

    run_once(runner_for(conn, sync_fake, clock, settings_for()), clock)

    row = stored(conn, 1)
    assert row is not None and "mine" in row["markdown"], row
    assert row["error"] is None and row["lossless"] == 0, row


def test_a_copy_lost_on_its_second_page_of_children_has_none(
    daemon: Daemon, fake: FakeNotion
) -> None:
    copy = _copy()
    copy["children"] = [block("paragraph", f"line {i}") for i in range(101)]
    _put(fake, P1, [block("paragraph", "mine"), copy])
    _lost(fake, copy, after=1)

    second = _version(daemon)

    listed = [r for r in fake.requests if f"/blocks/{copy['id']}/children" in r[1]]
    assert len(listed) == 2, listed
    # The first page of them is not kept: the body is as when that is not answered either.
    assert _version(daemon) == second


# -- refused, as any body not read whole -----------------------------------------


@pytest.mark.parametrize("status", [403, 500])
def test_a_copy_not_answered_for_another_reason_refuses_the_read(
    daemon: Daemon, fake: FakeNotion, status: int
) -> None:
    _inside, copy = _setup(fake)
    _lost(fake, copy, status)
    _refused_as_unread(daemon.call(op="read_body", page_id=P1), status)


@pytest.mark.parametrize("payload", [{"synced_from": None}, {}, None])
def test_an_original_or_a_synced_block_that_does_not_say_refuses_the_read(
    daemon: Daemon, fake: FakeNotion, payload: dict[str, Any] | None
) -> None:
    """The second and the third may be originals: `delete_blocks` would take with one
    what was never seen."""
    held = {**other("synced_block"), "synced_block": payload, "has_children": True}
    _setup(fake, copy=held)
    _lost(fake, held)
    _refused_as_unread(daemon.call(op="read_body", page_id=P1))


def test_a_block_lost_inside_a_copy_refuses_the_read(daemon: Daemon, fake: FakeNotion) -> None:
    toggle = block("toggle", "around", children=[block("paragraph", "deep")])
    copy = _copy()
    copy["children"] = [toggle]
    _put(fake, P1, [block("paragraph", "mine"), copy])
    _lost(fake, toggle)
    _refused_as_unread(daemon.call(op="read_body", page_id=P1))


# -- written ---------------------------------------------------------------------


def test_the_page_round_the_copy_is_written_and_put_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inside, copy = _setup(fake)
    [mine, _] = fake.block_ids(P1)
    _lost(fake, copy)
    before = daemon.call(op="read_body", page_id=P1)["markdown"]

    for op, args in (("append_body", {"markdown": "added"}),
                     ("update_block", {"block_id": mine, "markdown": "mine 2"}),
                     ("delete_blocks", {"block_ids": [copy["id"]]})):
        made = _write(daemon, op, **args)
        assert made["ok"] is True, (op, made)
        assert daemon.call(op="read_body", page_id=P1)["markdown"] != before, op
        back = daemon.revert(made["write_id"])
        assert back["ok"] is True, (op, back)
        assert daemon.call(op="read_body", page_id=P1)["markdown"] == before, op


def test_replace_body_is_refused_for_the_copy_and_not_for_the_404(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inside, copy = _setup(fake)
    there = _write(daemon, "replace_body", markdown="new")
    _lost(fake, copy)

    answer = _write(daemon, "replace_body", markdown="new")

    assert answer["ok"] is False and "404" not in answer["error"], answer
    assert (answer["code"], answer["error"]) == (there["code"], there["error"])


def test_a_write_made_before_the_loss_is_not_put_back(daemon: Daemon, fake: FakeNotion) -> None:
    """The version of the body holds the children of the copy, so it is another one now;
    read again, the page is written."""
    _inside, copy = _setup(fake)
    [mine, _] = fake.block_ids(P1)
    made = _write(daemon, "update_block", block_id=mine, markdown="mine 2")
    assert made["ok"] is True, made
    _lost(fake, copy)
    sent = len(fake.block_updates())

    answer = daemon.revert(made["write_id"])

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert len(fake.block_updates()) == sent
    assert _write(daemon, "update_block", block_id=mine, markdown="mine")["ok"] is True
