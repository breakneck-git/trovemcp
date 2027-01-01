"""A page that goes to the trash while its body is read, or the page or the database above it:
Notion lists nothing under a block of it from then on, though the block says it has children,
and answers 200. Such a body is not whole: it is not answered, kept, compared nor written by.
A block that says so of a page out of the trash has none, and the body round it is whole.
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import dataclasses
import json
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from daemon import DS_MAIN, P1, Daemon
from db_fixtures import upsert_one
from fake_notion import FakeNotion, database_of
from support import FakeClock, aged
from test_append_body import journaled_revert
from test_body import block
from test_read_body import (
    CHILD,
    TOP,
    _at_look,
    _family,
    _put,
    daemon,  # noqa: F401 - a fixture, with a page outside databases
)
from test_revert_lands_late import _ended, _loses
from test_revert_taken_up import _stopped_at, _unknown
from test_server_write import Session, _config, _payload, _refusal, _session
from test_sync_bodies import (
    DS_A,
    LOANS,
    T0,
    loan,
    loose_page,
    page_id,
    put_body,
    queued,
    run_once,
    runner_for,
    settings_for,
    stored,
    worker_for,
)
from test_sync_bodies import fake as sync_fake  # noqa: F401
from test_write_create import age
from test_write_place_repeat import _going_on

from trove import body, body_held, db
from trove.settings import BodySettings, SyncSettings
from trove.sync import bodies, body_queue, body_read

DATABASE = database_of(DS_MAIN)
WHOLE = "first\n\n- item\n\n  inside\n\nlast\n"


def _blocks() -> list[dict]:
    return [block("paragraph", "first"),
            block("bulleted_list_item", "item", children=[block("paragraph", "inside")]),
            block("paragraph", "last")]


def _tree(fake: FakeNotion, on: str = P1) -> tuple[dict, dict, dict]:
    """A body of a block with one child between two others: the block, its child, the last."""
    first, item, last = _blocks()
    _put(fake, on, [first, item, last])
    return item, item["children"][0], last


def _row_of(ds_id: str) -> dict:
    """The parent of a row as Notion gives it, its database named."""
    return {"type": "data_source_id", "data_source_id": ds_id, "database_id": database_of(ds_id)}


def _at_listing(fake: FakeNotion, of: str, then: Callable[[], object], *, after: int = 0) -> None:
    """`then` between two requests of a read, before the children of `of` are listed; `after`
    lets that many listings of them through first. The request is told to wait, and sent again."""
    fake.fail(rf"^/v1/blocks/{of}/children", 429, 1, method="GET", after=after,
              code="rate_limited", retry_after="1", then=then)


def _gets(daemon: Daemon) -> list[str]:  # noqa: F811
    return [path for method, path in daemon.since_mark() if method == "GET"]


def _not_given(fake: FakeNotion, status: int = 404) -> None:
    """Notion gives the body of the page no more, and answers `status` for the page: 404 for
    one deleted for good, or shared with the integration no more."""
    fake.fail(rf"^/v1/blocks/{P1}/children", 404, times=99, method="GET", code="object_not_found")
    fake.fail(rf"^/v1/pages/{P1}$", status, times=99, method="GET", code="object_not_found")


def _cut(answer: dict, by: str) -> None:
    assert answer["ok"] is False and answer["code"] == "body_not_kept", answer
    assert f"restore {by} from the trash" in answer["error"], answer
    assert "markdown" not in answer and "body_version" not in answer, answer


# -- read_body -----------------------------------------------------------------------


@pytest.mark.parametrize("with_ids", [False, True])
@pytest.mark.parametrize("gone", ["the page", "the page above", "its database"])
def test_a_body_cut_by_the_trash_is_not_answered(
    daemon: Daemon, fake: FakeNotion, gone: str, with_ids: bool  # noqa: F811
) -> None:
    on, by, trash = {
        "the page": (P1, P1, lambda: fake.trash(P1)),
        "the page above": (CHILD, TOP, lambda: fake.trash(TOP)),
        "its database": (P1, f"database {DATABASE}",
                         lambda: fake.database(DATABASE).update(in_trash=True)),
    }[gone]
    _family(fake)
    fake.set_parent(P1, _row_of(DS_MAIN))
    item, _inside, _last = _tree(fake, on)
    whole = daemon.read_ok(on)
    assert whole["markdown"] == WHOLE
    _at_listing(fake, item["id"], trash)

    _cut(daemon.call(op="read_body", page_id=on, with_ids=with_ids), by)


@pytest.mark.parametrize("op", ["read_body", "list_comments"])
def test_a_body_cut_on_a_page_notion_finds_no_more_is_not_told_to_be_in_the_trash(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    """So it is of a page the integration may not read any more too."""
    top = block("toggle", "top", children=[block("paragraph", "inside")])
    _put(fake, P1, [top])

    def gone() -> None:
        fake.trash(P1)
        fake.fail(rf"^/v1/pages/{P1}$", 404, times=99, method="GET", code="object_not_found")

    _at_listing(fake, top["id"], gone)

    answer = daemon.call(op=op, page_id=P1)

    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert "404" in answer["error"] and "trash" not in answer["error"], answer


def test_a_body_cut_deeper_is_not_answered(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    deep = block("toggle", "deep", children=[block("paragraph", "deepest")])
    _put(fake, P1, [block("toggle", "top", children=[deep])])
    _at_listing(fake, deep["id"], lambda: fake.trash(P1))

    _cut(daemon.call(op="read_body", page_id=P1), P1)


@pytest.mark.parametrize("of", ["a block", "the page"])
def test_a_body_cut_past_the_first_page_of_a_listing_is_not_answered(
    daemon: Daemon, fake: FakeNotion, of: str  # noqa: F811
) -> None:
    _family(fake)
    many = [block("paragraph", f"p{n}") for n in range(101)]
    item = block("toggle", "item", children=many)
    _put(fake, CHILD, [item] if of == "a block" else many)
    listed = item["id"] if of == "a block" else CHILD
    _at_listing(fake, listed, lambda: fake.trash(TOP), after=1)

    _cut(daemon.call(op="read_body", page_id=CHILD), TOP)


# The listings of the page's own body answered before the page goes to the trash; None: it is
# there before the first request.
LISTED = pytest.mark.parametrize("listed", [None, 0, 1])


@pytest.mark.parametrize("with_ids", [False, True])
@LISTED
def test_the_body_of_a_page_in_the_trash_itself_is_told_as_in_the_trash(
    daemon: Daemon, fake: FakeNotion, listed: int | None, with_ids: bool  # noqa: F811
) -> None:
    """Notion lists the body of that page 404, the first hundred of it and the next alike."""
    _put(fake, P1, [block("paragraph", f"p{n}") for n in range(130)])
    if listed is None:
        fake.trash(P1)
    else:
        _at_listing(fake, P1, lambda: fake.trash(P1), after=listed)

    _cut(daemon.call(op="read_body", page_id=P1, with_ids=with_ids), P1)


def test_the_body_of_a_page_in_the_trash_names_the_topmost_to_restore(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _family(fake)
    _tree(fake, CHILD)
    fake.trash(CHILD)
    fake.trash(TOP)
    fake.fail(rf"^/v1/blocks/{CHILD}/children", 404, 1, method="GET", code="object_not_found")

    _cut(daemon.call(op="read_body", page_id=CHILD), TOP)


def test_a_body_notion_does_not_give_costs_one_look_at_the_page(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The page deleted for good, or shared no more: Notion's own refusal stands."""
    _tree(fake)
    _not_given(fake)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="read_body", page_id=P1)

    assert answer["code"] == "notion_error" and "HTTP 404" in answer["error"], answer
    assert "restore" not in answer["error"], answer
    assert [path.split("?")[0] for path in _gets(daemon)] == [
        f"/v1/blocks/{P1}", f"/v1/blocks/{P1}/children", f"/v1/pages/{P1}"]


