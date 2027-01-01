"""The `revert` of a write whose revert before it ended with its outcome not known: the answer to
its one request was lost, its daemon stopped, or a bug ended it once the request had gone. Where
what the write changed is as it was before it, there is nothing to revert; where that revert may
have left it so, nobody is said to have edited it. Nothing is sent to Notion in either, and an edit
of someone else's stays. Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import copy
import json
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from daemon import DS_OTHER, P1, P4, PROFILES, Daemon, page_id, text
from fake_notion import FakeNotion, database_of
from test_body import block
from test_read_body import _put
from test_revert_held_row import (  # noqa: F401 - a fixture
    PROFILE,
    _created,
    _database,
    _moved,
    _named,
    _options,
    _view_filled,
    _viewed,
    full_fake,
)
from test_write_admin import admin_daemon  # noqa: F401 - a fixture
from test_write_update_window import MANY, OURS, crowd, set_owner

from trove.notion import REQUEST_S
from trove.sync import write_place
from trove.sync.write_journal import STOPPED, UNSENT, landed_then_failed
from trove.write_protocol import ANSWER_MARGIN_S, ANSWER_TIMEOUT_S

KINDS = pytest.mark.parametrize("op", ["update_block", "update_page"])
# How a revert ends with its outcome not known, and whether its request landed.
ENDED = [("lost", True), ("stopped", True), ("broke", True), ("pending", True), ("lost", False),
         ("stopped", False)]
LANDED = pytest.mark.parametrize("ended", [how for how, landed in ENDED if landed])
DEEP = pytest.mark.parametrize("deep", [0, 1], ids=["of the write", "of its revert"])


@pytest.fixture(name="whole")
def _whole(daemon: Daemon, fake: FakeNotion) -> Daemon:
    """A daemon with a page of three blocks, and a profile that may do all."""
    daemon.profiles_path.write_text(PROFILES + '\n[profiles.whole]\nadmin = ["*"]\n')
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    return daemon


def _ended_so(daemon: Daemon, fake: FakeNotion, write_id: int, ended: str, landed: bool = True,
              profile: str = "whole", method: str = "PATCH") -> int:
    """The row of a revert of `write_id` whose request landed or not, its outcome not known."""
    fake.fail("^/v1/", 502, 1, method=method, applied=landed,
              then=lambda: fake.fail("^/v1/", 500, 60, method="GET"))
    answer = daemon.revert(write_id, profile=profile)
    fake.clear_failures()
    assert answer["code"] == "outcome_unknown", answer
    row: int = answer["write_id"]
    with daemon.conn:
        if ended == "stopped":
            daemon.conn.execute("UPDATE writes SET reason = ? WHERE id = ?", (STOPPED, row))
        elif ended == "pending":  # its row could not be closed
            daemon.conn.execute("UPDATE writes SET state = 'pending', reason = NULL, "
                                "finished_at = NULL WHERE id = ?", (row,))
        elif ended == "broke":
            daemon.conn.execute("UPDATE writes SET state = 'failed', reason = ? WHERE id = ?",
                                (landed_then_failed(RuntimeError()), row))
    return row


def _asked(daemon: Daemon, fake: FakeNotion, op: str, deep: int) -> int:
    """A write of one value of the page, or (`deep`) the revert of it, done."""
    answer = daemon.call(
        op=op, profile="whole", page_id=P1,
        **({"block_id": fake.block_ids(P1)[1], "markdown": "new",
            "expected_body_version": daemon.read_ok()["body_version"]}
           if op == "update_block" else
           {"properties": {"Amount": 7}, "expected_version": daemon.version(P1)}))
    for _ in range(deep):
        assert answer["ok"] is True, answer
        answer = daemon.revert(answer["write_id"], profile="whole")
    assert answer["ok"] is True, answer
    return int(answer["write_id"])


def _edit(fake: FakeNotion, op: str, what: str) -> None:
    """Someone's edit: of what the write changed (`the same`), or of something beside it."""
    props, blocks = fake.page(P1)["properties"], fake._children[P1]
    if what == "the same" and op == "update_block":
        blocks[1]["paragraph"]["rich_text"] = text("their words")
    elif what == "the same":
        props["Amount"]["number"] = 99
    elif what == "another" and op == "update_block":
        blocks.append(block("paragraph", "theirs"))
    elif what == "another":
        props["Done"]["checkbox"] = True


