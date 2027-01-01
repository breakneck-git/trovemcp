"""A copy of a synced block whose original is not there: Notion says the copy has
children and answers 404 `object_not_found` to the listing of them. The copy is read
as one with no children, and the page round it is read and written as any other.
Only a copy that names its original, and only that answer: whatever else fails under
a block refuses the read. So live Notion answers where the original was deleted; where the
page of the original is in the trash it lists nothing under the copy, which is read the same.
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

from typing import Any

import pytest
from daemon import P1, Daemon
from db_fixtures import page_id
from fake_notion import FakeNotion
from support import FakeClock
from test_append_body import priced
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
from test_write_synced_copy import ORIGINAL, _copy, _setup, _version

from trove.settings import bare
from trove.sync import body_write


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


@pytest.mark.parametrize("nested", [False, True])
def test_a_copy_listed_empty_is_read_as_one_not_found(
    daemon: Daemon, fake: FakeNotion, nested: bool
) -> None:
    """Its block says `has_children` all the same."""
    _inside, copy = _setup(fake, nested=nested)
    whole = daemon.call(op="read_body", page_id=P1, with_ids=True)
    fake.put_children(copy["id"], [])

    empty = daemon.call(op="read_body", page_id=P1, with_ids=True)

    _lost(fake, copy)
    assert empty["ok"] is True, empty
    assert empty == daemon.call(op="read_body", page_id=P1, with_ids=True)
    assert (empty["markdown"], empty["lossless"]) == (whole["markdown"], False)
    assert empty["body_version"] != whole["body_version"]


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


@pytest.mark.parametrize("listed_first", [True, False])
def test_a_write_made_in_one_state_of_the_copy_is_put_back_in_the_other(
    daemon: Daemon, fake: FakeNotion, listed_first: bool
) -> None:
    """Listed empty, and not found."""
    _inside, copy = _setup(fake)
    [mine, _] = fake.block_ids(P1)
    fake.put_children(copy["id"], [])

    def listed(so: bool) -> None:
        fake.clear_failures() if so else _lost(fake, copy)

    for op, args in (("append_body", {"markdown": "added"}),
                     ("update_block", {"block_id": mine, "markdown": "mine 2"}),
                     ("delete_blocks", {"block_ids": [copy["id"]]})):
        listed(listed_first)
        made = _write(daemon, op, **args)
        assert made["ok"] is True, (op, made)
        listed(not listed_first)
        back = daemon.revert(made["write_id"])
        assert back["ok"] is True, (op, back)


def _with_original(fake: FakeNotion, *, nested: bool = False) -> tuple[str, dict[str, Any]]:
    """P1 holds a copy and, after it, its original (in a toggle when `nested`): the id of the
    block of the top level that is or holds the original, and the copy."""
    inside = block("paragraph", "inside the original")
    original = {**other("synced_block", {"synced_from": None}), "id": ORIGINAL,
                "has_children": True, "children": [inside]}
    copy = _copy()
    copy["children"] = [inside]
    top = block("toggle", "around", children=[original]) if nested else original
    _put(fake, P1, [block("paragraph", "mine"), copy, top])
    return top["id"], copy


@pytest.mark.parametrize("nested", [False, True])
def test_an_original_deleted_beside_its_copy_is_brought_back(
    daemon: Daemon, fake: FakeNotion, nested: bool
) -> None:
    top, _held = _with_original(fake, nested=nested)
    before = _version(daemon)

    made = _write(daemon, "delete_blocks", block_ids=[top])

    assert made["ok"] is True and made["revertible"] is True, made
    assert "warning" not in made, made
    assert made["body_version"] == _version(daemon) != before
    back = daemon.revert(made["write_id"])
    assert back["ok"] is True and "warning" not in back, back
    assert back["body_version"] == _version(daemon) == before


def test_a_delete_stopped_after_the_original_is_brought_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    top, _held = _with_original(fake)
    [mine, *_] = fake.block_ids(P1)
    before = _version(daemon)
    fake.fail(f"/blocks/{mine}$", 400, times=1, method="DELETE", code="validation_error")

    made = _write(daemon, "delete_blocks", block_ids=[top, mine])

    assert made["code"] == "partial_write", made
    back = daemon.revert(made["write_id"])
    assert back["ok"] is True and "warning" not in back, back
    assert _version(daemon) == before


def test_a_revert_that_brought_the_original_back_with_its_answer_lost_is_taken_up(
    daemon: Daemon, fake: FakeNotion
) -> None:
    top, _held = _with_original(fake)
    before = _version(daemon)
    made = _write(daemon, "delete_blocks", block_ids=[top])
    fake.fail(f"/blocks/{top}$", 502, times=1, method="PATCH", applied=True)
    # The first read is the one before it is brought back.
    fake.fail(f"/blocks/{top}$", 502, times=9, method="GET", after=1)
    fake.fail(f"/blocks/{P1}/children", 502, times=9, method="GET", after=1)
    lost = daemon.revert(made["write_id"])
    assert lost["code"] == "outcome_unknown", lost
    fake.clear_failures()

    again = daemon.revert(made["write_id"])

    assert again["ok"] is True, again
    assert _version(daemon) == before


def test_a_copy_deleted_after_its_original_is_as_it_was_but_for_what_it_lists(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Notion asks to wait before the second: the body is read again, and the copy, which
    lists nothing now, was changed by this write alone."""
    top, held = _with_original(fake)
    fake.fail(f"/blocks/{held['id']}$", 429, times=1, method="DELETE", retry_after="0")

    made = _write(daemon, "delete_blocks", block_ids=[top, held["id"]])

    assert made["ok"] is True and made["trashed"] == 2, made