@pytest.mark.parametrize("status", [403, 429, 500, 200])
def test_a_body_notion_does_not_give_is_its_refusal_where_the_trash_is_not_told(
    daemon: Daemon, fake: FakeNotion, status: int  # noqa: F811
) -> None:
    """The look at the page fails, or (200) finds it out of the trash."""
    _tree(fake)
    if status == 200:
        fake.fail(rf"^/v1/blocks/{P1}/children", 404, times=99, method="GET",
                  code="object_not_found")
    else:
        _not_given(fake, status)

    answer = daemon.call(op="read_body", page_id=P1)

    assert answer["code"] == "notion_error" and "HTTP 404" in answer["error"], answer


@pytest.mark.parametrize(("of", "status"), [("the page", 403), ("a block", 404)])
def test_another_refusal_of_a_listing_asks_nothing_of_the_trash(
    daemon: Daemon, fake: FakeNotion, of: str, status: int  # noqa: F811
) -> None:
    item, _inside, _last = _tree(fake)
    listed = P1 if of == "the page" else item["id"]
    fake.fail(rf"^/v1/blocks/{listed}/children", status, times=99, method="GET")
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="read_body", page_id=P1)

    assert answer["code"] == "notion_error" and f"HTTP {status}" in answer["error"], answer
    assert not any("/v1/pages/" in path for path in _gets(daemon)), _gets(daemon)


def test_a_body_notion_does_not_give_is_its_refusal_with_no_request_left_for_the_look(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _tree(fake)
    fake.trash(P1)
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 2)

    answer = daemon.call(op="read_body", page_id=P1)

    assert answer["code"] == "notion_error" and "HTTP 404" in answer["error"], answer


def test_a_page_back_before_the_look_at_the_trash_is_read_whole(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    item, _inside, _last = _tree(fake)
    whole = daemon.read_ok()
    _at_listing(fake, item["id"], lambda: fake.trash(P1))
    _at_look(fake, P1, lambda: fake.restore(P1))

    assert daemon.read_ok() == whole


@pytest.mark.parametrize("op", ["read_body", "list_comments"])
@LISTED
def test_a_page_back_between_the_404_for_its_body_and_the_look_is_read_whole(
    daemon: Daemon, fake: FakeNotion, listed: int | None, op: str  # noqa: F811
) -> None:
    many = [block("paragraph", f"p{n}") for n in range(130)]
    _put(fake, P1, many)
    _commented(fake, many[0], many[-1])

    def read() -> dict:
        answer = daemon.call(op=op, page_id=P1)
        # A call with fewer requests left for the comments ends at an earlier block.
        return {**answer, "next": bool(answer.get("next"))}

    whole = read()
    assert whole["ok"] is True, whole
    if listed is None:
        fake.trash(P1)
    else:
        _at_listing(fake, P1, lambda: fake.trash(P1), after=listed)
    _at_look(fake, P1, lambda: fake.restore(P1))

    assert read() == whole


@pytest.mark.parametrize("status", [404, 500])
def test_a_body_not_given_of_a_page_out_of_the_trash_is_asked_for_once_more(
    daemon: Daemon, fake: FakeNotion, status: int  # noqa: F811
) -> None:
    """What Notion says the second time is the answer."""
    _tree(fake)
    listing = rf"^/v1/blocks/{P1}/children"
    fake.fail(listing, 404, times=1, method="GET", code="object_not_found")
    fake.fail(listing, status, times=99, method="GET")
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="read_body", page_id=P1)

    assert answer["code"] == "notion_error" and f"HTTP {status}" in answer["error"], answer
    asked = [path.split("?")[0] for path in _gets(daemon)]
    assert asked[:4] == [f"/v1/blocks/{P1}", f"/v1/blocks/{P1}/children", f"/v1/pages/{P1}",
                         f"/v1/blocks/{P1}/children"]
    assert asked.count(f"/v1/pages/{P1}") == 1 and (status == 500 or len(asked) == 4), asked


def test_a_body_not_given_and_listed_empty_once_asked_again_is_empty(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [])
    fake.fail(rf"^/v1/blocks/{P1}/children", 404, times=1, method="GET", code="object_not_found")

    answer = daemon.call(op="read_body", page_id=P1)

    assert answer["ok"] is True and answer["markdown"] == "", answer


@pytest.mark.parametrize("status", [403, 500])
def test_a_body_read_empty_is_not_answered_where_the_look_at_the_trash_fails(
    daemon: Daemon, fake: FakeNotion, status: int  # noqa: F811
) -> None:
    _put(fake, P1, [])
    fake.fail(rf"^/v1/pages/{P1}$", status, times=99, method="GET")

    answer = daemon.call(op="read_body", page_id=P1)

    assert answer["code"] == "notion_error" and f"HTTP {status}" in answer["error"], answer
    assert "markdown" not in answer


def test_a_body_not_given_is_its_refusal_with_no_request_left_to_ask_once_more(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """Not said to be too large: nothing of it was read."""
    _tree(fake)
    fake.fail(rf"^/v1/blocks/{P1}/children", 404, times=1, method="GET", code="object_not_found")
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 3)

    answer = daemon.call(op="read_body", page_id=P1)

    assert answer["code"] == "notion_error" and "HTTP 404" in answer["error"], answer