def _held(fake: FakeNotion) -> Any:
    return copy.deepcopy((fake.page(P1)["properties"], fake.page(P1).get("icon"),
                          fake._children.get(P1)))


def _said(daemon: Daemon, fake: FakeNotion, write_id: int, code: str,
          profile: str = "whole") -> str:
    """What the refused revert of `write_id` says, nothing written and nothing changed by it."""
    held, daemon.mark = _held(fake), len(fake.requests)
    answer = daemon.revert(write_id, profile=profile)
    assert (answer["ok"], answer.get("code")) == (False, code), answer
    assert daemon.sent() == [] and _held(fake) == held
    return str(answer["error"])


def _nothing_left(write_id: int, by: int) -> str:
    return (f"nothing to revert: what write {write_id} changed is as it was before it, by write "
            f"{by}, whose outcome is not known, or by an edit")


def _not_told(write_id: int, by: int) -> str:
    return (f"the outcome of write {by}, a revert of write {write_id}, is not known, nor whether "
            "that one left it so or someone edited it")


@KINDS
@DEEP
@LANDED
@pytest.mark.parametrize("edited", ["nothing", "another"])
def test_after_a_revert_that_landed_there_is_nothing_to_revert(
    whole: Daemon, fake: FakeNotion, op: str, deep: int, ended: str, edited: str
) -> None:
    write_id = _asked(whole, fake, op, deep)
    by = _ended_so(whole, fake, write_id, ended)
    _edit(fake, op, edited)

    said = _said(whole, fake, write_id, "invalid_value")

    assert said.endswith(_nothing_left(write_id, by)), said


@KINDS
@DEEP
@pytest.mark.parametrize(("ended", "landed"), ENDED)
def test_a_value_neither_as_before_nor_as_the_write_left_it_is_laid_to_no_one(
    whole: Daemon, fake: FakeNotion, op: str, deep: int, ended: str, landed: bool
) -> None:
    write_id = _asked(whole, fake, op, deep)
    by = _ended_so(whole, fake, write_id, ended, landed)
    _edit(fake, op, "the same")

    said = _said(whole, fake, write_id,
                 "invalid_value" if op == "update_block" else "version_conflict")

    assert _not_told(write_id, by) in said, said
    if op == "update_block":
        assert "has changed" not in said, said
        assert said.partition("; nothing was written: ")[2].startswith(
            f"read_body, then update_block block {fake.block_ids(P1)[1]} with 'before' of write "
            f"{write_id} (tool list_writes)"), said
    else:
        assert said.endswith(f"; what was there before write {write_id} is in 'before' of it "
                             "(tool list_writes)"), said


@DEEP
@pytest.mark.parametrize("ended", ["lost", "stopped"])
def test_an_edit_beside_a_value_still_as_the_write_left_it_is_said_to_be_one(
    whole: Daemon, fake: FakeNotion, deep: int, ended: str
) -> None:
    write_id = _asked(whole, fake, "update_page", deep)
    _ended_so(whole, fake, write_id, ended, landed=False)
    _edit(fake, "update_page", "another")

    said = _said(whole, fake, write_id, "version_conflict")

    assert said.endswith("the page changed after it was read: Done; read it again"), said


@KINDS
@DEEP
@pytest.mark.parametrize("ended", ["lost", "stopped"])
def test_a_revert_that_did_not_land_is_made_by_the_next(
    whole: Daemon, fake: FakeNotion, op: str, deep: int, ended: str
) -> None:
    write_id = _asked(whole, fake, op, deep)
    _ended_so(whole, fake, write_id, ended, landed=False)

    answer = whole.revert(write_id, profile="whole")

    assert answer["ok"] is True, answer
    assert fake.page(P1)["properties"]["Amount"]["number"] == (7 if deep and op == "update_page"
                                                               else 1)
    assert whole.read_ok()["markdown"].split("\n\n")[1].strip() == (
        "new" if deep and op == "update_block" else "old 1")