def test_a_copy_that_lists_what_it_did_with_its_original_deleted_is_not_told_for_known(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Notion was not seen to answer so: the body after is read, not reckoned."""
    top, _held = _with_original(fake)
    monkeypatch.setattr(fake, "_original_in_trash", lambda block_id: None)

    made = _write(daemon, "delete_blocks", block_ids=[top])

    assert made["ok"] is True and made["revertible"] is False, made
    assert made["body_version"] is None and "warning" in made, made


def test_a_copy_deleted_with_an_original_in_it_takes_none_of_its_copies(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """What is in a copy lives on the page of its original, and stays there."""
    inner = {**other("synced_block", {"synced_from": None}), "has_children": True,
             "children": [block("paragraph", "deep")]}
    _inside, _held = _setup(fake)
    outer, of_inner = _copy(), _copy(inner["id"])
    outer["children"], of_inner["children"] = [inner], inner["children"]
    _put(fake, ORIGINAL, [inner])
    _put(fake, P1, [block("paragraph", "mine"), of_inner, outer])
    before = _version(daemon)

    made = _write(daemon, "delete_blocks", block_ids=[outer["id"]])

    assert made["ok"] is True and made["revertible"] is True, made
    assert made["body_version"] == _version(daemon), made
    back = daemon.revert(made["write_id"])
    assert back["ok"] is True and back["body_version"] == before, back


def test_an_original_deleted_with_no_copy_of_it_left_costs_no_read_after(
    daemon: Daemon, fake: FakeNotion
) -> None:
    top, held = _with_original(fake)
    version = _version(daemon)
    daemon.mark = len(fake.requests)

    made = daemon.call(op="delete_blocks", profile="editor", page_id=P1,
                       block_ids=[top, held["id"]], expected_body_version=version)

    read = [path for method, path in daemon.since_mark()
            if method == "GET" and path.startswith(f"/v1/blocks/{P1}/children")]
    assert len(read) == 1, daemon.since_mark()
    assert made["ok"] is True and made["body_version"] == _version(daemon), made


def test_replace_body_is_refused_for_the_copy_and_not_for_the_404(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _inside, copy = _setup(fake)
    there = _write(daemon, "replace_body", markdown="new")
    _lost(fake, copy)

    answer = _write(daemon, "replace_body", markdown="new")

    assert answer["ok"] is False and "HTTP 404" not in answer["error"], answer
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


# -- an original deleted among other blocks ---------------------------------------


OTHER = "00000000-0000-4000-8000-0000000000ef"


def _original(block_id: str = ORIGINAL, *inside: dict[str, Any]) -> dict[str, Any]:
    return {**other("synced_block", {"synced_from": None}), "id": block_id, "has_children": True,
            "children": [*inside] or [block("paragraph", "inside the original")]}


def _copy_as(original: dict[str, Any]) -> dict[str, Any]:
    return {**_copy(original["id"]), "children": [*original["children"]]}


def _reads(daemon: Daemon) -> int:
    """How many times the body of P1 was read since the mark."""
    return sum(method == "GET" and path.startswith(f"/v1/blocks/{P1}/children")
               for method, path in daemon.since_mark())


def _deleted_and_put_back(daemon: Daemon, fake: FakeNotion, gone: str, *, reads: int) -> None:
    """The delete of block `gone` gives the version of the body it leaves, by `reads` of it,
    and its revert the one before."""
    before = _version(daemon)
    daemon.mark = len(fake.requests)

    made = daemon.call(op="delete_blocks", profile="editor", page_id=P1, block_ids=[gone],
                       expected_body_version=before)

    assert made["ok"] is True and made["revertible"] is True and "warning" not in made, made
    assert _reads(daemon) == reads
    assert made["body_version"] == _version(daemon) != before
    back = daemon.revert(made["write_id"])
    assert back["ok"] is True and back["body_version"] == _version(daemon) == before, back


def test_another_block_deleted_beside_an_original_and_its_copy_costs_no_read_after(
    daemon: Daemon, fake: FakeNotion
) -> None:
    original, last = _original(), block("paragraph", "last")
    _put(fake, P1, [_copy_as(original), original, last])

    _deleted_and_put_back(daemon, fake, last["id"], reads=1)


@pytest.mark.parametrize("wrapped", [False, True], ids=["itself", "a block round it"])
def test_an_original_in_an_original_that_is_deleted_is_gone_for_its_copies_too(
    daemon: Daemon, fake: FakeNotion, wrapped: bool
) -> None:
    inner = _original(OTHER)
    outer = _original(ORIGINAL, inner)
    top = block("toggle", "around", children=[outer]) if wrapped else outer
    _put(fake, P1, [block("paragraph", "mine"), _copy_as(inner), top])

    _deleted_and_put_back(daemon, fake, top["id"], reads=2)


def test_copies_of_both_an_original_and_one_in_it_stay_empty(
    daemon: Daemon, fake: FakeNotion
) -> None:
    inner = _original(OTHER)
    outer = _original(ORIGINAL, inner)
    _put(fake, P1, [block("paragraph", "mine"), _copy_as(inner), _copy_as(outer), outer])

    _deleted_and_put_back(daemon, fake, outer["id"], reads=2)


def test_a_copy_in_a_toggle_whose_original_is_deleted(daemon: Daemon, fake: FakeNotion) -> None:
    original = _original()
    _put(fake, P1, [block("toggle", "holds", children=[_copy_as(original)]), original])

    _deleted_and_put_back(daemon, fake, original["id"], reads=2)


def test_a_block_that_holds_a_copy_deleted_after_its_original_and_a_wait(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The body is read again before the second: the copy in it lists nothing now, by the
    first alone."""
    original = _original()
    holds = block("toggle", "holds", children=[block("paragraph", "beside"), _copy_as(original)])
    _put(fake, P1, [block("paragraph", "mine"), holds, original])
    fake.fail(f"/blocks/{holds['id']}$", 429, times=1, method="DELETE", retry_after="0")

    made = _write(daemon, "delete_blocks", block_ids=[original["id"], holds["id"]])

    assert made["ok"] is True and made["trashed"] == 2, made
    assert made["body_version"] == _version(daemon)


@pytest.mark.parametrize("payload", [
    {"synced_from": "x"}, {"synced_from": ["x"]}, {"synced_from": {}},
    {"synced_from": {"type": "block_id", "block_id": None}},
    {"synced_from": {"type": "block_id", "block_id": 5}}, "x", None,
], ids=["a text", "a list", "nothing", "null", "a number", "all a text", "all null"])
def test_a_copy_that_does_not_name_its_original_stops_no_write(
    daemon: Daemon, fake: FakeNotion, payload: Any
) -> None:
    original = _original()
    copy = {**_copy_as(original), "synced_block": payload}
    _put(fake, P1, [block("paragraph", "mine"), copy, original])

    made = _write(daemon, "delete_blocks", block_ids=[original["id"]])

    assert made["ok"] is True, made
    assert fake.deletes() == [original["id"]]


# -- the limit of one call --------------------------------------------------------


# The body: P1 in 1, and 1 for each of the copy, its original and 10 toggles.
BODY_READS = 1 + 1 + 1 + 1 + 10


def _large(fake: FakeNotion) -> tuple[dict[str, Any], dict[str, Any]]:
    original = _original()
    copy = _copy_as(original)
    _put(fake, P1, [*[block("toggle", f"t{n}", children=[block("paragraph", "x")])
                      for n in range(10)], copy, original])
    return copy, original


def test_a_delete_that_leaves_a_copy_with_no_original_says_why_it_reads_the_body_twice(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy, original = _large(fake)
    priced(monkeypatch, BODY_READS + 4)

    alone = _write(daemon, "delete_blocks", block_ids=[original["id"]])

    assert alone["code"] == "body_too_large", alone
    assert "a copy of a synced block stays whose original goes" in alone["error"], alone
    assert "in the same call or before it" in alone["error"], alone
    assert fake.deletes() == []

    both = _write(daemon, "delete_blocks", block_ids=[original["id"], copy["id"]])

    assert both["ok"] is True and both["trashed"] == 2, both


def test_a_delete_too_large_without_the_second_read_does_not_blame_the_copy(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _copy_of_it, original = _large(fake)
    version = _version(daemon)
    priced(monkeypatch, BODY_READS - 2)

    answer = daemon.call(op="delete_blocks", profile="editor", page_id=P1,
                         block_ids=[original["id"]], expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert "original" not in answer["error"], answer


def _holds(name: str, *inside: dict[str, Any]) -> dict[str, Any]:
    return block("toggle", name, children=[*inside])


# What stands on the page beside the original, and the calls the refusal of its delete alone
# asks for. In them `o` is the original, `c0`, `c1`.. its copies, `t` and `u` toggles.
SHAPES: dict[str, tuple[Any, list[list[str]]]] = {
    "copies at the top": (lambda o, c, t, u: [*c, o], [["c0", "c1", "o"]]),
    "a copy alone in a block": (lambda o, c, t, u: [t(c[0]), c[1], o], [["t", "c1", "o"]]),
    "a copy beside another block": (
        lambda o, c, t, u: [t(block("paragraph", "b"), *c), o], [["c0", "c1", "o"]]),
    "the original alone in a block": (lambda o, c, t, u: [*c, t(o)], [["c0", "c1", "t"]]),
    "all in one block": (lambda o, c, t, u: [t(*c, o)], [["t"]]),
    "a copy alone in a block alone in a block": (
        lambda o, c, t, u: [t(u(c[0])), c[1], o], [["t", "c1", "o"]]),
}


def _shape(fake: FakeNotion, shape: str) -> dict[str, str]:
    """The page of that shape, 30 toggles before it, and the ids of its blocks by name."""
    original = _original()
    copies = [{**_copy_as(original), "id": f"00000000-0000-4000-8000-0000000000c{n}"}
              for n in range(2)]
    ids = {"o": original["id"], **{f"c{n}": c["id"] for n, c in enumerate(copies)}}

    def named(name: str) -> Any:
        def make(*inside: dict[str, Any]) -> dict[str, Any]:
            made = _holds(name, *inside)
            ids[name] = made["id"]
            return made
        return make

    body = SHAPES[shape][0](original, copies, named("t"), named("u"))
    _put(fake, P1, [*(_holds(f"x{n}", block("paragraph", "x")) for n in range(30)), *body])
    return ids


def _body_requests(daemon: Daemon, fake: FakeNotion) -> int:
    """Those of a write that reads the body of P1 once: the page before it and again right
    before the first that writes, and the children of the page and of its blocks."""
    daemon.mark = len(fake.requests)
    _version(daemon)
    return 2 + sum(path.partition("?")[0].endswith("/children")
                   for _m, path in daemon.since_mark())


@pytest.mark.parametrize("apart", [False, True], ids=["in the same call", "in a call before"])
@pytest.mark.parametrize("shape", SHAPES)
def test_the_advice_of_a_delete_that_leaves_a_copy_with_no_original_is_one_that_goes(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, shape: str, apart: bool
) -> None:
    """Carried out as it is said. `apart`: one call has no time for all of it."""
    ids = _shape(fake, shape)
    [together] = SHAPES[shape][1]
    if apart and len(together) == 1:
        pytest.skip("one block is one call")
    priced(monkeypatch, _body_requests(daemon, fake) + len(together) - apart)

    alone = _write(daemon, "delete_blocks", block_ids=[ids["o"]])

    assert alone["code"] == "body_too_large" and fake.deletes() == [], alone
    said = alone["error"].partition("a copy of a synced block stays whose original goes; ")[2]
    assert said, alone
    others = [ids[name] for name in together if name != "o"]
    before, _, then = said.partition("; then ")
    assert ("before it, in a call of their own" in said) == apart, said
    assert ("in the same call" in said) == (not apart), said
    # A block goes in place of the original in it: only the copies may go before.
    assert ("or before it" in said) == (
        not apart and all(name[0] in "co" for name in together)), said
    assert said.count("(any text of its own goes too)") == sum(
        name in "tu" for name in together), said
    if apart:
        first = [i for i in others if i in before]
        last = [i for i in others if i in then] or [ids["o"]]
        assert {*first, *last} == {ids[name] for name in together}, said
        calls = [first, last]
    else:
        assert all(i in before for i in others), said
        calls = [[ids[name] for name in together]]
    assert not any(ids[name] in said for name in ids if name not in together), said
    for block_ids in calls:
        answer = _write(daemon, "delete_blocks", block_ids=block_ids)
        assert answer["ok"] is True and answer["left"] == [], answer
    assert len(fake.block_ids(P1)) == 30 + (shape == "a copy beside another block")


def test_the_advice_counts_what_a_call_spends_before_it_reads_the_body(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read of where the page is leaves no time to delete all of it in one call."""
    ids = _shape(fake, "copies at the top")
    clock = priced(monkeypatch, _body_requests(daemon, fake) + 3)
    fake.slow("GET", lambda: setattr(clock, "now", clock.now + 1))

    alone = _write(daemon, "delete_blocks", block_ids=[ids["o"]])

    assert alone["code"] == "body_too_large" and fake.deletes() == [], alone
    assert alone["error"].endswith(
        f"delete the copies on the page ({ids['c0']}, {ids['c1']}) before it, in a call of their "
        "own"), alone
    together = _write(daemon, "delete_blocks", block_ids=[ids["c0"], ids["c1"], ids["o"]])
    assert together["code"] == "body_too_large" and fake.deletes() == [], together
    for block_ids in ([ids["c0"], ids["c1"]], [ids["o"]]):
        answer = _write(daemon, "delete_blocks", block_ids=block_ids)
        assert answer["ok"] is True and answer["left"] == [], answer


def test_the_advice_names_what_was_asked_for_and_is_to_go_in_the_call_before(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The original of a copy asked for holds nothing but a copy of the other original asked
    for: it goes first, and its copy with it."""
    original = _original()
    outer = _original("00000000-0000-4000-8000-0000000000b0", _copy_as(original))
    copy = {**_copy_as(outer), "id": "00000000-0000-4000-8000-0000000000b1"}
    _put(fake, P1, [*(_holds(f"x{n}", block("paragraph", "x")) for n in range(30)),
                    outer, copy, original])
    priced(monkeypatch, _body_requests(daemon, fake) + 2)

    answer = _write(daemon, "delete_blocks", block_ids=[original["id"], copy["id"]])

    assert answer["code"] == "body_too_large" and fake.deletes() == [], answer
    said = answer["error"].partition("whose original goes; ")[2]
    first, _, rest = said.partition(" before it, in a call of their own")
    assert outer["id"] in first and copy["id"] in first, said
    assert rest == f", and leave {copy['id']} out of this one", said
    for block_ids in ([outer["id"], copy["id"]], [original["id"]]):
        gone = _write(daemon, "delete_blocks", block_ids=block_ids)
        assert gone["ok"] is True and gone["left"] == [], gone
    assert len(fake.block_ids(P1)) == 30


def test_a_block_asked_for_that_a_copy_lists_too_is_one_block_of_the_advice(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = _original()
    copy = {**_copy_as(original), "id": "00000000-0000-4000-8000-0000000000c0"}
    line = block("paragraph", "line")
    other = _original("00000000-0000-4000-8000-0000000000b0", line, block("paragraph", "stays"))
    _put(fake, P1, [*(_holds(f"x{n}", block("paragraph", "x")) for n in range(30)),
                    copy, {**_copy_as(other), "id": "00000000-0000-4000-8000-0000000000b1"},
                    other, original])
    priced(monkeypatch, _body_requests(daemon, fake) + 3)

    answer = _write(daemon, "delete_blocks", block_ids=[line["id"], original["id"]])

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith(
        f"delete the copies on the page ({copy['id']}) in the same call or before it"), answer


def test_no_advice_on_copies_is_given_where_none_loses_its_original(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body is read once more for a block left with nothing in it."""
    line = block("paragraph", "x")
    _put(fake, P1, [*(_holds(f"x{n}", block("paragraph", "x")) for n in range(30)),
                    _holds("t", line)])
    priced(monkeypatch, _body_requests(daemon, fake) + 1)

    answer = _write(daemon, "delete_blocks", block_ids=[line["id"]])

    assert answer["code"] == "body_too_large", answer
    assert "original" not in answer["error"] and "delete block" not in answer["error"], answer


def test_the_advice_goes_over_the_blocks_once_and_not_for_each_asked_for(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """5000 blocks, 4000 of them asked for, took over a minute."""
    original = _original()
    lines = [block("paragraph", f"p{n}") for n in range(500)]
    live = [original, {**_copy_as(original), "id": "00000000-0000-4000-8000-0000000000c0"}, *lines]
    looked = [0]

    def counted(block_id: str) -> str:
        looked[0] += 1
        return bare(block_id)

    gone = {bare(original["id"]), *(bare(b["id"]) for b in lines[:400])}
    monkeypatch.setattr("trove.sync.body_write.bare", counted)

    body_write._without_orphans(live, gone, 0.0)

    assert 0 < looked[0] < 20 * len(live)


def test_no_advice_is_given_where_none_goes(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One call reads the body and trashes one block: not the copies, nor those before it."""
    ids = _shape(fake, "copies at the top")
    version = _version(daemon)
    priced(monkeypatch, _body_requests(daemon, fake) + 1)

    alone = daemon.call(op="delete_blocks", profile="editor", page_id=P1, block_ids=[ids["o"]],
                        expected_body_version=version)

    assert alone["code"] == "body_too_large", alone
    assert alone["error"].endswith("nothing was written"), alone


def test_no_advice_is_given_where_the_rest_does_not_go_without_the_copies(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One call has the time for the copies, and none for all the blocks asked for."""
    ids = _shape(fake, "copies at the top")
    others = fake.block_ids(P1)[:20]
    version = _version(daemon)
    priced(monkeypatch, _body_requests(daemon, fake) + 2)

    answer = daemon.call(op="delete_blocks", profile="editor", page_id=P1,
                         block_ids=[*others, ids["o"]], expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith("nothing was written"), answer


def test_no_advice_is_given_where_a_copy_stands_in_a_copy_of_another_block(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What is in a copy lives with its original: it is not deleted here."""
    original = _original()
    outer = _original(OTHER, _copy_as(original))
    _put(fake, outer["id"], outer["children"])
    _put(fake, P1, [*(_holds(f"x{n}", block("paragraph", "x")) for n in range(30)),
                    _copy_as(outer), original])
    version = _version(daemon)
    priced(monkeypatch, _body_requests(daemon, fake) + 5)

    answer = daemon.call(op="delete_blocks", profile="editor", page_id=P1,
                         block_ids=[original["id"]], expected_body_version=version)

    assert answer["code"] == "body_too_large", answer
    assert answer["error"].endswith("nothing was written"), answer
