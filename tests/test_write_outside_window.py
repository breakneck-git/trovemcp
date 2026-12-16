"""A page outside databases moved while a change of it waits to be sent again.

Its place is compared before each repeat by the rules of the first look: the page,
or one above it, may have left `page:<id>` meanwhile. The pages and the profiles are
those of `test_write_outside`. Every id, name and value is invented.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fake_notion import FakeNotion
from test_write_daemon import Daemon
from test_write_outside import (
    BLOCK,
    CHILD,
    DEEP,
    ROOT,
    STRAY,
    WORKSPACE,
    outside_daemon,  # noqa: F401
    retitle,
)
from test_write_trash_window import FAILURES, fail_the_patch, sent

PROFILE = "root_delete"


def update(d: Daemon, pid: str) -> dict:
    return retitle(d, pid, PROFILE)


def trash(d: Daemon, pid: str) -> dict:
    return d.call(op="trash_page", profile=PROFILE, page_id=pid)


def trash_at_version(d: Daemon, pid: str) -> dict:
    return d.call(op="trash_page", profile=PROFILE, page_id=pid,
                  expected_version=d.version(pid))


def restore(d: Daemon, pid: str) -> dict:
    return d.call(op="restore_page", profile=PROFILE, page_id=pid)


def revert(d: Daemon, _pid: str) -> dict:
    return d.call(op="revert", profile=PROFILE, write_id=d.writes()[-1]["id"])


# What is sent, and what is done to the page first.
SENDS: dict[str, tuple[Callable[[Daemon, str], dict], Callable[[Daemon, str], dict] | None]] = {
    "update_page": (update, None),
    "trash_page": (trash, None),
    "trash_page at a version": (trash_at_version, None),
    "restore_page": (restore, trash),
    "revert of an update": (revert, update),
    "revert of a trash": (revert, trash),
}


def held(fake: FakeNotion, pid: str) -> tuple[str, bool]:
    page = fake.page(pid)
    title = page["properties"]["title"]["title"][0]["text"]["content"]
    return title, bool(page.get("in_trash"))


@pytest.mark.parametrize("how", FAILURES)
@pytest.mark.parametrize("what", SENDS)
def test_a_page_moved_out_of_the_area_before_the_repeat_is_not_written(
        daemon: Daemon, fake: FakeNotion, what: str, how: str) -> None:
    send, first = SENDS[what]
    if first is not None:
        assert first(daemon, CHILD)["ok"]
    before, patches = held(fake, CHILD), len(fake.patches())
    fail_the_patch(fake, CHILD, how, lambda: fake.set_parent(CHILD, WORKSPACE))

    answer = send(daemon, CHILD)

    assert answer.get("code") == "forbidden", answer
    assert f"it is not under page:{ROOT}" in answer["error"]
    assert held(fake, CHILD) == before
    assert len(fake.patches()) == patches + 1
    last = daemon.writes()[-1]
    assert (last["state"], last["reason"]) == ("failed", "forbidden")


def create(d: Daemon, _pid: str) -> dict:
    return d.call(op="create_page", profile=PROFILE, parent={"page_id": ROOT},
                  properties={"title": "New"})


@pytest.mark.parametrize("first", [restore, create], ids=["restore_page", "create_page"])
def test_a_page_moved_out_of_the_area_while_its_body_is_read_is_not_trashed(
        daemon: Daemon, fake: FakeNotion, first: Callable[[Daemon, str], dict]) -> None:
    """A revert that trashes reads the body before the request: nothing is sent, so
    the row is `refused`."""
    if first is restore:
        assert trash(daemon, CHILD)["ok"]
    done = first(daemon, CHILD)
    assert done["ok"], done
    pid = CHILD if first is restore else done["id"]
    patches = len(fake.patches())
    fake.fail(f"^/v1/blocks/{pid}", 500, times=1, method="GET",
              then=lambda: fake.set_parent(pid, WORKSPACE))

    answer = revert(daemon, pid)

    assert answer.get("code") == "forbidden", answer
    assert f"it is not under page:{ROOT}" in answer["error"]
    assert not fake.page(pid).get("in_trash")
    assert len(fake.patches()) == patches
    last = daemon.writes()[-1]
    assert (last["state"], last["reason"]) == ("refused", "forbidden")


@pytest.mark.parametrize("op, method", [("append_body", "PATCH"), ("add_comment", "POST")])
def test_a_body_or_a_comment_of_a_page_moved_out_of_the_area_is_not_written(
        daemon: Daemon, fake: FakeNotion, op: str, method: str) -> None:
    read = daemon.call(op="read_body", page_id=CHILD)
    asked = {"text": "note"} if op == "add_comment" else {
        "markdown": "new", "expected_body_version": read["body_version"]}
    fake.fail("^/v1/", 429, times=1, method=method, code="rate_limited", retry_after="30",
              then=lambda: fake.set_parent(CHILD, WORKSPACE))
    mark = len(fake.requests)

    answer = daemon.call(op=op, profile=PROFILE, page_id=CHILD, **asked)

    assert answer.get("code") == "forbidden", answer
    assert f"it is not under page:{ROOT}" in answer["error"]
    assert [m for m, *_ in fake.requests[mark:] if m != "GET"] == [method]
    assert fake.block_ids(CHILD) == [] and fake.comments() == []
    last = daemon.writes()[-1]
    assert (last["state"], last["reason"]) == ("failed", "forbidden")


def test_a_page_moved_out_of_the_area_while_its_chain_was_read_is_not_written(
        daemon: Daemon, fake: FakeNotion) -> None:
    """The first reading of its place, before any request, waits at the block above it:
    the page, read before that, is elsewhere once the wait is over."""
    read = daemon.call(op="read_body", page_id=DEEP)
    fake.fail(f"^/v1/blocks/{BLOCK}$", 429, times=1, method="GET", code="rate_limited",
              retry_after="30", then=lambda: fake.set_parent(DEEP, WORKSPACE))
    mark = len(fake.requests)

    answer = daemon.call(op="append_body", profile=PROFILE, page_id=DEEP, markdown="new",
                         expected_body_version=read["body_version"])

    assert answer.get("code") == "forbidden", answer
    assert f"it is not under page:{ROOT}" in answer["error"]
    assert [m for m, *_ in fake.requests[mark:] if m != "GET"] == []
    assert fake.block_ids(DEEP) == []


@pytest.mark.parametrize("first", [None, "trash_page"], ids=["trash_page", "revert of a trash"])
def test_the_new_place_is_held_at_the_level_of_what_is_sent(
        daemon: Daemon, fake: FakeNotion, first: str | None) -> None:
    """The profile writes at the new place, and trashes or restores only at the old."""
    daemon.profiles_path.write_text(f"""