def test_the_rest_of_a_body_listed_empty_once_asked_again_is_not_taken_for_its_end(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The page is out of the trash when looked at, and one above it goes there before the
    second hundred of its blocks is asked for once more."""
    _family(fake)
    _put(fake, CHILD, [block("paragraph", f"p{n}") for n in range(130)])
    fake.fail(rf"^/v1/blocks/{CHILD}/children", 404, times=1, method="GET", after=1,
              code="object_not_found")
    _at_listing(fake, CHILD, lambda: fake.trash(TOP), after=1)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="read_body", page_id=CHILD)

    assert answer["code"] == "notion_error" and "HTTP 404" in answer["error"], answer
    assert "markdown" not in answer
    assert fake.page(TOP)["in_trash"] is True and f"/v1/pages/{CHILD}" in _gets(daemon)


@pytest.mark.parametrize("status", [403, 500])
def test_a_look_at_the_trash_that_fails_refuses_the_read(
    daemon: Daemon, fake: FakeNotion, status: int  # noqa: F811
) -> None:
    item, _inside, _last = _tree(fake)
    fake.put_children(item["id"], [])
    fake.fail(rf"^/v1/pages/{P1}$", status, times=99, method="GET")

    answer = daemon.call(op="read_body", page_id=P1)

    assert answer["code"] == "notion_error" and f"HTTP {status}" in answer["error"], answer


def _requests(tree: list[dict], known: tuple[str, ...] = ()) -> int:
    return body_read.reads(tree, known)[0]


def test_a_block_with_no_children_that_says_it_has_some_is_read_as_one_with_none(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """Of a page out of the trash: the page is read by id and the block listed again, and
    what a write counts for the read is what the read takes."""
    item, _inside, _last = _tree(fake)
    fake.put_children(item["id"], [])
    daemon.mark = len(fake.requests)

    answer = daemon.read_ok()

    asked = _gets(daemon)
    listed = f"/v1/blocks/{item['id']}/children"
    assert [path.split("?")[0] for path in asked[2:]] == [listed, f"/v1/pages/{P1}", listed]
    assert answer["markdown"] == "first\n\n- item\n\nlast\n" and answer["lossless"] is True
    first, held, last = _blocks()
    tree = [first, {**held, "has_children": True, "children": []}, last]
    assert len(asked) == _requests(tree) == 5
    assert daemon.read_ok() == answer


def test_a_body_with_children_everywhere_it_says_asks_nothing_of_the_trash(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _tree(fake)
    daemon.mark = len(fake.requests)

    daemon.read_ok()

    asked = _gets(daemon)
    assert len(asked) == _requests(_blocks()) == 3
    assert not any("/v1/pages/" in path for path in asked), asked


@pytest.mark.parametrize("inside", [False, True])
def test_what_a_copy_of_a_synced_block_lists_asks_nothing_of_the_trash(
    daemon: Daemon, fake: FakeNotion, inside: bool  # noqa: F811
) -> None:
    """A copy lists nothing while the page of its original is in the trash, and a block in
    it likewise: neither says anything of the page the copy is on."""
    held: dict[str, Any] = {**block("toggle", "held"), "has_children": True}
    copy: dict[str, Any] = {"object": "block", "id": "00000000-0000-4000-a000-0000000c0b1e",
            "type": "synced_block", "has_children": True,
            "synced_block": {"synced_from": {
                "type": "block_id", "block_id": "00000000-0000-4000-a000-0000000c0b1f"}}}
    _put(fake, P1, [block("paragraph", "mine"), copy])
    fake.put_children(copy["id"], [held] if inside else [])
    fake.put_children(held["id"], [])
    daemon.mark = len(fake.requests)

    assert daemon.read_ok()["markdown"].startswith("mine\n")

    asked = _gets(daemon)
    assert not any("/v1/pages/" in path for path in asked), asked
    tree = [block("paragraph", "mine"), {**copy, "children": [held] if inside else []}]
    assert len(asked) == _requests(tree) == (4 if inside else 3)


@pytest.mark.parametrize("kept", [True, False])
def test_the_server_answers_its_copy_of_the_body_of_a_page_in_the_trash(
    daemon: Daemon, fake: FakeNotion, kept: bool  # noqa: F811
) -> None:
    """The page went there since the sync read its body, and is queued to be read anew."""
    _tree(fake)
    if kept:
        worker = aged(bodies.Worker(daemon.conn, daemon.client, dataclasses.replace(
            daemon.settings, bodies=BodySettings(enabled=True, rpm=600)), lambda: datetime.now(UTC)))
        worker.start()
        worker.drain(60, threading.Event())
        body_queue.edited(daemon.conn, P1, db.utc_now())
        daemon.conn.commit()
    fake.trash(P1)
    config = _config(daemon)
    config.write_text(config.read_text() + "\n[bodies]\nenabled = true\n")

    async def read(session: Session) -> Any:
        return await session.call("read_body", page_id=P1)

    result = _session(config, read)

    if not kept:
        text = _refusal(result)
        assert text.startswith("body_not_kept: ") and f"restore {P1} from the trash" in text, text
        return
    answer = _payload(result)
    assert (answer["source"], answer["markdown"], answer["body_stale"]) == ("db", WHOLE, True)
    assert f"restore {P1} from the trash" in answer["warning"], answer


# -- the writes ----------------------------------------------------------------------


OPS = ["append_body", "replace_body", "update_block", "delete_blocks"]


def _asked(op: str, item: dict, last: dict) -> dict[str, Any]:
    return {"append_body": {"markdown": "added\n"},
            "replace_body": {"markdown": "- new\n\n  under\n"},
            "update_block": {"markdown": "- other\n", "block_id": item["id"]},
            "delete_blocks": {"block_ids": [last["id"]]}}[op]


def _write(daemon: Daemon, op: str, version: str, **asked: Any) -> dict:  # noqa: F811
    return daemon.call(op=op, page_id=P1, profile="wide", expected_body_version=version, **asked)


@pytest.mark.parametrize("op", OPS)
def test_a_write_whose_read_of_the_body_is_cut_sends_nothing(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    item, _inside, last = _tree(fake)
    version = daemon.read_ok()["body_version"]
    daemon.mark = len(fake.requests)
    _at_listing(fake, item["id"], lambda: fake.trash(P1))

    answer = _write(daemon, op, version, **_asked(op, item, last))

    _cut(answer, P1)
    assert daemon.sent() == []
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"], row["before_json"]) == ("failed", "body_not_kept", None)
    fake.restore(P1)
    again = _write(daemon, op, version, **_asked(op, item, last))
    assert again["ok"] is True, again


@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize("op", OPS)
def test_a_write_to_the_body_of_a_page_in_the_trash_itself_sends_nothing(
    daemon: Daemon, fake: FakeNotion, op: str, before: bool  # noqa: F811
) -> None:
    """There `before` the call, or from the listing of the body on."""
    item, _inside, last = _tree(fake)
    version = daemon.read_ok()["body_version"]
    daemon.mark = len(fake.requests)
    if before:
        fake.trash(P1)
    else:
        _at_listing(fake, P1, lambda: fake.trash(P1))

    _cut(_write(daemon, op, version, **_asked(op, item, last)), P1)

    assert daemon.sent() == []
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"], row["before_json"]) == ("failed", "body_not_kept", None)


@pytest.mark.parametrize("revert", [False, True])
@pytest.mark.parametrize("op", OPS)
def test_a_write_or_a_revert_of_a_page_notion_gives_no_more_is_notions_refusal(
    daemon: Daemon, fake: FakeNotion, op: str, revert: bool  # noqa: F811
) -> None:
    """Deleted for good, or shared no more: there is nothing to restore."""
    item, _inside, last = _tree(fake)
    version = daemon.read_ok()["body_version"]
    if revert:
        done = _write(daemon, op, version, **_asked(op, item, last))
        assert done["ok"] is True, done
    daemon.mark = len(fake.requests)
    _at_listing(fake, P1, lambda: _not_given(fake))

    answer = daemon.revert(done["write_id"], profile="wide") if revert \
        else _write(daemon, op, version, **_asked(op, item, last))

    assert answer["code"] == "notion_error" and "HTTP 404" in answer["error"], answer
    assert daemon.sent() == []


@pytest.mark.parametrize("op", ["append_body", "replace_body", "delete_blocks"])
def test_the_version_after_a_write_is_not_that_of_a_body_cut_by_the_trash(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    item, inside, last = _tree(fake)
    version = daemon.read_ok()["body_version"]
    asked = _asked(op, item, last)
    if op == "delete_blocks":
        # A body one block of which is left with no children is read after.
        other = block("toggle", "other", children=[block("paragraph", "alone")])
        _put(fake, P1, [item, other])
        version = daemon.read_ok()["body_version"]
        asked = {"block_ids": [other["children"][0]["id"]]}
    if op == "replace_body":
        def trash() -> None:
            _at_listing(fake, fake.block_ids(P1)[0], lambda: fake.trash(P1))
        fake.fail(rf"^/v1/blocks/{P1}/children", 429, 1, method="GET", after=1,
                  code="rate_limited", retry_after="1", then=trash)
    else:
        _at_listing(fake, item["id"], lambda: fake.trash(P1), after=1)

    answer = _write(daemon, op, version, **asked)

    assert answer["ok"] is True and answer["body_version"] is None, answer
    assert "warning" not in answer, answer  # nothing says someone edited it
    row = daemon.writes()[-1]
    assert (row["state"], row["version_after"]) == ("done", "unknown"), row
    assert inside["id"]


def test_a_lost_answer_and_a_look_cut_by_the_trash_leave_the_outcome_unknown(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The look at the body before the request is sent again: what it found says nothing of
    whether the one before landed."""
    item, _inside, last = _tree(fake)
    version = daemon.read_ok()["body_version"]
    fake.fail(f"/v1/blocks/{last['id']}$", 502, 1, method="DELETE")
    _at_listing(fake, item["id"], lambda: fake.trash(P1), after=1)

    answer = _write(daemon, "delete_blocks", version, block_ids=[last["id"]])

    assert answer["ok"] is False and answer["code"] == "outcome_unknown", answer
    assert daemon.writes()[-1]["state"] == "unknown"


@pytest.mark.parametrize("op", OPS)
def test_a_revert_whose_read_of_the_body_is_cut_sends_nothing(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    item, _inside, last = _tree(fake)
    version = daemon.read_ok()["body_version"]
    done = _write(daemon, op, version, **_asked(op, item, last))
    assert done["ok"] is True, done
    nested = item["id"] if op != "replace_body" else fake.block_ids(P1)[0]
    daemon.mark = len(fake.requests)
    _at_listing(fake, nested, lambda: fake.trash(P1))

    _cut(daemon.revert(done["write_id"], profile="wide"), P1)

    assert daemon.sent() == []
    fake.restore(P1)
    undone = daemon.revert(done["write_id"], profile="wide")
    assert undone["ok"] is True, undone
    assert daemon.read_ok()["markdown"] == WHOLE


@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize("op", OPS)
def test_a_revert_in_the_body_of_a_page_in_the_trash_itself_sends_nothing(
    daemon: Daemon, fake: FakeNotion, op: str, before: bool  # noqa: F811
) -> None:
    item, _inside, last = _tree(fake)
    done = _write(daemon, op, daemon.read_ok()["body_version"], **_asked(op, item, last))
    assert done["ok"] is True, done
    daemon.mark = len(fake.requests)
    if before:
        fake.trash(P1)
    else:
        _at_listing(fake, P1, lambda: fake.trash(P1))

    _cut(daemon.revert(done["write_id"], profile="wide"), P1)

    assert daemon.sent() == []
    fake.restore(P1)
    assert daemon.revert(done["write_id"], profile="wide")["ok"] is True
    assert daemon.read_ok()["markdown"] == WHOLE


def _cut_short(daemon: Daemon, fake: FakeNotion, how: str  # noqa: F811
                           ) -> tuple[int, int, list[str]]:
    """An append to an empty page, and a revert of it cut short with a block of the append
    standing: its daemon stopped before the first trash (`stopped`), or the answer to its last
    trash was lost and the body not read after it (`lost`). The ids of the two writes, and of
    the blocks that stand."""
    fake.set_parent(P1, _row_of(DS_MAIN))
    _put(fake, P1, [])
    done = _write(daemon, "append_body", daemon.read_ok()["body_version"], markdown="one\n\ntwo\n")
    assert done["ok"] is True, done
    made = fake.block_ids(P1)
    if how == "stopped":
        body = daemon.read_ok()
        cut_short = journaled_revert(daemon, done["write_id"], "pending",
                                     before_json=json.dumps(body["markdown"]),
                                     version_before=body["body_version"])
        return done["write_id"], cut_short, made
    _stopped_at(daemon, fake, "DELETE", made[1], False)
    cut = _unknown(daemon, daemon.revert(done["write_id"], profile="wide"))
    _going_on(daemon, fake)
    return done["write_id"], cut["id"], made[1:]


CUT_SHORT = pytest.mark.parametrize("how", ["stopped", "lost"])


@CUT_SHORT
def test_a_body_listed_empty_under_the_trash_is_not_taken_for_one_a_revert_emptied(
    daemon: Daemon, fake: FakeNotion, how: str  # noqa: F811
) -> None:
    """The append was to an empty page: the body with all of it in the trash is empty too."""
    write_id, cut, standing = _cut_short(daemon, fake, how)
    before = next(row for row in daemon.writes() if row["id"] == cut)
    daemon.mark = len(fake.requests)
    _at_listing(fake, P1, lambda: _trash_above(fake))

    _cut(daemon.revert(write_id, profile="wide"), f"database {DATABASE}")

    assert daemon.sent() == [] and fake.block_ids(P1) == standing
    rows = {row["id"]: row for row in daemon.writes()}
    assert rows[cut] == before and rows[write_id]["reverted_by"] is None
    fake.database(DATABASE).update(in_trash=False)
    undone = daemon.revert(write_id, profile="wide")
    assert undone["ok"] is True and undone["trashed"] == len(standing), undone
    assert fake.block_ids(P1) == []


@CUT_SHORT
def test_a_body_a_revert_emptied_takes_one_look_at_the_trash_each_time_it_is_read(
    daemon: Daemon, fake: FakeNotion, how: str  # noqa: F811
) -> None:
    write_id, _by, standing = _cut_short(daemon, fake, how)
    for block_id in standing:
        fake._trash_block(block_id)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(write_id, profile="wide")

    assert answer["ok"] is True and answer["trashed"] == 0, answer
    asked = [path.split("?")[0] for path in _gets(daemon)]
    listing = f"/v1/blocks/{P1}/children"
    body = [f"/v1/blocks/{P1}", listing, f"/v1/pages/{P1}", listing]
    # The page for its rights; the body to tell what the revert before left, with the look and
    # the listing after it; the body again, read before a write, and its own: the first says
    # nothing of a read after it. A revert that lost an answer is told from the body the write
    # goes on from (`Came.reads`). The last block either may have moved is read by itself, to
    # tell an edit that went to the trash with it.
    assert asked == [f"/v1/pages/{P1}", *body, f"/v1/blocks/{standing[-1]}",
                     *(body if how == "stopped" else [])]


@CUT_SHORT
def test_a_body_a_revert_left_blocks_in_takes_no_look_at_the_trash(
    daemon: Daemon, fake: FakeNotion, how: str  # noqa: F811
) -> None:
    write_id, _by, _standing = _cut_short(daemon, fake, how)
    daemon.mark = len(fake.requests)

    assert daemon.revert(write_id, profile="wide", dry_run=True)["ok"] is True

    asked = [path.split("?")[0] for path in _gets(daemon)]
    body = [f"/v1/blocks/{P1}", f"/v1/blocks/{P1}/children"]
    assert asked == [f"/v1/pages/{P1}", *body, *(body if how == "stopped" else [])]


@CUT_SHORT
def test_a_body_listed_empty_whose_look_at_the_trash_fails_closes_no_row(
    daemon: Daemon, fake: FakeNotion, how: str  # noqa: F811
) -> None:
    write_id, cut, standing = _cut_short(daemon, fake, how)
    before = next(row for row in daemon.writes() if row["id"] == cut)
    daemon.mark = len(fake.requests)

    def looked() -> None:
        _trash_above(fake)
        fake.fail(rf"^/v1/pages/{P1}$", 403, times=99, method="GET", code="restricted_resource")

    _at_listing(fake, P1, looked)

    answer = daemon.revert(write_id, profile="wide")

    assert answer["code"] == "notion_error" and "HTTP 403" in answer["error"], answer
    assert daemon.sent() == [] and fake.block_ids(P1) == standing
    rows = {row["id"]: row for row in daemon.writes()}
    assert rows[cut] == before and rows[write_id]["reverted_by"] is None


@pytest.mark.parametrize("landed", [True, False])
def test_a_delete_of_the_whole_body_is_not_reverted_by_a_body_listed_empty_under_the_trash(
    daemon: Daemon, fake: FakeNotion, landed: bool  # noqa: F811
) -> None:
    """The body that delete left is empty: its revert, the outcome of the one before not known,
    would send out of the trash a block that stands."""
    fake.set_parent(P1, _row_of(DS_MAIN))
    _put(fake, P1, [block("paragraph", "one"), block("paragraph", "two")])
    ids = fake.block_ids(P1)
    done = _write(daemon, "delete_blocks", daemon.read_ok()["body_version"], block_ids=ids)
    assert done["ok"] is True, done
    _stopped_at(daemon, fake, "PATCH", ids[0], landed)
    _unknown(daemon, daemon.revert(done["write_id"], profile="wide"))
    _going_on(daemon, fake)
    daemon.mark = len(fake.requests)
    _at_listing(fake, P1, lambda: _trash_above(fake))

    _cut(daemon.revert(done["write_id"], profile="wide"), f"database {DATABASE}")

    assert daemon.sent() == []
    fake.database(DATABASE).update(in_trash=False)
    assert daemon.revert(done["write_id"], profile="wide")["ok"] is True
    assert daemon.read_ok()["markdown"] == "one\n\ntwo\n"


def test_a_block_read_again_before_its_trash_is_sent_is_not_cut_by_the_trash(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """A delete lost the answer to the trash of a block that stands yet: its revert reads the
    block again before it sends that trash once more."""
    held = block("toggle", "held", children=[block("paragraph", "in it")])
    _put(fake, P1, [block("paragraph", "stays"), held, block("paragraph", "goes")])
    before = daemon.read_ok()
    goes = fake.block_ids(P1)[2]
    lost = _loses(fake, monkeypatch, held["id"], "lost twice")
    done = _write(daemon, "delete_blocks", before["body_version"], block_ids=[goes, held["id"]])
    assert done.get("code") == "outcome_unknown", done
    _ended(fake, lost, held["id"], False)
    daemon.mark = len(fake.requests)
    _at_listing(fake, held["id"], lambda: fake.trash(P1), after=1)

    _cut(daemon.revert(done["write_id"], profile="wide"), P1)

    assert daemon.sent() == []
    fake.restore(P1)
    assert daemon.revert(done["write_id"], profile="wide")["ok"] is True
    assert daemon.read_ok()["markdown"] == before["markdown"]


def test_a_page_made_whose_body_is_cut_by_the_trash_has_no_version_known(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    def trash() -> None:
        (made,) = fake.children
        fake.trash(made)

    fake.fail(r"^/v1/blocks/[^/]+/children", 429, 1, method="GET", after=1,
              code="rate_limited", retry_after="1", then=trash)

    answer = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                         properties={"Name": "Deep"}, body="- item\n\n  inside\n\nlast\n")

    assert answer["ok"] is True, answer
    assert json.loads(daemon.writes()[-1]["after_json"])["body_version"] == "unknown", answer


EMPTY = body.render([]).version


def _emptied(fake: FakeNotion, how: str) -> None:
    """The body of the page made last is empty now: the trash above hides it, or someone took
    its text away."""
    if how == "in the trash":
        _trash_above(fake)
    else:
        *_, made = fake.children
        fake.put_children(made, [])


@pytest.mark.parametrize("above", ["in the trash", "out of it"])
def test_a_page_made_whose_body_the_trash_hides_is_not_kept_as_one_with_an_empty_body(
    daemon: Daemon, fake: FakeNotion, above: str  # noqa: F811
) -> None:
    """Its database goes to the trash before the first read of the body: Notion gives none. Nor
    is a body someone took away since the one the write left (`body_write.read_after`)."""
    _at_listing(fake, "[^/]+", lambda: _emptied(fake, above))

    answer = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                         properties={"Name": "Deep"}, body="Hello")

    assert answer["ok"] is True, answer
    assert json.loads(daemon.writes()[-1]["after_json"])["body_version"] == "unknown", answer


def test_a_page_made_with_no_body_takes_no_look_at_the_trash(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                         properties={"Name": "Bare"})

    assert json.loads(daemon.writes()[-1]["after_json"])["body_version"] == EMPTY, answer
    assert "/children" in _gets(daemon)[-1], _gets(daemon)


@pytest.mark.parametrize("op", ["create_page", "restore_page"])
def test_a_body_read_with_blocks_after_a_write_takes_no_look_at_the_trash(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    asked: dict[str, Any] = {"parent": {"collection": "example_db"},
                             "properties": {"Name": "Deep"}, "body": "Hello"}
    if op == "restore_page":
        _put(fake, P1, _blocks())
        assert daemon.call(op="trash_page", profile="wide", page_id=P1)["ok"] is True
        asked = {"page_id": P1}
    daemon.mark = len(fake.requests)

    answer = daemon.call(op=op, profile="wide", **asked)

    kept = json.loads(daemon.writes()[-1]["after_json"])["body_version"]
    assert answer["ok"] is True and kept not in ("unknown", EMPTY), answer
    asked_for = _gets(daemon)
    if op == "restore_page":  # Whether someone edited it since is looked at last.
        assert asked_for.pop() == f"/v1/pages/{P1}", asked_for
    assert "/children" in asked_for[-1], asked_for


def test_a_page_found_by_another_request_with_its_key_is_not_kept_with_an_empty_body_either(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The row keeps no markdown of the body asked, only what a page found is held to."""
    asked: dict[str, Any] = {"op": "create_page", "profile": "wide", "idempotency_key": "k-1",
                             "parent": {"collection": "example_db"}, "body": "Hello"}
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    first = daemon.call(**asked, properties={"Name": "Mine"})
    assert first["code"] == "outcome_unknown", first
    (made,) = fake.children
    age(daemon, first["write_id"], 61)
    _at_listing(fake, "[^/]+", lambda: _trash_above(fake), after=1)

    answer = daemon.call(**asked, properties={"Name": "Other"})

    assert answer["ok"] is True, answer
    assert (answer["id"], answer.get("not_as_asked")) == (made, None)
    (row,) = (row for row in daemon.writes() if row["id"] == first["write_id"])
    assert json.loads(row["after_json"])["body_version"] == "unknown", row


@pytest.mark.parametrize(("above", "version"), [("in the trash", "unknown"), ("out of it", EMPTY)])
def test_a_page_restored_whose_body_the_trash_hides_is_not_kept_as_one_with_an_empty_body(
    daemon: Daemon, fake: FakeNotion, above: str, version: str  # noqa: F811
) -> None:
    _put(fake, P1, _blocks())
    assert daemon.call(op="trash_page", profile="wide", page_id=P1)["ok"] is True
    _at_listing(fake, P1, lambda: _trash_above(fake) if above == "in the trash"
                else fake.put_children(P1, []))

    answer = daemon.call(op="restore_page", profile="wide", page_id=P1)

    assert answer["ok"] is True, answer
    assert json.loads(daemon.writes()[-1]["after_json"])["body_version"] == version, answer


@pytest.mark.parametrize("above", ["in the trash", "out of it"])
def test_a_page_found_after_a_lost_answer_is_not_said_to_lack_a_body_the_trash_hides(
    daemon: Daemon, fake: FakeNotion, above: str  # noqa: F811
) -> None:
    """The body found is held to the one asked; empty for the trash above, it is not told."""
    def meanwhile() -> None:
        if above == "in the trash":
            _trash_above(fake)
        else:  # someone took the text away
            (made,) = fake.children
            fake.put_children(made, [])

    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail(r"^/v1/blocks/[^/]+/children", 429, 1, method="GET", code="rate_limited",
              retry_after="1", then=meanwhile)

    answer = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                         properties={"Name": "Mine"}, body="Hello")

    assert answer["ok"] is True, answer
    assert answer.get("not_as_asked") == (None if above == "in the trash" else ["body"]), answer
    assert json.loads(daemon.writes()[-1]["after_json"])["body_version"] == "unknown"


# -- the comments --------------------------------------------------------------------


def _commented(fake: FakeNotion, *on: dict) -> None:
    for one in on:
        fake._create_comment({"parent": {"block_id": one["id"]}, "rich_text": [
            {"type": "text", "text": {"content": "a note"}}]})


def test_the_comments_of_a_body_cut_by_the_trash_are_not_answered_as_all(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    item, inside, last = _tree(fake)
    _commented(fake, inside, last)
    _at_listing(fake, item["id"], lambda: fake.trash(P1))

    answer = daemon.call(op="list_comments", page_id=P1)

    _cut(answer, P1)
    assert "comments" not in answer


def test_the_comments_of_the_blocks_of_a_page_in_the_trash_are_told_as_in_the_trash(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _item, _inside, last = _tree(fake)
    _commented(fake, last)
    _at_listing(fake, P1, lambda: fake.trash(P1))

    _cut(daemon.call(op="list_comments", page_id=P1), P1)


def test_the_comments_round_a_block_with_no_children_that_says_it_has_some_are_all_read(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    item, _inside, last = _tree(fake)
    fake.put_children(item["id"], [])
    _commented(fake, item, last)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="list_comments", page_id=P1)

    assert answer["ok"] is True and len(answer["comments"]) == 2, answer
    assert answer.get("next") is None
    # The look at the listing that ended with nothing is the only one (`Reader.listed`).
    assert _gets(daemon).count(f"/v1/pages/{P1}") == 1


@pytest.mark.parametrize("gets", range(5, 12))
def test_the_comments_go_on_from_a_call_that_ended_at_the_look_at_the_trash(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, gets: int  # noqa: F811
) -> None:
    item, _inside, last = _tree(fake)
    fake.put_children(item["id"], [])
    _commented(fake, item, last)
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", gets)

    got: list[dict] = []
    asked: dict[str, Any] = {}
    for _ in range(9):
        answer = daemon.call(op="list_comments", page_id=P1, **asked)
        assert answer["ok"] is True, answer
        got += answer["comments"]
        if not (after := answer.get("next")):
            break
        asked = {"after": after}

    assert len(got) == 2 and len({one["id"] for one in got}) == 2, got


def test_a_comment_on_a_block_is_not_made_by_a_body_cut_by_the_trash(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """Cut, it would say that no block holds the text, or that only one does."""
    item, _inside, _last = _tree(fake)
    _at_listing(fake, item["id"], lambda: fake.trash(P1))

    answer = daemon.call(op="add_comment", profile="editor", page_id=P1, text="a note",
                         anchor="last")

    _cut(answer, P1)
    assert fake.comments() == []


@pytest.mark.parametrize("asked", [
    {}, {"after": CHILD}, {"after": "the next of a call before"}, {"anchor": "last"},
], ids=["from the start", "from the page", "from a block", "of a block"])
def test_the_comments_of_a_page_under_one_in_the_trash_are_told_as_in_the_trash(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    asked: dict[str, str]
) -> None:
    """Notion lists no block of such a page and says that is all: with none looked at, the
    comments on them would be answered as not there."""
    _family(fake)
    item, _inside, last = _tree(fake, CHILD)
    _commented(fake, item, last)
    if asked.get("after") not in (None, CHILD):
        with monkeypatch.context() as few:
            few.setattr(body_read, "CALL_GETS_MAX", 5)
            asked = {"after": daemon.call(op="list_comments", page_id=CHILD)["next"]}
        assert asked["after"] != CHILD
    fake.trash(TOP)

    answer = daemon.call(op="list_comments", page_id=CHILD, **asked)

    _cut(answer, TOP)
    assert "comments" not in answer


def test_a_comment_on_a_block_of_a_page_under_one_in_the_trash_is_told_as_in_the_trash(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    fake.set_parent(P1, _row_of(DS_MAIN))
    _tree(fake)
    _at_listing(fake, P1, lambda: _trash_above(fake))

    answer = daemon.call(op="add_comment", profile="editor", page_id=P1, text="a note",
                         anchor="last")

    _cut(answer, f"database {DATABASE}")
    assert fake.comments() == []


def _trash_above(fake: FakeNotion) -> None:
    """The database of the page goes to the trash, and its pages with it."""
    fake.database(DATABASE).update(in_trash=True)


def test_the_comments_of_an_empty_page_take_one_look_at_the_trash(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [])
    fake._create_comment({"parent": {"page_id": P1}, "rich_text": [
        {"type": "text", "text": {"content": "a note"}}]})
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="list_comments", page_id=P1)

    assert answer["ok"] is True and len(answer["comments"]) == 1, answer
    assert answer.get("next") is None
    assert [path.split("?")[0] for path in _gets(daemon)] == [
        "/v1/comments", f"/v1/blocks/{P1}", f"/v1/blocks/{P1}/children", f"/v1/pages/{P1}",
        f"/v1/blocks/{P1}/children"]


def test_the_comments_of_a_page_the_trash_hid_for_a_moment_are_all_given(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """Back before it is looked at, the page is listed again."""
    fake.set_parent(P1, _row_of(DS_MAIN))
    item, _inside, last = _tree(fake)
    _commented(fake, item, last)
    asked = daemon.call(op="list_comments", page_id=P1)
    assert asked["ok"] is True and asked["comments"], asked
    _at_listing(fake, P1, lambda: _trash_above(fake))
    _at_look(fake, P1, lambda: fake.database(DATABASE).update(in_trash=False))

    assert daemon.call(op="list_comments", page_id=P1) == asked


@pytest.mark.parametrize("asked", [{}, {"anchor": "last"}], ids=["all", "of a block"])
def test_the_comments_of_a_page_with_blocks_take_no_look_at_the_trash(
    daemon: Daemon, fake: FakeNotion, asked: dict[str, str]  # noqa: F811
) -> None:
    _tree(fake)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="list_comments", page_id=P1, **asked)

    assert answer["ok"] is True and answer["comments"] == [], answer
    assert f"/v1/pages/{P1}" not in _gets(daemon)


def test_a_comment_on_a_block_looks_for_no_trash_beside_the_looks_at_its_place(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _tree(fake)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="add_comment", profile="editor", page_id=P1, text="a note",
                         anchor="last")

    assert answer["ok"] is True, answer
    # And once more right before the comment is sent, the last look of any write.
    assert _gets(daemon).count(f"/v1/pages/{P1}") == 2


def test_the_comments_of_a_block_and_the_body_it_is_found_in_are_held_to_one_limit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _item, _inside, last = _tree(fake)
    _commented(fake, last)
    daemon.mark = len(fake.requests)
    assert daemon.call(op="list_comments", page_id=P1, anchor="last")["ok"] is True
    whole = len(_gets(daemon))
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", whole - 1)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="list_comments", page_id=P1, anchor="last")

    assert answer["code"] == "too_many_comments" and "comments" not in answer, answer
    assert len(_gets(daemon)) == whole - 1


def test_the_comments_of_an_empty_page_go_on_from_a_call_that_ended_before_it_was_listed_again(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _put(fake, P1, [])
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 4)

    first = daemon.call(op="list_comments", page_id=P1)

    assert first["ok"] is True and first["next"] == P1, first
    second = daemon.call(op="list_comments", page_id=P1, after=first["next"])
    assert second == {"ok": True, "comments": []}


# -- the sync ------------------------------------------------------------------------


ABOVE, UNDER = 601, 602


def _kept(conn, fake: FakeNotion, clock: FakeClock, gone: str) -> tuple[int, dict, str]:
    """A page whose body the sync keeps, and a block of it with a child: the number of the
    page, the block, what is to go to the trash as the words of a held body name it."""
    first, item, last = _blocks()
    n = UNDER if gone == "the page above" else 1
    if n == UNDER:
        fake.put_loose_page(loose_page(ABOVE))
        fake.put_loose_page(loose_page(UNDER), {"type": "page_id", "page_id": page_id(ABOVE)})
    else:
        fake.put_page(DS_A, loan(1))
        fake.set_parent(page_id(1), _row_of(DS_A))
    put_body(fake, page_id(n), [first, item, last])
    run_once(runner_for(conn, fake, clock, settings_for()), clock)
    assert stored(conn, n)["markdown"] == WHOLE
    clock.advance(bodies.SWEEP_S + 60)  # read again by the sweep of bodies
    return n, item, {"the page": page_id(1), "the page above": page_id(ABOVE),
                     "its database": body_held.database(database_of(DS_A))}[gone]


def _flip(fake: FakeNotion, gone: str, *, back: bool = False) -> None:
    if gone == "its database":
        fake.database(database_of(DS_A)).update(in_trash=not back)
    else:
        (fake.restore if back else fake.trash)(page_id(ABOVE if gone == "the page above" else 1))


def _before_page(monkeypatch: pytest.MonkeyPatch, of: str, then: Callable[[], object]) -> None:
    """`then` once, before the reader of the sync lists the children of `of`."""
    real = body_read.Reader.page
    left = [then]

    def page(self: body_read.Reader, block_id: str, cursor: str | None):
        if block_id == of and left:
            left.pop()()
        return real(self, block_id, cursor)

    monkeypatch.setattr(body_read.Reader, "page", page)


@pytest.mark.parametrize("gone", ["the page", "the page above", "its database"])
def test_the_sync_does_not_keep_a_body_cut_by_the_trash(
    conn, sync_fake, monkeypatch: pytest.MonkeyPatch, gone: str  # noqa: F811
) -> None:
    clock = FakeClock(T0, stop_after=1)
    n, item, by = _kept(conn, sync_fake, clock, gone)
    worker = worker_for(conn, sync_fake, clock)
    before = stored(conn, n)
    _before_page(monkeypatch, item["id"], lambda: _flip(sync_fake, gone))

    worker.drain(60, threading.Event())

    after = stored(conn, n)
    assert (after["markdown"], after["body_version"]) == (WHOLE, before["body_version"])
    held = body_held.held(by)
    assert after["error"] == held and queued(conn)[page_id(n)]["last_error"] == held
    _flip(sync_fake, gone, back=True)
    clock.advance(6 * 3600 + 60)
    worker.drain(60, threading.Event())
    assert stored(conn, n)["error"] is None and page_id(n) not in queued(conn)
    assert stored(conn, n)["markdown"] == WHOLE


def _hidden_for_a_moment(fake: FakeNotion, n: int, gone: str) -> None:
    """`gone` goes to the trash as the body of the page is listed for the first time, and is
    back as the page is read by its id."""
    hidden: list[bool] = []

    def passes() -> None:
        path = fake.requests[-1][1].split("?")[0]
        if not hidden and path == f"/v1/blocks/{page_id(n)}/children":
            hidden.append(True)
            _flip(fake, gone)
        elif hidden == [True] and path == f"/v1/pages/{page_id(n)}":
            hidden.append(False)
            _flip(fake, gone, back=True)

    fake.slow("GET", passes)


@pytest.mark.parametrize("gone", ["the page", "the page above", "its database"])
def test_the_sync_keeps_the_body_the_trash_hid_for_a_moment(
    conn, sync_fake, gone: str  # noqa: F811
) -> None:
    """Out of the trash when it is looked at, the page was in it when it was listed: its body
    is listed again, and is not taken for an empty one."""
    clock = FakeClock(T0, stop_after=1)
    n, _item, _by = _kept(conn, sync_fake, clock, gone)
    worker = worker_for(conn, sync_fake, clock)
    before = stored(conn, n)
    _hidden_for_a_moment(sync_fake, n, gone)

    worker.drain(60, threading.Event())

    after = stored(conn, n)
    assert (after["markdown"], after["error"]) == (WHOLE, None)
    assert after["synced_at"] > before["synced_at"] and page_id(n) not in queued(conn)


def test_a_body_listed_again_is_read_on_in_the_next_round(
    conn, sync_fake  # noqa: F811
) -> None:
    """The second listing is told to wait: nothing is kept for the body meanwhile, and the
    next round asks for that listing alone, not for the look again."""
    clock = FakeClock(T0, stop_after=1)
    n, item, _by = _kept(conn, sync_fake, clock, "its database")
    worker = worker_for(conn, sync_fake, clock)
    _hidden_for_a_moment(sync_fake, n, "its database")
    listing = f"/v1/blocks/{page_id(n)}/children"
    sync_fake.fail(f"^{listing}", 429, times=1, method="GET", after=1, retry_after="1")

    worker.drain(60, threading.Event())
    assert stored(conn, n)["markdown"] == WHOLE and queued(conn)[page_id(n)]["attempts"] == 0
    clock.advance(60)
    mark = len(sync_fake.requests)
    worker.drain(60, threading.Event())

    assert _asked_of(sync_fake, mark) == [listing, f"/v1/blocks/{item['id']}/children"]
    assert stored(conn, n)["markdown"] == WHOLE and page_id(n) not in queued(conn)


def test_an_emptied_body_listed_again_in_the_next_round_is_not_looked_for_again(
    conn, sync_fake  # noqa: F811
) -> None:
    clock = FakeClock(T0, stop_after=1)
    n, _item, _by = _kept(conn, sync_fake, clock, "the page")
    worker = worker_for(conn, sync_fake, clock)
    put_body(sync_fake, page_id(n), [])
    listing = f"/v1/blocks/{page_id(n)}/children"
    sync_fake.fail(f"^{listing}", 429, times=1, method="GET", after=1, retry_after="1")

    worker.drain(60, threading.Event())
    assert stored(conn, n)["markdown"] == WHOLE
    clock.advance(60)
    mark = len(sync_fake.requests)
    worker.drain(60, threading.Event())

    assert _asked_of(sync_fake, mark) == [listing]
    assert stored(conn, n)["markdown"] == "" and page_id(n) not in queued(conn)


def test_an_emptied_body_is_listed_again_after_one_look(
    conn, sync_fake  # noqa: F811
) -> None:
    clock = FakeClock(T0, stop_after=1)
    n, _item, _by = _kept(conn, sync_fake, clock, "the page")
    worker = worker_for(conn, sync_fake, clock)
    put_body(sync_fake, page_id(n), [])
    mark = len(sync_fake.requests)

    worker.drain(60, threading.Event())

    listing = f"/v1/blocks/{page_id(n)}/children"
    assert _asked_of(sync_fake, mark) == [listing, f"/v1/pages/{page_id(n)}", listing]
    assert stored(conn, n)["markdown"] == "" and page_id(n) not in queued(conn)


def test_the_sync_does_not_take_a_body_not_given_for_too_large_with_no_request_left(
    conn, sync_fake, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    clock = FakeClock(T0, stop_after=1)
    n, _item, _by = _kept(conn, sync_fake, clock, "the page")
    worker = worker_for(conn, sync_fake, clock)
    monkeypatch.setattr(body_read, "TREE_GETS_MAX", 2)
    sync_fake.fail(rf"^/v1/blocks/{page_id(n)}/children", 404, times=1, method="GET",
                   code="object_not_found")

    worker.drain(60, threading.Event())

    kept = stored(conn, n)
    assert (kept["markdown"], kept["too_large"]) == (WHOLE, None)
    assert "HTTP 404" in queued(conn)[page_id(n)]["last_error"]


def _asked_of(fake: FakeNotion, mark: int) -> list[str]:
    return [path.split("?")[0] for _method, path, *_ in fake.requests[mark:]]


def test_the_sync_holds_the_body_of_a_page_in_the_trash_itself(
    conn, sync_fake  # noqa: F811
) -> None:
    """Tried again as any body that failed: twice as long after each time, six hours at most,
    with a look at the page and its database in each; whole at once when it is back."""
    clock = FakeClock(T0, stop_after=1)
    n, _item, by = _kept(conn, sync_fake, clock, "the page")
    worker = worker_for(conn, sync_fake, clock)
    before = stored(conn, n)
    sync_fake.trash(page_id(n))

    waits = []
    for _ in range(11):
        mark = len(sync_fake.requests)
        worker.drain(60, threading.Event())
        assert _asked_of(sync_fake, mark) == [
            f"/v1/blocks/{page_id(n)}/children", f"/v1/pages/{page_id(n)}",
            f"/v1/databases/{database_of(DS_A)}"]
        entry = queued(conn)[page_id(n)]
        assert entry["last_error"] == body_held.held(by)
        waits.append(round((datetime.fromisoformat(entry["not_before"]) - clock.now)
                           .total_seconds() / 60))
        mark = len(sync_fake.requests)
        clock.advance(waits[-1] * 60 - 30)
        worker.drain(30, threading.Event())
        assert _asked_of(sync_fake, mark) == []
        clock.advance(60)

    assert waits == [1, 2, 4, 8, 16, 32, 64, 128, 256, 360, 360]
    assert (stored(conn, n)["markdown"], stored(conn, n)["body_version"]) == (
        WHOLE, before["body_version"])
    worker.drain(60, threading.Event())
    sync_fake.restore(page_id(n))
    clock.advance(60)
    assert datetime.fromisoformat(queued(conn)[page_id(n)]["not_before"]) > clock.now
    live = {**sync_fake.page(page_id(n)),
            "last_edited_time": db.stamp(clock.now - timedelta(minutes=5))}
    upsert_one(conn, LOANS, live, {}, "v2", None, db.stamp(clock.now))
    worker.drain(60, threading.Event())
    assert stored(conn, n)["error"] is None and page_id(n) not in queued(conn)


def test_the_sync_keeps_no_part_of_a_long_body_of_a_page_gone_to_the_trash(
    conn, sync_fake, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    clock = FakeClock(T0, stop_after=1)
    sync_fake.put_page(DS_A, loan(1))
    put_body(sync_fake, page_id(1), [block("paragraph", f"p{i}") for i in range(130)])
    real = body_read.Reader.page

    def page(self: body_read.Reader, block_id: str, cursor: str | None):
        if cursor is not None:
            sync_fake.trash(page_id(1))
        return real(self, block_id, cursor)

    monkeypatch.setattr(body_read.Reader, "page", page)

    run_once(runner_for(conn, sync_fake, clock, settings_for()), clock)

    assert stored(conn, 1) is None
    assert queued(conn)[page_id(1)]["last_error"] == body_held.held(page_id(1))


@pytest.mark.parametrize("gone", ["in the trash", "deleted for good"])
def test_a_full_pass_takes_a_page_whose_body_notion_does_not_give_off_the_queue(
    conn, sync_fake, gone: str  # noqa: F811
) -> None:
    clock = FakeClock(T0, stop_after=1)
    n, _item, by = _kept(conn, sync_fake, clock, "the page")
    runner = runner_for(conn, sync_fake, clock, settings_for())
    if gone == "in the trash":
        sync_fake.trash(by)
    else:
        for path in (f"/v1/blocks/{by}/children", f"/v1/pages/{by}"):
            sync_fake.fail(f"^{path}", 404, times=99, method="GET", code="object_not_found")
    worker = worker_for(conn, sync_fake, clock)
    worker.drain(60, threading.Event())
    said = queued(conn)[by]["last_error"]
    assert (said == body_held.held(by)) is (gone == "in the trash"), said
    assert ("404" in said) is (gone == "deleted for good"), said
    if gone == "deleted for good":
        sync_fake.trash(by)  # the query of the rows gives it no more

    clock.advance(SyncSettings().full_interval_s + 60)
    for _ in range(2):  # the pages may come before the collection in a tick
        run_once(runner, clock)

    assert by not in queued(conn) and stored(conn, n) is None
    state = conn.execute("SELECT full_success_at, full_error FROM sync_state "
                         "WHERE collection = 'loans'").fetchone()
    assert state["full_error"] is None, dict(state)
    assert datetime.fromisoformat(state["full_success_at"]) >= clock.now - timedelta(minutes=5)


def test_the_sync_does_not_say_that_a_page_notion_finds_no_more_is_in_the_trash(
    conn, sync_fake  # noqa: F811
) -> None:
    """Its body is given empty, and the page by a 404: so is one taken from the integration.
    It is a read that failed: the body before is kept, and it is tried again at its time,
    which a page written live does not bring nearer, as it does one back from the trash."""
    clock = FakeClock(T0, stop_after=1)
    n, _item, by = _kept(conn, sync_fake, clock, "the page")
    before = stored(conn, n)["markdown"]
    whole = sync_fake._children[by]
    put_body(sync_fake, by, [])
    sync_fake.fail(f"^/v1/pages/{by}", 404, times=1, method="GET", code="object_not_found")
    worker = worker_for(conn, sync_fake, clock)

    worker.drain(60, threading.Event())

    said = queued(conn)[by]["last_error"]
    assert "404" in said and "trash" not in said, said
    assert stored(conn, n)["markdown"] == before
    sync_fake._children[by] = whole
    clock.advance(30)
    assert datetime.fromisoformat(queued(conn)[by]["not_before"]) > clock.now
    live = {**sync_fake.page(by), "last_edited_time": db.stamp(clock.now - timedelta(minutes=5))}
    upsert_one(conn, LOANS, live, {}, "v2", None, db.stamp(clock.now))
    worker.drain(60, threading.Event())
    assert "404" in queued(conn)[by]["last_error"]
    clock.advance(31)
    worker.drain(60, threading.Event())
    assert by not in queued(conn) and stored(conn, n)["error"] is None


def test_nor_does_it_say_so_of_one_found_no_more_as_its_body_is_read(
    conn, sync_fake, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """Part of the body was given: that part is not kept in place of the one before."""
    clock = FakeClock(T0, stop_after=1)
    n, item, by = _kept(conn, sync_fake, clock, "the page")
    before = stored(conn, n)["markdown"]

    def gone() -> None:
        sync_fake.trash(by)
        sync_fake.fail(f"^/v1/pages/{by}", 404, times=1, method="GET", code="object_not_found")

    _before_page(monkeypatch, item["id"], gone)

    worker_for(conn, sync_fake, clock).drain(60, threading.Event())

    said = queued(conn)[by]["last_error"]
    assert "404" in said and "trash" not in said, said
    assert stored(conn, n)["markdown"] == before


def test_a_look_at_a_page_with_no_body_that_got_no_answer_is_sent_again(
    conn, sync_fake  # noqa: F811
) -> None:
    """A 429 asks the whole sync to wait: nothing is held against the page meanwhile."""
    clock = FakeClock(T0, stop_after=1)
    n, _item, by = _kept(conn, sync_fake, clock, "the page")
    worker = worker_for(conn, sync_fake, clock)
    sync_fake.trash(by)
    sync_fake.fail(f"^/v1/pages/{by}$", 429, times=1, method="GET", retry_after="1")

    worker.drain(60, threading.Event())
    assert queued(conn)[by]["attempts"] == 0 and stored(conn, n)["error"] is None
    clock.advance(60)
    worker.drain(60, threading.Event())

    assert queued(conn)[by]["last_error"] == body_held.held(by)


def test_the_sync_keeps_no_body_for_a_page_first_read_cut_by_the_trash(
    conn, sync_fake, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    clock = FakeClock(T0, stop_after=1)
    first, item, last = _blocks()
    sync_fake.put_page(DS_A, loan(1))
    put_body(sync_fake, page_id(1), [first, item, last])
    _before_page(monkeypatch, item["id"], lambda: sync_fake.trash(page_id(1)))

    run_once(runner_for(conn, sync_fake, clock, settings_for()), clock)

    row = stored(conn, 1)
    assert row is None or row["markdown"] is None, row
    assert queued(conn)[page_id(1)]["last_error"] == body_held.held(page_id(1))


def test_the_sync_keeps_a_body_with_a_block_that_says_it_has_children_and_has_none(
    conn, sync_fake  # noqa: F811
) -> None:
    clock = FakeClock(T0, stop_after=1)
    first, item, last = _blocks()
    sync_fake.put_page(DS_A, loan(1))
    put_body(sync_fake, page_id(1), [first, item, last])
    sync_fake.put_children(item["id"], [])

    run_once(runner_for(conn, sync_fake, clock, settings_for()), clock)

    row = stored(conn, 1)
    assert (row["markdown"], row["error"]) == ("first\n\n- item\n\nlast\n", None)
    assert page_id(1) not in queued(conn)


def test_a_look_at_the_trash_that_got_no_answer_is_sent_again_and_the_read_goes_on(
    conn, sync_fake  # noqa: F811
) -> None:
    """What was read of the body before is not read anew."""
    clock = FakeClock(T0, stop_after=1)
    n, item, _by = _kept(conn, sync_fake, clock, "the page")
    sync_fake.put_children(item["id"], [])
    worker = worker_for(conn, sync_fake, clock)
    worker.notion_answers = False  # Notion is away: nothing is held against the page
    path = f"/v1/pages/{page_id(n)}"
    sync_fake.fail(f"^{path}$", 500, times=3, method="GET")
    mark = len(sync_fake.requests)

    worker.drain(60, threading.Event())
    assert stored(conn, n)["markdown"] == WHOLE and queued(conn)[page_id(n)]["attempts"] == 0
    clock.advance(120)
    worker.drain(60, threading.Event())

    assert stored(conn, n)["markdown"] == "first\n\n- item\n\nlast\n"
    asked = [one[1].split("?")[0] for one in sync_fake.requests[mark:]]
    assert asked.count(f"/v1/blocks/{page_id(n)}/children") == 1, asked
    assert asked.count(path) == 4 and asked.count(f"/v1/blocks/{item['id']}/children") == 2, asked


def test_a_look_at_the_database_that_got_no_answer_is_sent_again_and_the_read_goes_on(
    conn, sync_fake, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """As that at the page: the body read before it is not read anew."""
    clock = FakeClock(T0, stop_after=1)
    n, item, held = _kept(conn, sync_fake, clock, "its database")
    _before_page(monkeypatch, item["id"], lambda: _flip(sync_fake, "its database"))
    worker = worker_for(conn, sync_fake, clock)
    worker.notion_answers = False  # Notion is away: nothing is held against the page
    path = f"/v1/databases/{database_of(DS_A)}"
    sync_fake.fail(f"^{path}$", 500, times=3, method="GET")
    mark = len(sync_fake.requests)

    worker.drain(60, threading.Event())
    assert queued(conn)[page_id(n)]["attempts"] == 0
    clock.advance(120)
    worker.drain(60, threading.Event())

    assert stored(conn, n)["markdown"] == WHOLE
    assert queued(conn)[page_id(n)]["last_error"] == body_held.held(held)
    asked = [one[1].split("?")[0] for one in sync_fake.requests[mark:]]
    assert asked.count(f"/v1/blocks/{page_id(n)}/children") == 1, asked
    assert asked.count(path) == 4 and asked.count(f"/v1/blocks/{item['id']}/children") == 1, asked
