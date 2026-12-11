"""A page edited past the daemon while its way to the trash waits to be sent again.

The PATCH to the trash carries no condition (Notion has none), so each time it is
sent again the daemon looks at the page first: after a 429, which the client waits
out, and after a lost answer.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

import pytest
from fake_notion import FakeNotion
from test_write_create import create, daemon  # noqa: F401
from test_write_daemon import Daemon

# How the first PATCH fails: rate limited, or its answer lost without the write.
FAILURES = {
    "429": {"status": 429, "code": "rate_limited", "retry_after": "30"},
    "502": {"status": 502},
}


def made(d: Daemon) -> dict:
    return create(d, "keeper", properties={"Name": "Made by us"})


def rename(fake: FakeNotion, page_id: str) -> None:
    fake.page(page_id)["properties"]["Name"]["title"] = [
        {"type": "text", "text": {"content": "Edited"}, "plain_text": "Edited",
         "annotations": {}}]


def add_paragraph(fake: FakeNotion, page_id: str) -> None:
    fake._append_children(page_id, {"children": [
        {"object": "block", "type": "paragraph", "paragraph": {"rich_text": [
            {"type": "text", "text": {"content": "Added"}, "plain_text": "Added",
             "annotations": {}}]}}]})


def fail_the_patch(fake: FakeNotion, page_id: str, how: str,
                   meanwhile: Callable[[], object] | None = None) -> None:
    fake.fail(f"^/v1/pages/{page_id}$", times=1, method="PATCH", then=meanwhile,
              **FAILURES[how])  # type: ignore[arg-type]


def sent(fake: FakeNotion, page_id: str, mark: int) -> list[str]:
    """The requests about the page itself since `mark`, by method."""
    return [method for method, path, *_ in fake.requests[mark:]
            if path.split("?")[0] == f"/v1/pages/{page_id}"]


def revert_create(d: Daemon, page: dict) -> dict:
    return d.call(op="revert", profile="keeper", write_id=page["write_id"])


def trash(d: Daemon, page: dict, **extra: str) -> dict:
    return d.call(op="trash_page", profile="keeper", page_id=page["id"], **extra)


def assert_kept(d: Daemon, fake: FakeNotion, page: dict, answer: dict, named: str) -> None:
    assert answer.get("code") == "version_conflict", answer
    assert named in answer["error"]
    assert not fake.page(page["id"]).get("in_trash")
    last = d.writes()[-1]
    assert (last["state"], last["reason"]) == ("failed", "version_conflict")


@pytest.mark.parametrize("how", FAILURES)
def test_a_field_edited_before_the_revert_is_sent_again(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    page = made(daemon)
    fail_the_patch(fake, page["id"], how, lambda: rename(fake, page["id"]))

    answer = revert_create(daemon, page)

    # After a lost answer the page itself is looked at first, as for any write.
    assert_kept(daemon, fake, page, answer, "Name" if how == "429" else "changed")


@pytest.mark.parametrize("how", FAILURES)
def test_a_body_edited_before_the_revert_is_sent_again(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    page = made(daemon)
    fail_the_patch(fake, page["id"], how, lambda: add_paragraph(fake, page["id"]))

    answer = revert_create(daemon, page)

    assert_kept(daemon, fake, page, answer, "body")
    assert fake._children[page["id"]], "the paragraph is where it was written"


@pytest.mark.parametrize("how", FAILURES)
def test_a_field_edited_before_trash_page_is_sent_again(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    page = made(daemon)
    fail_the_patch(fake, page["id"], how, lambda: rename(fake, page["id"]))

    answer = trash(daemon, page, expected_version=page["version"])

    assert_kept(daemon, fake, page, answer, "Name" if how == "429" else "changed")


@pytest.mark.parametrize("how", FAILURES)
@pytest.mark.parametrize("send", [revert_create, trash], ids=["revert", "trash_page"])
def test_an_untouched_page_goes_to_the_trash_at_the_second_send(
        daemon: Daemon, fake: FakeNotion, how: str,  # noqa: F811
        send: Callable[[Daemon, dict], dict]) -> None:
    page = made(daemon)
    fail_the_patch(fake, page["id"], how)

    answer = send(daemon, page) if send is revert_create else \
        trash(daemon, page, expected_version=page["version"])

    assert answer["ok"], answer
    assert fake.page(page["id"])["in_trash"]


@pytest.mark.parametrize("how", FAILURES)
def test_the_page_is_read_once_before_it_is_sent_again(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    page = made(daemon)
    fail_the_patch(fake, page["id"], how)
    mark = len(fake.requests)

    assert trash(daemon, page, expected_version=page["version"])["ok"]

    assert sent(fake, page["id"], mark) == ["GET", "PATCH", "GET", "PATCH"]


def assert_failed(d: Daemon, fake: FakeNotion, page: dict, answer: dict, code: str) -> None:
    """The look could not be taken: said as that, not as an edit, and with no way
    round it offered."""
    assert answer.get("code") == code, answer
    assert "trash_page" not in answer["error"]
    assert not fake.page(page["id"]).get("in_trash")
    last = d.writes()[-1]
    assert (last["state"], last["reason"]) == ("failed", code)


def test_a_stop_while_the_revert_waits_is_sync_down(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    page = made(daemon)
    stop = threading.Event()
    daemon.client._stop = stop
    fail_the_patch(fake, page["id"], "429", stop.set)

    answer = revert_create(daemon, page)
    stop.clear()

    assert_failed(daemon, fake, page, answer, "sync_down")


@pytest.mark.parametrize("how", FAILURES)
def test_a_body_that_cannot_be_read_again_is_notion_error(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    page = made(daemon)
    fail_the_patch(fake, page["id"], how, lambda: fake.fail(
        f"^/v1/blocks/{page['id']}", status=500, times=99, method="GET"))

    answer = revert_create(daemon, page)
    fake.clear_failures()

    assert_failed(daemon, fake, page, answer, "notion_error")


def test_a_body_that_cannot_be_read_before_the_revert_is_notion_error(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    page = made(daemon)
    fake.fail(f"^/v1/blocks/{page['id']}", status=500, times=99, method="GET")

    answer = revert_create(daemon, page)
    fake.clear_failures()

    assert_failed(daemon, fake, page, answer, "notion_error")
    assert fake.patches() == []


def test_a_stop_while_the_body_is_read_before_the_revert_is_sync_down(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    page = made(daemon)
    stop = threading.Event()
    daemon.client._stop = stop
    fake.fail(f"^/v1/blocks/{page['id']}", status=500, times=1, method="GET", then=stop.set)

    answer = revert_create(daemon, page)
    stop.clear()

    assert_failed(daemon, fake, page, answer, "sync_down")
    assert fake.patches() == []


@pytest.mark.parametrize("how", FAILURES)
def test_a_field_edited_while_the_body_is_read_again(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    """The page is looked at after its body: reading the body takes time."""
    page = made(daemon)
    fail_the_patch(fake, page["id"], how, lambda: fake.fail(
        f"^/v1/blocks/{page['id']}/children", status=500, times=1, method="GET",
        then=lambda: rename(fake, page["id"])))

    answer = revert_create(daemon, page)

    assert_kept(daemon, fake, page, answer, "Name")


def test_a_page_moved_before_trash_page_is_sent_again(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    page = made(daemon)
    elsewhere = {"type": "workspace", "workspace": True}
    fail_the_patch(fake, page["id"], "429",
                   lambda: fake.page(page["id"]).update(parent=elsewhere))

    answer = trash(daemon, page, expected_version=page["version"])

    assert answer.get("code") == "version_conflict", answer
    assert "not where Trove holds it" in answer["error"]
    assert not fake.page(page["id"]).get("in_trash")


def test_a_field_edited_in_the_trash_before_the_restore_is_sent_again(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    page = made(daemon)
    gone = trash(daemon, page)
    fail_the_patch(fake, page["id"], "429", lambda: rename(fake, page["id"]))

    answer = daemon.call(op="revert", profile="keeper", write_id=gone["write_id"])

    assert answer.get("code") == "version_conflict", answer
    assert "Name" in answer["error"]
    assert fake.page(page["id"])["in_trash"]


def test_trash_page_with_no_version_asked_looks_at_nothing_more(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    page = made(daemon)
    fail_the_patch(fake, page["id"], "429", lambda: rename(fake, page["id"]))
    mark = len(fake.requests)

    assert trash(daemon, page)["ok"]

    assert sent(fake, page["id"], mark) == ["GET", "PATCH", "PATCH"]