[profiles.uneven]
write = ["page:{ROOT}", "page:{STRAY}"]
delete = ["page:{ROOT}"]
""")
    asked: dict = {"op": "trash_page", "page_id": CHILD}
    if first is not None:
        done = daemon.call(op=first, profile="uneven", page_id=CHILD)
        assert done["ok"], done
        asked = {"op": "revert", "write_id": done["write_id"]}
    before = held(fake, CHILD)
    fail_the_patch(fake, CHILD, "429", lambda: fake.set_parent(
        CHILD, {"type": "page_id", "page_id": STRAY}))

    answer = daemon.call(profile="uneven", **asked)

    assert answer.get("code") == "forbidden", answer
    assert "has no delete on" in answer["error"]
    assert held(fake, CHILD) == before
    assert daemon.writes()[-1]["state"] == "failed"


@pytest.mark.parametrize("send", [update, trash])
def test_a_page_whose_parent_moved_out_of_the_area_before_the_repeat(
        daemon: Daemon, fake: FakeNotion, send: Callable[[Daemon, str], dict]) -> None:
    """The page is under the same block: it is the block that left."""
    before = held(fake, DEEP)
    fail_the_patch(fake, DEEP, "429", lambda: fake.put_block(BLOCK, WORKSPACE))

    answer = send(daemon, DEEP)

    assert answer.get("code") == "forbidden", answer
    assert held(fake, DEEP) == before


@pytest.mark.parametrize("send", [update, trash])
def test_a_page_moved_within_the_area_before_the_repeat_is_written(
        daemon: Daemon, fake: FakeNotion, send: Callable[[Daemon, str], dict]) -> None:
    fail_the_patch(fake, CHILD, "429", lambda: fake.set_parent(
        CHILD, {"type": "block_id", "block_id": BLOCK}))

    answer = send(daemon, CHILD)

    assert answer["ok"], answer


# The code and the row of a chain that could not be read before the repeat.
UNREAD = {"429": ("notion_error", "failed"), "502": ("outcome_unknown", "unknown")}


@pytest.mark.parametrize("how", FAILURES)
@pytest.mark.parametrize("send", [update, trash])
def test_a_chain_that_cannot_be_read_before_the_repeat(
        daemon: Daemon, fake: FakeNotion, send: Callable[[Daemon, str], dict],
        how: str) -> None:
    fail_the_patch(fake, DEEP, how, lambda: fake.fail(
        f"^/v1/blocks/{BLOCK}$", status=500, times=99, method="GET"))

    answer = send(daemon, DEEP)
    fake.clear_failures()

    code, state = UNREAD[how]
    assert answer.get("code") == code, answer
    last = daemon.writes()[-1]
    assert (last["state"], last["reason"]) == (state, code)


def test_a_profile_of_every_page_reads_no_chain_before_the_repeat(
        daemon: Daemon, fake: FakeNotion) -> None:
    fail_the_patch(fake, DEEP, "429")
    mark = len(fake.requests)

    assert retitle(daemon, DEEP, "loose")["ok"]

    assert sent(fake, DEEP, mark) == ["GET", "PATCH", "GET", "PATCH", "GET"]
    assert not [path for _m, path, *_ in fake.requests[mark:] if "/blocks/" in path]
