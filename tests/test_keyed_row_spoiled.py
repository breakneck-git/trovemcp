"""A call with the idempotency key of a write whose journal row is spoiled inside: what it holds is
an object still, but a value in it is of no form a write keeps.

It is refused before anything is written, by the number of the row and the key in it: no second
page or comment is made, the row stays as it was, and what stood in it is not said. A row of
another write, spoiled, stops no call. The calls go by the socket of the daemon, Notion is the
fake on 127.0.0.1. Every id, name and value is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest
from daemon import DS_MAIN, DS_OTHER, P1, Daemon
from fake_notion import FakeNotion
from test_body import block
from test_read_body import _put
from test_write_create import age, create, created_ids

from trove.sync.write_journal import landed_then_failed

KEY = "k-spoiled"
GONE = "<gone>"
# What no write keeps anywhere, and no refusal is to say.
WORDS = "spoiled-words"
NUMBER = 987654

Call = Callable[..., dict[str, Any]]


def _page(daemon: Daemon, name: str = "One", **more: Any) -> dict[str, Any]:
    return create(daemon, properties={"Name": name}, idempotency_key=KEY, **more)


def _comment(daemon: Daemon, words: str = "One", **more: Any) -> dict[str, Any]:
    return daemon.call(op="add_comment", profile="editor", page_id=P1, text=words, anchor="here",
                       idempotency_key=KEY, **more)


CALLS: dict[str, tuple[Call, str]] = {
    "create_page": (_page, "^/v1/pages$"), "add_comment": (_comment, "/v1/comments$")}


def _done(daemon: Daemon, _fake: FakeNotion, call: Call, _path: str) -> int:
    made = call(daemon)
    assert made["ok"] is True, made
    return int(made["write_id"])


def _lost(daemon: Daemon, fake: FakeNotion, call: Call, path: str, *, landed: bool = False) -> int:
    """A write that lost its answer long enough ago for Notion to list what it made."""
    fake.fail(path, 503, times=1, method="POST", applied=landed)
    fake.fail(f"^/v1/data_sources/{DS_MAIN}/query$", 500, times=3)
    lost = call(daemon)
    assert lost["code"] == "outcome_unknown", lost
    fake.clear_failures()
    age(daemon, lost["write_id"], 61)
    return int(lost["write_id"])


def _landed(daemon: Daemon, fake: FakeNotion, call: Call, path: str) -> int:
    """A write that lost its answer, and what it made is there."""
    return _lost(daemon, fake, call, path, landed=True)


def _learnt(daemon: Daemon, fake: FakeNotion, call: Call, path: str) -> int:
    """A create whose daemon stopped once it had the id of its page."""
    write_id = _lost(daemon, fake, call, path, landed=True)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'pending', target_id = ? WHERE id = ?",
                            (created_ids(fake)[0], write_id))
    _spoil(daemon, write_id, "held", {"not_as_asked": [], "body_told": True})
    return write_id


def _broke(daemon: Daemon, fake: FakeNotion, call: Call, path: str) -> int:
    """A write whose daemon broke once its request went, and landed."""
    write_id = _lost(daemon, fake, call, path, landed=True)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'failed', reason = ? WHERE id = ?",
                            (landed_then_failed(RuntimeError()), write_id))
    return write_id


def _spoil(daemon: Daemon, write_id: int, key: str, value: Any) -> None:
    (row,) = (r for r in daemon.writes() if r["id"] == write_id)
    held = {**json.loads(row["after_json"]), key: value}
    if value == GONE:
        del held[key]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(held), write_id))


def _posts(fake: FakeNotion) -> int:
    return len([p for m, p, *_ in fake.requests
                if m == "POST" and p in ("/v1/pages", "/v1/comments")])


@pytest.fixture(autouse=True)
def _a_block(daemon: Daemon, fake: FakeNotion) -> None:
    _put(fake, P1, [block("paragraph", "here")])


NO_TEXTS = [NUMBER, WORDS, [NUMBER], None]
NO_TEXT = [NUMBER, [WORDS], {"a": WORDS}]
NO_ID = [WORDS, ""]
# Which write, how it ended, the request that comes with its key, the key in its row, and what no
# write keeps there.
CASES: list[tuple[str, Callable[..., int], str, str, list[Any]]] = [
    ("create_page", _done, "One", "told", NO_TEXTS),
    ("create_page", _done, "One", "not_as_asked", NO_TEXTS),
    ("create_page", _lost, "One", "people", [
        NUMBER, WORDS, [WORDS], {"a": NUMBER}, {"a": WORDS}, None]),
    ("create_page", _lost, "One", "body_plain", NO_TEXT),
    ("create_page", _lost, "Two", "asked", [NUMBER, WORDS, [WORDS], None]),
    ("create_page", _lost, "Two", "people", [NUMBER, {"a": NUMBER}]),
    ("create_page", _lost, "Two", "body_plain", NO_TEXT),
    *(("create_page", _learnt, name, "held", [
        NUMBER, WORDS, None, {}, {"not_as_asked": NUMBER, "body_told": True},
        {"not_as_asked": [NUMBER], "body_told": True},
        {"not_as_asked": [], "body_told": WORDS}]) for name in ("One", "Two")),
    ("add_comment", _done, "One", "comment_id", [*NO_TEXT, *NO_ID, None]),
    ("add_comment", _done, "One", "block_id", [*NO_TEXT, *NO_ID, None, GONE]),
    ("add_comment", _done, "One", "discussion_id", [*NO_TEXT, *NO_ID]),
    ("add_comment", _done, "One", "not_as_asked", NO_TEXTS),
    ("add_comment", _lost, "Two", "discussion_id", NO_TEXT),
    *(("add_comment", _lost, "Two", key, [*NO_TEXT, None])
      for key in ("text", "block_id", "anchor")),
    ("add_comment", _landed, "Two", "block_id", [*NO_ID, GONE]),
    ("add_comment", _landed, "Two", "discussion_id", NO_ID),
    *((op, _lost, words, key, [WORDS, [WORDS], None, True, 1.5, 10**12])
      for op in CALLS for words in ("One", "Two")
      for key in ("clock_ahead_s", "clock_ahead_again_s")),
    *((op, _broke, "One", "unsent", [1, NUMBER, WORDS, [WORDS], None]) for op in CALLS),
]


@pytest.mark.parametrize("dry_run", [False, True], ids=["call", "dry run"])
@pytest.mark.parametrize(("op", "ended", "words", "key", "value"), [
    pytest.param(op, ended, words, key, value,
                 id=f"{op}{ended.__name__}-{words}-{key}-{json.dumps(value)}")
    for op, ended, words, key, values in CASES for value in values])
def test_a_key_whose_row_is_spoiled_is_refused_and_makes_nothing(
    daemon: Daemon, fake: FakeNotion, op: str, ended: Callable[..., int], words: str, key: str,
    value: Any, dry_run: bool
) -> None:
    call, path = CALLS[op]
    write_id = ended(daemon, fake, call, path)
    _spoil(daemon, write_id, key, value)
    (before,) = daemon.writes()
    posts = _posts(fake)

    answer = call(daemon, words, dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    said = answer["error"]
    assert repr(key) in said and f"write {write_id}" in said and "nothing was written" in said, said
    assert "a new idempotency_key" in said, said
    left, refused = daemon.writes()
    assert left == before and (refused["state"], refused["idempotency_key"]) == ("refused", None)
    assert WORDS not in f"{answer}{refused}" and str(NUMBER) not in f"{answer}{refused}"
    assert _posts(fake) == posts


# Another id, of the form of one, and the one of the row in capitals.
OTHER_ID = "00000000-0000-4000-8000-0000000fffff"
CAPITALS = "<in capitals>"
PLACES: dict[str, dict[str, Any]] = {
    "page": {}, "block": {"anchor": "here"}, "reply": {"discussion_id": "<that of the first>"}}


def _placed(daemon: Daemon, words: str, place: str, **more: Any) -> dict[str, Any]:
    where = dict(PLACES[place])
    if "discussion_id" in where:
        where["discussion_id"] = daemon.fake._comments[0]["discussion_id"]
    return daemon.call(op="add_comment", profile="editor", page_id=P1, text=words,
                       idempotency_key=KEY, **where, **more)


def _comment_landed(daemon: Daemon, fake: FakeNotion, place: str) -> int:
    """The comment of a call that lost its answer is there; the last row is of that call."""
    if place == "reply":
        assert daemon.call(op="add_comment", profile="editor", page_id=P1, text="first")["ok"]
    return _landed(daemon, fake, lambda d: _placed(d, "One", place), "/v1/comments$")


@pytest.mark.parametrize("dry_run", [False, True], ids=["call", "dry run"])
@pytest.mark.parametrize(("place", "spoiled"), [
    ("block", {"block_id": OTHER_ID}), ("block", {"block_id": CAPITALS}),
    ("block", {"block_id": GONE, "anchor": GONE}), ("block", {"discussion_id": OTHER_ID}),
    ("page", {"block_id": OTHER_ID}), ("page", {"text": WORDS}),
    ("reply", {"discussion_id": OTHER_ID}), ("reply", {"discussion_id": CAPITALS}),
    ("reply", {"discussion_id": None})], ids=json.dumps)
def test_a_comment_is_not_looked_for_by_a_request_its_write_was_not_asked(
    daemon: Daemon, fake: FakeNotion, place: str, spoiled: dict[str, Any], dry_run: bool
) -> None:
    """Each value is of the form a write keeps: the hash of the request in the row tells."""
    write_id = _comment_landed(daemon, fake, place)
    for key, value in spoiled.items():
        held = json.loads(daemon.writes()[-1]["after_json"])
        _spoil(daemon, write_id, key, held[key].upper() if value == CAPITALS else value)
    before, posts = daemon.writes(), _posts(fake)

    answer = _placed(daemon, "Two", place, dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    said = answer["error"]
    assert f"write {write_id}" in said and "nothing was written" in said, said
    assert "a new idempotency_key" in said, said
    assert not any(str(value) in said for value in (OTHER_ID, WORDS)), said
    *left, refused = daemon.writes()
    assert left == before and (refused["state"], refused["idempotency_key"]) == ("refused", None)
    assert _posts(fake) == posts


@pytest.mark.parametrize("place", PLACES)
def test_the_comment_of_another_request_with_the_key_is_found_by_a_row_that_is_whole(
    daemon: Daemon, fake: FakeNotion, place: str
) -> None:
    write_id = _comment_landed(daemon, fake, place)
    posts = _posts(fake)

    shown = _placed(daemon, "Two", place, dry_run=True)
    answer = _placed(daemon, "Two", place)

    assert shown["ok"] is True and "looks for the comment" in shown["warning"], shown
    assert (answer["write_id"], answer["created"], answer["input_differed"]) \
        == (write_id, False, True), answer
    assert _posts(fake) == posts


BODIES: list[dict[str, Any]] = [{}, {"body": "a line"}, {"body": " \n"}]


def _wide(daemon: Daemon, name: str = "One", **more: Any) -> dict[str, Any]:
    """`_page` by a profile with the rights on both collections."""
    return create(daemon, "wide", properties={"Name": name}, idempotency_key=KEY, **more)


@pytest.mark.parametrize("dry_run", [False, True], ids=["call", "dry run"])
@pytest.mark.parametrize("body", BODIES, ids=json.dumps)
@pytest.mark.parametrize("parent", [{"collection": "other_db"}, {"page_id": P1}, {}, None],
                         ids=json.dumps)
def test_a_page_is_not_looked_for_where_its_create_was_not_asked_to_make_it(
    daemon: Daemon, fake: FakeNotion, parent: Any, body: dict[str, Any], dry_run: bool
) -> None:
    """The collection of the row tells, whatever body was asked."""
    write_id = _landed(daemon, fake, lambda d: _wide(d, **body), "^/v1/pages$")
    asked = json.loads(daemon.writes()[0]["after_json"])["asked"]
    _spoil(daemon, write_id, "asked", {**asked, "parent": parent})
    (before,), posts = daemon.writes(), _posts(fake)

    answer = _wide(daemon, "Two", dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    said = answer["error"]
    assert "'asked'" in said and f"write {write_id}" in said and "nothing was written" in said, said
    assert "a new idempotency_key" in said and "other_db" not in said and P1 not in said, said
    left, refused = daemon.writes()
    assert left == before and (refused["state"], refused["idempotency_key"]) == ("refused", None)
    assert _posts(fake) == posts


@pytest.mark.parametrize("dry_run", [False, True], ids=["call", "dry run"])
@pytest.mark.parametrize("held", [WORDS, "", None, NUMBER, "other_db", "pages"], ids=json.dumps)
def test_a_create_whose_row_is_of_another_collection_than_it_asked_is_refused(
    daemon: Daemon, fake: FakeNotion, held: Any, dry_run: bool
) -> None:
    write_id = _landed(daemon, fake, _wide, "^/v1/pages$")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET collection = ? WHERE id = ?", (held, write_id))
    (before,), posts = daemon.writes(), _posts(fake)

    answer = _wide(daemon, "Two", dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    said = answer["error"]
    assert "'collection'" in said and f"write {write_id}" in said, said
    assert "nothing was written" in said and "a new idempotency_key" in said, said
    assert not held or str(held) not in said, said
    left, refused = daemon.writes()
    assert left == before and (refused["state"], refused["idempotency_key"]) == ("refused", None)
    assert _posts(fake) == posts


@pytest.mark.parametrize("dry_run", [False, True], ids=["call", "dry run"])
def test_a_create_in_a_collection_no_longer_synced_is_told_so(
    daemon: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    """Its row is whole: the collection was left out of the sync since."""
    write_id = _lost(daemon, fake, lambda d: _wide(d, parent={"collection": "other_db"}),
                     "^/v1/pages$")
    object.__setattr__(daemon.settings, "sync",
                       replace(daemon.settings.sync, exclude=(DS_OTHER,)))
    daemon.profiles_path.write_text('[profiles.wide]\nwrite = ["*"]\n')
    posts = _posts(fake)

    answer = _wide(daemon, "Two", dry_run=dry_run)

    assert answer["code"] == "unknown_collection", answer
    assert answer["error"].endswith(
        f"write {write_id}, which holds this idempotency_key, asked what is refused now: "
        "collection 'other_db' is not synced"), answer
    assert _posts(fake) == posts


@pytest.mark.parametrize("sets", [
    {"properties": {"Name": "Else"}}, {"icon": "\U0001f331"}, {"template": "default"},
    {"template": P1}], ids=json.dumps)
def test_what_else_the_row_says_was_asked_has_no_second_page_made(
    daemon: Daemon, fake: FakeNotion, sets: dict[str, Any]
) -> None:
    """The page is looked for by its creator and its time, not by what it holds."""
    write_id = _landed(daemon, fake, _wide, "^/v1/pages$")
    asked = json.loads(daemon.writes()[0]["after_json"])["asked"]
    _spoil(daemon, write_id, "asked", {**asked, **sets})
    posts = _posts(fake)

    shown = _wide(daemon, "Two", dry_run=True)
    answer = _wide(daemon, "Two")

    assert shown["ok"] is True and "looks for the page" in shown["warning"], shown
    assert (answer["ok"], answer["write_id"], answer["input_differed"]) \
        == (True, write_id, True), answer
    assert _posts(fake) == posts


@pytest.mark.parametrize("body", BODIES, ids=json.dumps)
def test_the_page_of_another_request_with_the_key_is_found_by_a_row_that_is_whole(
    daemon: Daemon, fake: FakeNotion, body: dict[str, Any]
) -> None:
    write_id = _landed(daemon, fake, lambda d: _wide(d, **body), "^/v1/pages$")
    posts = _posts(fake)

    shown = _wide(daemon, "Two", dry_run=True)
    answer = _wide(daemon, "Two")

    assert shown["ok"] is True and "looks for the page" in shown["warning"], shown
    assert (answer["write_id"], answer["created"], answer["input_differed"]) \
        == (write_id, False, True), answer
    assert _posts(fake) == posts


@pytest.mark.parametrize("dry_run", [False, True], ids=["call", "dry run"])
@pytest.mark.parametrize(("ended", "words", "value"), [
    *((_done, "One", value) for value in (None, "", WORDS)),
    *((_learnt, words, WORDS) for words in ("One", "Two"))])
def test_a_key_whose_row_does_not_name_its_page_is_refused(
    daemon: Daemon, fake: FakeNotion, ended: Callable[..., int], words: str, value: Any,
    dry_run: bool
) -> None:
    write_id = ended(daemon, fake, *CALLS["create_page"])
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET target_id = ? WHERE id = ?", (value, write_id))
    (before,) = daemon.writes()
    posts, daemon.mark = _posts(fake), len(fake.requests)

    answer = _page(daemon, words, dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    said = answer["error"]
    assert "'target_id'" in said and f"write {write_id}" in said, said
    assert "nothing was written" in said and "a new idempotency_key" in said, said
    assert WORDS not in f"{answer}{daemon.since_mark()}"
    assert daemon.writes()[0] == before and _posts(fake) == posts


@pytest.mark.parametrize("op", CALLS)
@pytest.mark.parametrize("dry_run", [False, True], ids=["call", "dry run"])
def test_the_flag_of_a_request_that_did_not_go_stops_no_other_request(
    daemon: Daemon, fake: FakeNotion, op: str, dry_run: bool
) -> None:
    """Another request looks for what the write made, whatever the flag says of it."""
    call, path = CALLS[op]
    _spoil(daemon, _landed(daemon, fake, call, path), "unsent", NUMBER)

    answer = call(daemon, "Two", dry_run=dry_run)

    assert answer["ok"] is True, answer
    assert f"looks for the {'page' if op == 'create_page' else 'comment'}" in answer["warning"] \
        if dry_run else answer["input_differed"] is True, answer


@pytest.mark.parametrize("dry_run", [False, True], ids=["call", "dry run"])
def test_the_key_of_a_page_made_is_no_key_of_another_request_whatever_is_in_its_row(
    daemon: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    """What the row told of the page is of the request that made it: it is not read for another."""
    call, path = CALLS["create_page"]
    write_id = _done(daemon, fake, call, path)
    whole = call(daemon, "Two", dry_run=dry_run)
    _spoil(daemon, write_id, "told", NUMBER)

    spoiled = call(daemon, "Two", dry_run=dry_run)

    assert whole["code"] == "idempotency_mismatch", whole
    assert (spoiled["code"], spoiled["error"]) == (whole["code"], whole["error"]), spoiled


@pytest.mark.parametrize("op", CALLS)
def test_a_row_that_says_its_request_did_not_go_and_no_more_is_sent_again_at_once(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    call, path = CALLS[op]
    write_id = _lost(daemon, fake, call, path)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'failed', reason = 'RuntimeError', "
                            "finished_at = created_at WHERE id = ?", (write_id,))
    _spoil(daemon, write_id, "unsent", True)
    daemon.mark = len(fake.requests)

    answer = call(daemon)

    assert answer["ok"] is True and answer["write_id"] == write_id, answer
    assert "unsent" not in json.loads(daemon.writes()[0]["after_json"])
    assert not [p for m, p in daemon.since_mark() if p.endswith("/query") or "comments?" in p]


@pytest.mark.parametrize("dry_run", [False, True], ids=["call", "dry run"])
@pytest.mark.parametrize(("key", "value"), [
    ("people", {"a": NUMBER}), ("body_plain", NUMBER), ("held", NUMBER),
    ("asked", {"parent": {"collection": "other_db"}, "properties": {}, "icon": None})])
def test_a_profile_without_the_rights_is_told_that_first(
    daemon: Daemon, fake: FakeNotion, key: str, value: Any, dry_run: bool
) -> None:
    """The request the row keeps is of a collection the profile of the call may not write."""
    write_id = _learnt(daemon, fake, *CALLS["create_page"])
    elsewhere = {"profile": "bystander", "parent": {"collection": "other_db"},
                 "dry_run": dry_run}
    whole = _page(daemon, "Two", **elsewhere)
    _spoil(daemon, write_id, key, value)

    spoiled = _page(daemon, "Two", **elsewhere)

    assert whole["code"] == "forbidden", whole
    assert (spoiled["code"], spoiled["error"]) == (whole["code"], whole["error"]), spoiled


@pytest.mark.parametrize(("op", "key"), [
    ("add_comment", "comment_id"), ("add_comment", "block_id"), ("create_page", "template")])
@pytest.mark.parametrize("value", [NUMBER, [WORDS]], ids=json.dumps)
def test_the_spoiled_row_of_another_write_stops_no_call(
    daemon: Daemon, fake: FakeNotion, op: str, key: str, value: Any
) -> None:
    call, path = CALLS[op]
    if op == "add_comment":  # it did not land, and its row says so no more
        fake.fail(path, 503, times=1, method="POST")
        other = daemon.call(op=op, profile="editor", page_id=P1, text="Other", anchor="here")
    else:
        other = create(daemon, properties={"Name": "Other"})
    _spoil(daemon, other["write_id"], key, value)
    ours = _lost(daemon, fake, call, path, landed=True)

    answer = call(daemon)

    assert answer["ok"] is True and answer["created"] is False, answer
    assert answer["write_id"] == ours and WORDS not in str(answer), answer