@KINDS
@pytest.mark.parametrize("landed", [True, False])
def test_of_two_such_reverts_the_last_is_named(
    whole: Daemon, fake: FakeNotion, op: str, landed: bool
) -> None:
    write_id = _asked(whole, fake, op, 0)
    _ended_so(whole, fake, write_id, "lost", landed=False)
    by = _ended_so(whole, fake, write_id, "lost", landed)
    if not landed:
        _edit(fake, op, "the same")

    said = _said(whole, fake, write_id, "version_conflict" if not landed and op == "update_page"
                 else "invalid_value")

    assert (_nothing_left if landed else _not_told)(write_id, by) in said, said


@KINDS
def test_an_edit_with_no_revert_before_it_is_said_to_be_one(
    whole: Daemon, fake: FakeNotion, op: str
) -> None:
    """Of the value the write changed, back to what it was before too."""
    write_id = _asked(whole, fake, op, 0)
    _edit(fake, op, "the same")
    assert "changed" in _said(whole, fake, write_id, "version_conflict")
    if op == "update_page":
        fake.page(P1)["properties"]["Amount"]["number"] = 1
    else:
        fake._children[P1][1]["paragraph"]["rich_text"] = text("old 1")

    assert "changed" in _said(whole, fake, write_id, "version_conflict")


def test_a_revert_stopped_before_its_request_left_nothing_so(
    whole: Daemon, fake: FakeNotion
) -> None:
    write_id = _asked(whole, fake, "update_block", 0)
    by = _ended_so(whole, fake, write_id, "stopped", landed=False)
    with whole.conn:
        whole.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                           (json.dumps({UNSENT: True}), by))
    _edit(fake, "update_block", "the same")

    assert "the body has changed since it was read" in _said(
        whole, fake, write_id, "version_conflict")


def test_a_block_whose_text_does_not_carry_all_of_it_is_not_said_to_be_as_before(
    whole: Daemon, fake: FakeNotion
) -> None:
    """It reads the same, but someone has given it a colour."""
    write_id = _asked(whole, fake, "update_block", 0)
    by = _ended_so(whole, fake, write_id, "lost")
    fake._children[P1][1]["paragraph"]["color"] = "red"

    assert _not_told(write_id, by) in _said(whole, fake, write_id, "invalid_value")


def test_a_block_no_longer_there_is_laid_to_no_one(whole: Daemon, fake: FakeNotion) -> None:
    write_id = _asked(whole, fake, "update_block", 0)
    by = _ended_so(whole, fake, write_id, "lost")
    del fake._children[P1][1]

    assert _not_told(write_id, by) in _said(whole, fake, write_id, "invalid_value")


def test_the_start_of_a_list_set_since_is_told_the_one_way_that_goes(
    whole: Daemon, fake: FakeNotion
) -> None:
    """The body is as the write left it but for that: the revert before did not land."""
    _put(fake, P1, [block("numbered_list_item", f"old {n}") for n in range(3)])
    write_id = int(whole.call(
        op="update_block", profile="whole", page_id=P1, block_id=fake.block_ids(P1)[1],
        markdown="1. new", expected_body_version=whole.read_ok()["body_version"])["write_id"])
    _ended_so(whole, fake, write_id, "lost", landed=False)
    fake._children[P1][0]["numbered_list_item"]["list_start_index"] = 5

    assert "set the list to start at 1" in _said(whole, fake, write_id, "version_conflict")


def _long_written(daemon: Daemon, fake: FakeNotion, had: list[str] = MANY) -> int:
    """A write of a list of 30 (`had`), of which the page shows the 25 that stay, a number and
    the icon."""
    crowd(daemon, fake, had)
    answer = daemon.call(op="update_page", profile="whole", page_id=P4,
                         expected_version=daemon.version(P4),
                         properties={"Owner": [*had, OURS[-1]], "Amount": 7}, icon="🌱")
    assert answer["ok"] is True, answer
    return int(answer["write_id"])


