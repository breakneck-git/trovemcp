"""A read before a write that the deadline of its call stopped (`NotionClient.answered_by`), where
the call goes on past a read that fails: the schema read again for a property Trove lacks, a long
list of the page. The answer says that nothing was written and to call again, not that there is
no such property, nor only that the list could not be read. And what a deadline is reckoned by.

Time is counted, not waited, as in `test_write_deadline`. Every id and text is invented.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any

import pytest
from daemon import DS_MAIN, P1, Daemon, page_id
from fake_notion import FakeNotion
from test_check_on_read import add_field
from test_people_by_name import ADA, user
from test_revert_properties import STAGES
from test_update_edited_since import _props
from test_write_deadline import (  # noqa: F401 - `spent` and `still` are fixtures
    NOTHING,
    WHOLE,
    Spent,
    _long,
    _page,
    _priced,
    _sent,
    spent,
    still,
)
from test_write_move import move_daemon  # noqa: F401 - the fixture `daemon`
from test_write_new_field import add_option, create, update

from trove.sync import body_write
from trove.sync.write_journal import STOPPED
from trove.write_protocol import ANSWER_TIMEOUT_S

SCHEMA = f"^/v1/data_sources/{DS_MAIN}$"
UNREAD = "could not be read whole: Who"
Write = Callable[..., dict]


def _asks_200(fake: FakeNotion, path: str, **more: Any) -> None:
    fake.fail(path, 429, 1, method="GET", retry_after="200", code="rate_limited", **more)


def _says_to_call_again(answer: dict) -> None:
    assert answer["code"] == "notion_error", answer
    assert "asked to wait 200 s" in answer["error"] and NOTHING in answer["error"], answer


# -- the schema read again ---------------------------------------------------------------


@pytest.mark.parametrize("write", [update, create])
@pytest.mark.parametrize("lacks", ["property", "option", "people"])
def test_a_schema_not_read_in_time_does_not_say_that_there_is_no_such_property(
        daemon: Daemon, fake: FakeNotion, spent: Spent, write: Write,  # noqa: F811
        lacks: str) -> None:
    values: dict[str, Any] = {"Term": 7}
    if lacks == "option":
        add_option(fake, "Brand new")
        values = {"Status": "Brand new"}
    elif lacks == "people":
        add_field(fake, "Term", kind="people")
        values = {"Term": ["Ada Corran"]}
        fake.put_users(user(ADA, "Ada Corran"))
    else:
        add_field(fake, "Term")
    _asks_200(fake, SCHEMA)
    mark = len(fake.requests)

    answer = write(daemon, values)

    _says_to_call_again(answer)
    assert spent.s < 1
    assert _sent(fake, mark) == []
    again = write(daemon, values)
    assert again["ok"] is True, again


@pytest.mark.parametrize("write", [update, create])
def test_a_schema_read_that_hung_is_told_so_too(
        daemon: Daemon, fake: FakeNotion, spent: Spent, write: Write) -> None:  # noqa: F811
    add_field(fake, "Term")
    fake.fail(SCHEMA, 503, 1, method="GET", then=lambda: spent.more(WHOLE))

    answer = write(daemon, {"Term": 7})

    assert answer["code"] == "notion_error" and NOTHING in answer["error"], answer
    assert "HTTP 503" in answer["error"], answer


def _made_with_a_stage_since(daemon: Daemon, fake: FakeNotion, **more: Any) -> dict:
    """A page made, and then a status given to the collection: Notion fills it by itself."""
    made = daemon.call(op="create_page", profile="mover", parent={"collection": "example_db"},
                       properties={"Name": "Made"}, **more)
    _stage(fake)
    return made


def _stage(fake: FakeNotion) -> None:
    fake.source(DS_MAIN)["properties"]["Stage"] = {
        "id": "estg", "name": "Stage", "type": "status", "status": STAGES}
    fake.page(list(fake.children)[-1])["properties"]["Stage"] = {
        "id": "estg", "type": "status", "status": STAGES["options"][1]}


def test_a_revert_that_did_not_learn_the_option_in_time_does_not_call_it_an_edit(
        daemon: Daemon, fake: FakeNotion, spent: Spent) -> None:  # noqa: F811
    made = _made_with_a_stage_since(daemon, fake)
    assert made["ok"] is True, made
    _asks_200(fake, SCHEMA)
    mark = len(fake.requests)

    answer = daemon.revert(made["write_id"], profile="mover")

    _says_to_call_again(answer)
    assert _sent(fake, mark) == []
    again = daemon.revert(made["write_id"], profile="mover")
    assert again["ok"] is True, again


def test_a_page_made_by_the_call_before_is_answered_whatever_the_schema_takes(
        daemon: Daemon, fake: FakeNotion, spent: Spent) -> None:  # noqa: F811
    """The retry with the key finds it: that nothing was written would not be true of it."""
    fake.fail("^/v1/pages$", 502, 1, method="POST", applied=True)
    fake.fail("/query$", 503, 9)
    first = _made_with_a_stage_since(daemon, fake, idempotency_key="k")
    assert first["code"] == "outcome_unknown", first
    fake.clear_failures()
    _asks_200(fake, SCHEMA)

    answer = daemon.call(op="create_page", profile="mover", idempotency_key="k",
                         parent={"collection": "example_db"}, properties={"Name": "Made"})

    assert answer["ok"] is True and answer["created"] is False, answer


# -- a long list of the page -------------------------------------------------------------


def _people(fake: FakeNotion) -> list[dict]:
    people: list[dict] = _props(fake)["Who"]["people"]
    return people


@pytest.mark.parametrize("other", [False, True], ids=["itself", "one read before it"])
def test_a_list_to_write_that_was_not_read_in_time_says_to_call_again(
        daemon: Daemon, fake: FakeNotion, spent: Spent,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch, other: bool) -> None:
    """After a 429 no list of the page is asked for: neither is the one to write."""
    if other:
        _props(fake)["Owner"]["relation"] = [{"id": page_id(300 + n)} for n in range(30)]
    _long(daemon, fake, monkeypatch, 3)
    one = _people(fake)[0]["id"]
    _asks_200(fake, "/properties/")
    mark = len(fake.requests)

    answer = update(daemon, {"Who": [one]})

    _says_to_call_again(answer)
    assert UNREAD in answer["error"] and answer["error"].count(NOTHING) == 1, answer
    assert spent.s < 1
    assert _sent(fake, mark) == []
    again = update(daemon, {"Who": [one]})
    assert again["ok"] is True, again


def test_a_page_not_told_from_an_edited_one_in_time_says_to_call_again(
        daemon: Daemon, fake: FakeNotion, spent: Spent,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The caller read another version than Trove holds: whether it is that of the page is told
    by its list alone."""
    _long(daemon, fake, monkeypatch, 3)
    _asks_200(fake, "/properties/")

    answer = daemon.call(profile="editor", page_id=P1, expected_version="0" * 16,
                         properties={"Name": "Ours"})

    _says_to_call_again(answer)
    assert UNREAD in answer["error"], answer


