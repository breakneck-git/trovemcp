"""A page edited past the daemon while a change of its properties waits to be sent again.

The PATCH carries no condition (Notion has none), so each time it is sent again the
daemon looks first at the page's version and place, the lists of 25 or more and the
icon the call writes: after a 429, which the client waits out, and after a lost answer.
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
from test_write_files import HOSTED_IMAGE
from test_write_trash_window import (
    FAILURES,
    assert_unknown,
    break_reads,
    fail_the_patch,
    rename,
    sent,
)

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


def crowd(d: Daemon, fake: FakeNotion) -> None:
    """P4 with an Owner of 30, which its page shows cut to 25."""
    fake.cut_long_lists()
    fake.put_page(DS_MAIN, main_page(4, link=MANY))
    passes.full_pass(d.conn, d.client, d.settings, MAIN, NOW)


# The code and the row of a list that could not be read before the repeat: after a
# 429 the write did not land, after a lost answer nobody can tell.
UNREAD = {"429": ("notion_error", "failed"), "502": ("outcome_unknown", "unknown")}


@pytest.mark.parametrize("read", [500, 429])
@pytest.mark.parametrize("how", FAILURES)
def test_a_list_that_cannot_be_read_again_is_not_an_edit(
        daemon: Daemon, fake: FakeNotion, how: str, read: int) -> None:  # noqa: F811
    ours = [*MANY, page_id(201)]
    crowd(daemon, fake)
    fake.fail(f"^/v1/pages/{P4}$", times=1, method="PATCH", applied=how == "502",
              then=lambda: fake.fail(f"^/v1/pages/{P4}/properties/", status=read, times=99,
                                     method="GET"),
              **FAILURES[how])  # type: ignore[arg-type]

    answer = update(daemon, P4, Owner=ours)
    fake.clear_failures()

    code, state = UNREAD[how]
    assert answer.get("code") == code, answer
    assert "Owner" in answer["error"] and "changed" not in answer["error"]
    assert len(fake.patches()) == 1
    last = daemon.writes()[-1]
    assert (last["state"], last["reason"]) == (state, code)


@pytest.mark.parametrize("read", [500, 429])
def test_a_list_that_cannot_be_read_at_the_first_look_is_not_an_edit(
        daemon: Daemon, fake: FakeNotion, read: int) -> None:  # noqa: F811
    crowd(daemon, fake)
    fake.fail(f"^/v1/pages/{P4}/properties/", status=read, times=99, method="GET")

    answer = update(daemon, P4, Owner=[*MANY, page_id(201)])
    fake.clear_failures()

    assert answer.get("code") == "notion_error", answer
    assert "Owner" in answer["error"] and "changed" not in answer["error"]
    assert fake.patches() == []
    last = daemon.writes()[-1]
    assert (last["state"], last["reason"]) == ("failed", "notion_error")


def test_a_list_that_cannot_be_read_after_a_lost_answer_and_a_429_is_unknown(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """The 429 is to the second send: the first may have landed all the same."""
    crowd(daemon, fake)
    fake.fail(f"^/v1/pages/{P4}$", times=1, method="PATCH", applied=True,
              **FAILURES["502"])  # type: ignore[arg-type]
    fail_the_patch(fake, P4, "429", lambda: fake.fail(
        f"^/v1/pages/{P4}/properties/", status=500, times=99, method="GET"))

    answer = update(daemon, P4, Owner=[*MANY, page_id(201)])
    fake.clear_failures()

    assert answer.get("code") == "outcome_unknown", answer
    assert len(fake.patches()) == 2
    assert daemon.writes()[-1]["state"] == "unknown"


@pytest.mark.parametrize("how", FAILURES)
def test_a_stop_while_the_list_is_read_again(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    """`sync_down` after a 429; unknown after a lost answer, as any look is."""
    crowd(daemon, fake)
    stop = threading.Event()
    daemon.client._stop = stop
    fail_the_patch(fake, P4, how, lambda: fake.fail(
        f"^/v1/pages/{P4}/properties/", status=500, times=1, method="GET", then=stop.set))

    answer = update(daemon, P4, Owner=[*MANY, page_id(201)])
    stop.clear()

    if how == "429":
        assert_stopped(daemon, fake, answer, "sync_down")
    else:
        assert_unknown(daemon, answer)


@pytest.mark.parametrize("why", ["fails", "stops"])
def test_a_page_that_cannot_be_read_after_a_lost_answer_is_unknown(
        daemon: Daemon, fake: FakeNotion, why: str) -> None:  # noqa: F811
    """The icon the call writes is read with it."""
    stops: list[threading.Event] = []
    fail_the_patch(fake, P1, "502", lambda: stops.append(
        break_reads(daemon, fake, f"^/v1/pages/{P1}$", why)))

    answer = write_icon(daemon)
    stops[0].clear()
    fake.clear_failures()

    assert_unknown(daemon, answer)


def test_a_stop_while_the_second_send_of_an_update_waits_is_unknown(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    stop = threading.Event()
    daemon.client._stop = stop
    fail_the_patch(fake, P1, "502")
    fail_the_patch(fake, P1, "429", stop.set)

    answer = update(daemon)
    stop.clear()

    assert_unknown(daemon, answer)


def test_a_stop_while_the_list_is_read_at_the_first_look_is_sync_down(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    crowd(daemon, fake)
    stop = threading.Event()
    daemon.client._stop = stop
    fake.fail(f"^/v1/pages/{P4}/properties/", status=500, times=1, method="GET", then=stop.set)

    answer = update(daemon, P4, Owner=[*MANY, page_id(201)])
    stop.clear()

    assert answer.get("code") == "sync_down", answer
    assert fake.patches() == []


def put_icon(fake: FakeNotion, icon: dict) -> None:
    fake.page(P1)["icon"] = icon


def write_icon(d: Daemon, op: str = "update_page") -> dict:
    return d.call(op=op, profile="editor", page_id=P1, expected_version=d.version(P1),
                  icon="🌱")


@pytest.mark.parametrize("how", FAILURES)
def test_an_icon_notion_hosts_put_there_before_the_update_is_sent_again_is_kept(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    """No link puts such an icon back: refused as the first look refuses it."""
    fail_the_patch(fake, P1, how, lambda: put_icon(fake, HOSTED_IMAGE))

    at_the_repeat = write_icon(daemon)
    assert_stopped(daemon, fake, at_the_repeat, "invalid_value")
    at_the_first_look = write_icon(daemon)

    assert at_the_repeat["error"] == at_the_first_look["error"]
    assert "update_page_destructive" in at_the_repeat["error"]
    assert fake.page(P1)["icon"] == HOSTED_IMAGE


def test_an_icon_put_there_meanwhile_does_not_stop_an_update_that_writes_none(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    fail_the_patch(fake, P1, "429", lambda: put_icon(fake, HOSTED_IMAGE))

    assert update(daemon)["ok"]

    assert fake.page(P1)["icon"] == HOSTED_IMAGE


@pytest.mark.parametrize("meanwhile", [HOSTED_IMAGE, {"type": "emoji", "emoji": "🌵"}],
                         ids=["hosted", "emoji"])
def test_update_page_destructive_still_replaces_the_icon_at_the_second_send(
        daemon: Daemon, fake: FakeNotion, meanwhile: dict) -> None:  # noqa: F811
    put_icon(fake, HOSTED_IMAGE)
    fail_the_patch(fake, P1, "429", lambda: put_icon(fake, meanwhile))

    assert write_icon(daemon, "update_page_destructive")["ok"]

    assert fake.page(P1)["icon"] == {"type": "emoji", "emoji": "🌱"}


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
