"""A page edited past the daemon while a change of its properties waits to be sent again.

The PATCH carries no condition (Notion has none), so each time it is sent again the
daemon looks at the page first, by the rules of its first look: after a 429, which
the client waits out, and after a lost answer.
"""

from __future__ import annotations

import threading

import pytest
from fake_notion import FakeNotion
from test_write_create import daemon  # noqa: F401
from test_write_daemon import (
    DS_MAIN,
    MAIN,
    NOW,
    P1,
    P4,
    Daemon,
    main_page,
    page_id,
)
from test_write_trash_window import FAILURES, fail_the_patch, rename, sent

from trove.sync import passes


def update(d: Daemon, pid: str = P1, **properties: object) -> dict:
    return d.call(profile="editor", page_id=pid, expected_version=d.version(pid),
                  properties=properties or {"Name": "Ours"})


MANY = [page_id(100 + i) for i in range(30)]


def hold(fake: FakeNotion, ids: list[str]) -> None:
    """The whole Owner of P4, past the 25 its page shows."""
    fake.put_property_items(P4, "eown", [
        {"object": "property_item", "type": "relation", "relation": {"id": i}} for i in ids])


def cut_owner(d: Daemon, fake: FakeNotion) -> None:
    fake.put_page(DS_MAIN, main_page(4, link=MANY[:25], capped=True))
    hold(fake, MANY)
    passes.full_pass(d.conn, d.client, d.settings, MAIN, NOW)


def name(fake: FakeNotion) -> str:
    return fake.page(P1)["properties"]["Name"]["title"][0]["text"]["content"]


def assert_stopped(d: Daemon, fake: FakeNotion, answer: dict, code: str) -> None:
    """Not written, said with `code`, and the row says that a request had gone."""
    assert answer.get("code") == code, answer
    assert len(fake.patches()) == 1
    last = d.writes()[-1]
    assert (last["state"], last["reason"]) == ("failed", code)


@pytest.mark.parametrize("how", FAILURES)
def test_a_field_edited_before_the_update_is_sent_again_is_kept(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    fail_the_patch(fake, P1, how, lambda: rename(fake, P1))

    answer = update(daemon)

    assert_stopped(daemon, fake, answer, "version_conflict")
    assert name(fake) == "Edited"


def test_the_conflict_is_said_as_at_the_first_look(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    fail_the_patch(fake, P1, "429", lambda: rename(fake, P1))
    at_the_repeat = update(daemon)
    at_the_first_look = update(daemon)

    assert at_the_first_look["code"] == "version_conflict", at_the_first_look
    assert at_the_repeat["error"] == at_the_first_look["error"]
    assert "Name" in at_the_repeat["error"]


@pytest.mark.parametrize("how", FAILURES)
def test_a_member_moved_past_the_cut_before_the_update_is_sent_again(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    """A relation of 25 or more comes cut, and the page's version does not tell:
    the repeat reads it whole, as the first look did."""
    cut_owner(daemon, fake)
    fail_the_patch(fake, P4, how, lambda: hold(fake, [*MANY[:29], page_id(200)]))

    answer = update(daemon, P4, Owner=[*MANY, page_id(201)])

    assert_stopped(daemon, fake, answer, "version_conflict")
    assert "Owner" in answer["error"]


def test_a_cut_list_that_landed_though_its_answer_was_lost_is_not_an_edit(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """The cut page does not show whether the write landed: the whole list does,
    and one that is as asked is the write's own."""
    ours = [*MANY, page_id(201)]
    cut_owner(daemon, fake)
    fail_the_patch(fake, P4, "502", lambda: hold(fake, ours))

    answer = update(daemon, P4, Owner=ours)

    assert answer["ok"], answer


def test_a_page_moved_before_the_update_is_sent_again(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    elsewhere = {"type": "workspace", "workspace": True}
    fail_the_patch(fake, P1, "429", lambda: fake.page(P1).update(parent=elsewhere))

    answer = update(daemon)

    assert_stopped(daemon, fake, answer, "version_conflict")
    assert "not where Trove holds it" in answer["error"]


def test_a_stop_while_the_update_waits_is_sync_down(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    stop = threading.Event()
    daemon.client._stop = stop
    fail_the_patch(fake, P1, "429", stop.set)

    answer = update(daemon)
    stop.clear()

    assert_stopped(daemon, fake, answer, "sync_down")


def test_a_page_that_cannot_be_looked_at_again_is_notion_error(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    fail_the_patch(fake, P1, "429", lambda: fake.fail(
        f"^/v1/pages/{P1}$", status=500, times=99, method="GET"))

    answer = update(daemon)
    fake.clear_failures()

    assert_stopped(daemon, fake, answer, "notion_error")


@pytest.mark.parametrize("how", FAILURES)
def test_an_untouched_page_is_read_once_and_written_at_the_second_send(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    fail_the_patch(fake, P1, how)
    mark = len(fake.requests)

    assert update(daemon)["ok"]

    assert sent(fake, P1, mark) == ["GET", "PATCH", "GET", "PATCH", "GET"]
    assert name(fake) == "Ours"


def test_an_update_sent_once_looks_at_nothing_more(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    mark = len(fake.requests)

    assert update(daemon)["ok"]

    assert sent(fake, P1, mark) == ["GET", "PATCH", "GET"]


@pytest.mark.parametrize("how", FAILURES)
def test_a_field_edited_before_the_revert_of_an_update_is_sent_again_is_kept(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    ours = update(daemon)
    fail_the_patch(fake, P1, how, lambda: rename(fake, P1))

    answer = daemon.call(op="revert", profile="editor", write_id=ours["write_id"])

    assert answer.get("code") == "version_conflict", answer
    assert name(fake) == "Edited"