def test_a_list_beside_the_values_that_was_not_read_in_time_stops_no_write(
        daemon: Daemon, fake: FakeNotion, spent: Spent,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch) -> None:
    _long(daemon, fake, monkeypatch, 3)
    _asks_200(fake, "/properties/")

    answer = _page(daemon)()

    assert answer["ok"] is True, answer
    assert spent.s < 1
    (kept,) = daemon.conn.execute("SELECT incomplete_json FROM pages WHERE id = ?",
                                  (P1,)).fetchone()
    assert kept is None


def test_a_list_notion_refuses_is_not_said_to_be_a_matter_of_time(
        daemon: Daemon, fake: FakeNotion, spent: Spent,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch) -> None:
    _long(daemon, fake, monkeypatch, 3)
    fake.fail("/properties/", 404, 1, method="GET")

    answer = update(daemon, {"Who": [_people(fake)[0]["id"]]})

    assert answer["code"] == "notion_error" and answer["error"].endswith(UNREAD), answer


def test_a_revert_whose_page_has_a_list_not_read_in_time_says_to_call_again(
        daemon: Daemon, fake: FakeNotion, spent: Spent,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch) -> None:
    fake.cut_long_lists()
    made = daemon.call(op="create_page", profile="mover", parent={"collection": "example_db"},
                       properties={"Name": "Made", "Who": [
                           page_id(n) for n in range(300, 340)]})
    assert made["ok"] is True, made
    _asks_200(fake, "/properties/")
    mark = len(fake.requests)

    answer = daemon.revert(made["write_id"], profile="mover")

    _says_to_call_again(answer)
    assert UNREAD in answer["error"], answer
    assert _sent(fake, mark) == []
    again = daemon.revert(made["write_id"], profile="mover")
    assert again["ok"] is True, again