@pytest.mark.parametrize("edited", [None, "the end of the list", "the icon", "the list unread"])
def test_a_long_list_and_an_icon_are_as_before_only_where_all_of_them_are(
    whole: Daemon, fake: FakeNotion, edited: str | None
) -> None:
    write_id = _long_written(whole, fake)
    by = _ended_so(whole, fake, write_id, "lost")
    if edited == "the end of the list":
        set_owner(fake, [*MANY[:-1], page_id(200)])
    elif edited == "the icon":
        fake.page(P4)["icon"] = {"type": "emoji", "emoji": "🔥"}
    elif edited is not None:  # the revert reads it, the look after does not
        fake.fail(f"^/v1/pages/{P4}/properties/", 500, 99, method="GET", after=1)

    said = _said(whole, fake, write_id, "invalid_value" if edited is None else "version_conflict")
    fake.clear_failures()

    assert (_nothing_left if edited is None else _not_told)(write_id, by) in said, said


def _reads(daemon: Daemon, fake: FakeNotion, write_id: int, by: int) -> range:
    """Which reads of the refused revert of `write_id` are for its words alone, those of the page
    and of its lists that it makes again once it is refused."""
    daemon.mark = len(fake.requests)
    assert _nothing_left(write_id, by) in str(daemon.revert(write_id, profile="whole")["error"])
    made = [path for method, path, _, _ in fake.requests[daemon.mark:] if method == "GET"]
    half = len(made) // 2
    assert made and made[:half] == made[half:], made
    return range(half, len(made))


@pytest.mark.parametrize("long", [False, True], ids=["a number", "a list and a number"])
@pytest.mark.parametrize(("status", "code"), [
    (429, "rate_limited"), (503, "service_unavailable"), (404, "object_not_found")])
def test_a_refusal_waits_for_no_read_of_what_stands_now(
    whole: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, long: bool, status: int,
    code: str
) -> None:
    """It is refused already: a read that fails is asked for once, and is the last one."""
    write_id = _long_written(whole, fake) if long else _asked(whole, fake, "update_page", 0)
    by = _ended_so(whole, fake, write_id, "lost")
    waited: list[float] = []
    monkeypatch.setattr(whole.client, "_sleep", waited.append)

    for nth in _reads(whole, fake, write_id, by):
        whole.mark = len(fake.requests)
        fake.fail("^/v1/", status, 99, "400" if status == 429 else None, method="GET", after=nth,
                  code=code)
        said = str(whole.revert(write_id, profile="whole")["error"])
        fake.clear_failures()

        assert _not_told(write_id, by) in said, (nth, said)
        assert len(fake.requests) == whole.mark + nth + 1, nth
        # No more than there is between any two requests.
        assert max(waited, default=0) <= whole.client._interval_s < 1, (nth, waited)


def test_a_refusal_reads_again_only_what_the_write_changed(
    whole: Daemon, fake: FakeNotion
) -> None:
    """Not the long list beside it, which the revert has read."""
    crowd(whole, fake, MANY)
    write_id = int(whole.call(op="update_page", profile="whole", page_id=P4,
                              expected_version=whole.version(P4),
                              properties={"Amount": 7})["write_id"])
    by = _ended_so(whole, fake, write_id, "lost")
    whole.mark = len(fake.requests)

    assert _nothing_left(write_id, by) in _said(whole, fake, write_id, "invalid_value")

    read = [path for _, path, _, _ in fake.requests[whole.mark:]]
    assert any("/properties/" in path for path in read[:-1]), read
    assert read[-1] == read[0] == f"/v1/pages/{P4}", read