@pytest.mark.parametrize("changes", ["Name", "Who"])
def test_of_a_write_that_may_have_landed_it_is_not_said_that_nothing_was_written(
        daemon: Daemon, fake: FakeNotion, spent: Spent,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch, changes: str) -> None:
    """Its daemon stopped in the middle of it, and the revert cannot tell whether it landed."""
    _long(daemon, fake, monkeypatch, 3)
    done = update(daemon, {"Name": "Ours"} if changes == "Name"
                  else {"Who": [p["id"] for p in _people(fake)[:30]]})
    assert done["ok"] is True, done
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET state = 'unknown', reason = ?, after_json = NULL, "
            "version_after = NULL WHERE id = ?", (STOPPED, done["write_id"]))
    _asks_200(fake, "/properties/")

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "outcome_unknown", answer
    assert "may have landed" in answer["error"] and UNREAD in answer["error"], answer
    assert answer["error"].endswith("; call again to look at it again"), answer
    assert NOTHING not in answer["error"], answer


# -- what a deadline is reckoned by --------------------------------------------------------


def test_the_deadline_of_a_call_is_not_that_of_the_next_of_its_thread(
        daemon: Daemon, fake: FakeNotion, spent: Spent) -> None:  # noqa: F811
    """A read waits as long as Notion asks, whatever the write before it was refused for."""
    _asks_200(fake, "^/v1/")
    write = {"op": "trash_page", "profile": "mover", "caller": "test", "page_id": P1}
    refused = daemon.service.handle(write, os.getuid())
    _says_to_call_again(refused)
    _asks_200(fake, "^/v1/")

    views = daemon.service.handle({"op": "list_views", "profile": "mover", "caller": "test",
                                   "collection": "example_db"}, os.getuid())

    assert views["ok"] is True and spent.s >= 200, views


def test_a_call_whose_markdown_takes_its_time_to_parse_is_not_refused_for_ever(
        daemon: Daemon, fake: FakeNotion, spent: Spent,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Made again, it would parse it again."""
    cpu, parse, real = [0.0], body_write.parsed_ahead, time.thread_time
    monkeypatch.setattr(time, "thread_time", lambda: real() + cpu[0])

    def slowly(op: str, request: dict) -> Any:
        cpu[0] += WHOLE
        spent.more(WHOLE)
        return parse(op, request)

    monkeypatch.setattr(body_write, "parsed_ahead", slowly)

    answer = daemon.call(op="create_page", profile="mover", parent={"collection": "example_db"},
                         properties={"Name": "Ours"}, body="One\n")

    assert answer["ok"] is True, answer


def test_a_wait_in_the_read_of_a_list_does_not_make_the_reads_after_the_write_slower(
        daemon: Daemon, fake: FakeNotion, spent: Spent, still: None,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Ten requests to a reading of the list. The first waits 10 s, and the list is read again
    for it; there the last waits 111 s, after which there is time for the write and a reading
    after it, but not were that one as slow as the first was with its wait."""
    _long(daemon, fake, monkeypatch, 10)
    _priced(fake, spent)
    ids = [one["id"] for one in _people(fake)[:30]]
    fake.fail("/properties/", 429, 1, method="GET", retry_after="10", code="rate_limited",
              then=lambda: fake.fail("/properties/", 429, 1, method="GET", retry_after="111",
                                     code="rate_limited", after=19))

    answer = update(daemon, {"Who": ids})

    assert answer["ok"] is True, answer
    assert 121 < spent.s < ANSWER_TIMEOUT_S