def test_a_refusal_late_already_is_told_with_no_read_of_what_stands_now(
    whole: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one who asked waits for it no longer than `ANSWER_TIMEOUT_S`, and a read that hangs is
    given up after `REQUEST_S`."""
    write_id = _asked(whole, fake, "update_page", 0)
    by = _ended_so(whole, fake, write_id, "lost")
    first, *_ = _reads(whole, fake, write_id, by)
    late = ANSWER_TIMEOUT_S - ANSWER_MARGIN_S - REQUEST_S
    clock = time.monotonic
    for spent, reads in ((late - 5, 2 * first), (late + 1, first)):
        began = len(fake.requests)
        monkeypatch.setattr(write_place, "time", SimpleNamespace(
            monotonic=lambda spent=spent: clock() + spent))

        said = str(whole.revert(write_id, profile="whole")["error"])

        assert len(fake.requests) == began + reads, (spent, said)
        assert (_nothing_left if reads > first else _not_told)(write_id, by) in said, said


def test_a_refusal_late_once_the_page_is_read_reads_no_list_of_it(
    whole: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id = _long_written(whole, fake)
    by = _ended_so(whole, fake, write_id, "lost")
    first, *_ = _reads(whole, fake, write_id, by)
    clock, began = time.monotonic, len(fake.requests)
    monkeypatch.setattr(write_place, "time", SimpleNamespace(monotonic=lambda: clock() + (
        ANSWER_TIMEOUT_S if len(fake.requests) > began + first else 0)))

    said = str(whole.revert(write_id, profile="whole")["error"])

    assert len(fake.requests) == began + first + 1, said
    assert _not_told(write_id, by) in said, said


def test_a_list_grown_since_past_what_its_page_shows_is_not_as_before_where_it_cannot_be_read(
    whole: Daemon, fake: FakeNotion
) -> None:
    """The 25 its page shows are all there were before the write."""
    write_id = _long_written(whole, fake, MANY[:25])
    by = _ended_so(whole, fake, write_id, "lost")
    set_owner(fake, MANY)
    fake.fail(f"^/v1/pages/{P4}/properties/", 500, 99, method="GET", after=1)

    said = _said(whole, fake, write_id, "version_conflict")
    fake.clear_failures()

    assert _not_told(write_id, by) in said, said


def test_an_icon_set_since_is_laid_to_no_one_though_the_values_are_as_the_write_left_them(
    whole: Daemon, fake: FakeNotion
) -> None:
    """An icon alone is no edit to a revert: another field was edited too."""
    write_id = int(whole.call(op="update_page", profile="whole", page_id=P1, icon="🌱",
                              properties={"Amount": 7}, expected_version=whole.version(P1)
                              )["write_id"])
    by = _ended_so(whole, fake, write_id, "lost", landed=False)
    fake.page(P1)["icon"] = {"type": "emoji", "emoji": "🔥"}
    _edit(fake, "update_page", "another")

    assert _not_told(write_id, by) in _said(whole, fake, write_id, "version_conflict")


def test_a_page_moved_since_is_said_to_be_moved_alone(whole: Daemon, fake: FakeNotion) -> None:
    """A revert of its values does not move it."""
    write_id = _asked(whole, fake, "update_page", 0)
    _ended_so(whole, fake, write_id, "lost")
    fake.page(P1)["parent"] = {"type": "data_source_id", "data_source_id": DS_OTHER,
                               "database_id": database_of(DS_OTHER)}

    said = _said(whole, fake, write_id, "version_conflict")

    assert said.endswith("it is now in collection 'other_db'; wait for the sync"), said


@pytest.mark.parametrize("wrote", [_moved, _database, _named, _options, _viewed, _view_filled],
                         ids=lambda wrote: wrote.__name__)
def test_what_a_write_of_another_kind_left_is_laid_to_no_one(
    daemon: Daemon, wrote: Callable[[Daemon], dict]
) -> None:
    write_id = int(wrote(daemon)["write_id"])
    by = _ended_so(daemon, daemon.fake, write_id, "lost", profile=PROFILE,
                   method="POST" if wrote is _moved else "PATCH")

    said = _said(daemon, daemon.fake, write_id, "version_conflict", PROFILE)

    assert said.endswith(
        f"; {_not_told(write_id, by)}; what was there before write {write_id} is in 'before' of it "
        "(tool list_writes)"), said


def test_a_write_that_replaced_nothing_is_not_said_to_hold_what_was_there_before(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The revert of a page made, whose row cannot be read."""
    made = _created(daemon)
    by = _ended_so(daemon, fake, made["write_id"], "lost", profile=PROFILE)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET reason = CAST(x'fffe' AS TEXT) WHERE id = ?", (by,))
    fake.page(made["page"]["id"])["properties"]["Amount"]["number"] = 99

    said = _said(daemon, fake, made["write_id"], "version_conflict", PROFILE)

    assert said.endswith(f"; the journal row of write {by} cannot be read: whether that one left "
                         "it so or someone edited it is not known"), said
