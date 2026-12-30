"""A page edited past the daemon while its way to the trash waits to be sent again.

The PATCH to the trash carries no condition (Notion has none), so each time it is
sent again the daemon looks at the page first: after a 429, which the client waits
out, and after a lost answer.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable

import pytest
from daemon import DS_OTHER, Daemon
from fake_notion import FakeNotion
from test_write_create import create, daemon  # noqa: F401

# How the first PATCH fails: rate limited, or its answer lost without the write.
FAILURES = {
    "429": {"status": 429, "code": "rate_limited", "retry_after": "30"},
    "502": {"status": 502},
}


def made(d: Daemon) -> dict:
    return create(d, "keeper", properties={"Name": "Made by us"})


def rename(fake: FakeNotion, page_id: str, name: str = "Edited") -> None:
    fake.page(page_id)["properties"]["Name"]["title"] = [
        {"type": "text", "text": {"content": name}, "plain_text": name, "annotations": {}}]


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


def test_a_body_that_cannot_be_read_again_after_a_429_is_notion_error(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    page = made(daemon)
    fail_the_patch(fake, page["id"], "429", lambda: fake.fail(
        f"^/v1/blocks/{page['id']}", status=500, times=99, method="GET"))

    answer = revert_create(daemon, page)
    fake.clear_failures()

    assert_failed(daemon, fake, page, answer, "notion_error")


def assert_unknown(d: Daemon, answer: dict) -> None:
    """The look after a lost answer could not be taken: the write may have landed."""
    assert answer.get("code") == "outcome_unknown", answer
    last = d.writes()[-1]
    assert (last["state"], last["reason"]) == ("unknown", "outcome_unknown")


def break_reads(d: Daemon, fake: FakeNotion, path: str, why: str) -> threading.Event:
    """The GETs of `path` fail from now on (`fails`), or the daemon is told to stop
    during the first (`stops`). The stop, to be cleared at the end."""
    stop = threading.Event()
    d.client._stop = stop
    fake.fail(path, status=500, times=99, method="GET",
              then=stop.set if why == "stops" else None)
    return stop


@pytest.mark.parametrize("why", ["fails", "stops"])
@pytest.mark.parametrize("look", ["page", "body", "page after the body"])
def test_a_look_after_a_lost_answer_that_cannot_be_taken_is_unknown(
        daemon: Daemon, fake: FakeNotion, look: str, why: str) -> None:  # noqa: F811
    page = made(daemon)
    of_page, of_body = f"^/v1/pages/{page['id']}$", f"^/v1/blocks/{page['id']}"
    stops: list[threading.Event] = []

    def broken(path: str) -> None:
        stops.append(break_reads(daemon, fake, path, why))

    def meanwhile() -> None:
        if look == "page after the body":
            fake.fail(f"{of_body}/children", status=500, times=1, method="GET",
                      then=lambda: broken(of_page))
        else:
            broken(of_page if look == "page" else of_body)

    fail_the_patch(fake, page["id"], "502", meanwhile)

    answer = revert_create(daemon, page)
    for stop in stops:
        stop.clear()
    fake.clear_failures()

    assert stops, "the read was broken"
    assert_unknown(daemon, answer)


@pytest.mark.parametrize("versioned", [True, False])
def test_a_stop_while_the_second_send_waits_is_unknown_after_a_lost_answer(
        daemon: Daemon, fake: FakeNotion, versioned: bool) -> None:  # noqa: F811
    """The 429 is to the second send: the first may have landed all the same."""
    page = made(daemon)
    stop = threading.Event()
    daemon.client._stop = stop
    fail_the_patch(fake, page["id"], "502")
    fail_the_patch(fake, page["id"], "429", stop.set)

    answer = trash(daemon, page, **({"expected_version": page["version"]} if versioned else {}))
    stop.clear()

    assert_unknown(daemon, answer)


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


@pytest.mark.parametrize("how", FAILURES)
@pytest.mark.parametrize("held", [True, False])
@pytest.mark.parametrize("send", [revert_create, trash], ids=["revert", "trash_page"])
def test_a_page_moved_before_its_way_to_the_trash_is_sent_again(
        daemon: Daemon, fake: FakeNotion, how: str, held: bool,  # noqa: F811
        send: Callable[[Daemon, dict], dict]) -> None:
    """`forbidden` in a collection the profile does not hold, else the sync is to see
    the move first. The row is `failed`, not `refused`: a request had gone."""
    page = made(daemon)
    if held:
        daemon.profiles_path.write_text(
            '[profiles.keeper]\ndelete = ["example_db", "other_db"]\n')
    fail_the_patch(fake, page["id"], how, lambda: fake.set_parent(
        page["id"], {"type": "data_source_id", "data_source_id": DS_OTHER}))

    answer = send(daemon, page) if send is revert_create else \
        trash(daemon, page, expected_version=page["version"])

    if held:
        assert_kept(daemon, fake, page, answer, "not where Trove holds it")
    else:
        assert_failed(daemon, fake, page, answer, "forbidden")


def test_a_field_edited_in_the_trash_before_the_restore_is_sent_again(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    page = made(daemon)
    gone = trash(daemon, page)
    fail_the_patch(fake, page["id"], "429", lambda: rename(fake, page["id"]))

    answer = daemon.call(op="revert", profile="keeper", write_id=gone["write_id"])

    assert answer.get("code") == "version_conflict", answer
    assert "Name" in answer["error"]
    assert fake.page(page["id"])["in_trash"]


def test_trash_page_with_no_version_asked_looks_at_the_place_alone(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """A field edited meanwhile does not stop it: no version was asked."""
    page = made(daemon)
    fail_the_patch(fake, page["id"], "429", lambda: rename(fake, page["id"]))
    mark = len(fake.requests)

    assert trash(daemon, page)["ok"]

    assert sent(fake, page["id"], mark) == ["GET", "PATCH", "GET", "PATCH"]


def assert_nothing_to_revert(d: Daemon, fake: FakeNotion, page_id: str, write_id: int) -> None:
    """Its revert is refused, asked for dry too, and the page is left where it is."""
    where = fake.page(page_id).get("in_trash", False)
    mark = len(fake.requests)
    for dry_run in (True, False):
        answer = d.call(op="revert", profile="keeper", write_id=write_id, dry_run=dry_run)
        assert answer.get("code") == "invalid_value", answer
        assert f"write {write_id} changed nothing" in answer["error"], answer
        assert "nothing to revert" in answer["error"], answer
    assert fake.page(page_id).get("in_trash", False) is where
    assert "PATCH" not in sent(fake, page_id, mark)


@pytest.mark.parametrize("op", ["trash_page", "restore_page"])
def test_a_write_that_found_the_page_so_already_is_not_reverted(
        daemon: Daemon, fake: FakeNotion, op: str) -> None:  # noqa: F811
    """What put the page there, or took it out, was not that write."""
    page = made(daemon)
    if op == "trash_page":
        assert trash(daemon, page)["ok"]
    done = daemon.call(op=op, profile="keeper", page_id=page["id"])
    assert done["ok"] is True, done

    assert_nothing_to_revert(daemon, fake, page["id"], done["write_id"])
    assert fake.page(page["id"]).get("in_trash", False) is (op == "trash_page")


@pytest.mark.parametrize("op", ["create_page", "trash_page", "restore_page"])
def test_a_revert_that_found_the_page_so_already_is_not_reverted(
        daemon: Daemon, fake: FakeNotion, op: str) -> None:  # noqa: F811
    """A person undid the write before its revert did."""
    page = made(daemon)
    done = page
    if op != "create_page":
        done = trash(daemon, page)
    if op == "restore_page":
        done = daemon.call(op=op, profile="keeper", page_id=page["id"])
    fake.page(page["id"])["in_trash"] = op != "trash_page"
    undone = daemon.call(op="revert", profile="keeper", write_id=done["write_id"])
    assert undone["ok"] is True, undone

    assert_nothing_to_revert(daemon, fake, page["id"], undone["write_id"])
    assert fake.page(page["id"])["in_trash"] is (op != "trash_page")


@pytest.mark.parametrize("before", ["{}", None])
@pytest.mark.parametrize("op", ["trash_page", "restore_page"])
def test_a_row_that_does_not_say_where_the_page_was_is_reverted(
        daemon: Daemon, fake: FakeNotion, op: str, before: str | None) -> None:  # noqa: F811
    page = made(daemon)
    done = trash(daemon, page)
    if op == "restore_page":
        done = daemon.call(op=op, profile="keeper", page_id=page["id"])
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                            (before, done["write_id"]))

    undone = daemon.call(op="revert", profile="keeper", write_id=done["write_id"])

    assert undone["ok"] is True, undone
    assert fake.page(page["id"])["in_trash"] is (op == "restore_page")


def test_the_row_of_trash_page_holds_the_page_as_the_last_look_found_it(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """A person renamed it and put it in the trash as the request waited."""
    page = made(daemon)

    def meanwhile() -> None:
        rename(fake, page["id"])
        fake.page(page["id"])["in_trash"] = True

    fail_the_patch(fake, page["id"], "429", meanwhile)

    answer = trash(daemon, page)

    assert answer["ok"] is True, answer
    assert answer["diff"] == {"in_trash": [True, True]}
    row = daemon.writes()[-1]
    assert json.loads(row["before_json"]) == {"in_trash": True}
    assert row["version_before"] == answer["version"] != page["version"]

    undone = daemon.call(op="revert", profile="keeper", write_id=answer["write_id"])

    assert undone.get("code") == "invalid_value" and "nothing to revert" in undone["error"], undone
    assert fake.page(page["id"])["in_trash"]


def test_the_row_of_a_trash_whose_answer_was_lost_holds_the_page_before_it(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """The look before it is sent again may find what the first request did."""
    page = made(daemon)
    fail_the_patch(fake, page["id"], "502", lambda: rename(fake, page["id"]))

    answer = trash(daemon, page)

    assert answer["ok"] is True, answer
    row = daemon.writes()[-1]
    assert json.loads(row["before_json"]) == {"in_trash": False}
    assert row["version_before"] == page["version"]
    # What the page left is told of the same look, not of the one after the lost answer.
    assert answer["version"] == row["version_after"] == page["version"]


# A page brought back whose answer was lost, by the call that does it.
BROUGHT_BACK = ["restore_page", "the revert of trash_page"]
EDITS: dict[str, Callable[[FakeNotion, str], None]] = {"Name": rename, "body": add_paragraph}


def bring_back(d: Daemon, page: dict, gone: dict, by: str) -> dict:
    if by == "restore_page":
        return d.call(op="restore_page", profile="keeper", page_id=page["id"])
    return d.call(op="revert", profile="keeper", write_id=gone["write_id"])


def assert_left_live(d: Daemon, fake: FakeNotion, page: dict, write_id: int) -> dict:
    """The revert of the write that brought the page back is refused with nothing sent, and
    names the call that trashes the page all the same."""
    mark = len(fake.requests)
    answer = d.call(op="revert", profile="keeper", write_id=write_id)
    assert answer.get("code") == "version_conflict", answer
    assert f"trash_page page_id={page['id']} with expected_version" in answer["error"]
    assert "PATCH" not in sent(fake, page["id"], mark)
    assert not fake.page(page["id"]).get("in_trash")
    return answer


@pytest.mark.parametrize("edited", EDITS)
@pytest.mark.parametrize("landed", [True, False], ids=["landed", "sent again"])
@pytest.mark.parametrize("by", BROUGHT_BACK)
def test_an_edit_after_a_restore_whose_answer_was_lost_is_not_taken_for_its_own(
        daemon: Daemon, fake: FakeNotion, by: str, landed: bool, edited: str) -> None:  # noqa: F811
    """A person edits the page as soon as it is live, before the daemon reads it again."""
    page = made(daemon)
    gone = trash(daemon, page)
    fake.fail(f"^/v1/pages/{page['id']}$", 502, times=1, method="PATCH", applied=landed)
    mark = len(fake.requests)
    done: list[bool] = []

    def a_person() -> None:
        if not done and "PATCH" in sent(fake, page["id"], mark) \
                and not fake.page(page["id"]).get("in_trash"):
            done.append(True)
            EDITS[edited](fake, page["id"])

    fake.slow("GET", a_person)
    back = bring_back(daemon, page, gone, by)
    assert back["ok"] is True, back
    a_person()  # where nothing was read once it was live
    assert done

    assert_left_live(daemon, fake, page, back["write_id"])


@pytest.mark.parametrize("landed", [True, False], ids=["landed", "sent again"])
@pytest.mark.parametrize("by", BROUGHT_BACK)
def test_a_page_nobody_edited_after_a_lost_restore_is_trashed_by_the_call_named(
        daemon: Daemon, fake: FakeNotion, by: str, landed: bool) -> None:  # noqa: F811
    """What was read after the lost answer may be an edit: the row does not say it is not."""
    page = made(daemon)
    gone = trash(daemon, page)
    fake.fail(f"^/v1/pages/{page['id']}$", 502, times=1, method="PATCH", applied=landed)
    back = bring_back(daemon, page, gone, by)
    assert back["ok"] is True, back
    assert back["version"] == page["version"]

    refused = assert_left_live(daemon, fake, page, back["write_id"])
    assert "cannot tell whether the body changed" in refused["error"]

    again = trash(daemon, page, expected_version=back["version"])
    assert again["ok"] is True, again
    assert fake.page(page["id"])["in_trash"]


def test_a_field_edited_as_the_answer_to_a_restore_was_lost_is_not_in_its_version(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """A write by the version given is held to the page before the edit."""
    page = made(daemon)
    gone = trash(daemon, page)
    fake.fail(f"^/v1/pages/{page['id']}$", 502, times=1, method="PATCH", applied=True,
              then=lambda: rename(fake, page["id"]))

    back = bring_back(daemon, page, gone, "restore_page")

    assert back["ok"] is True, back
    assert back["version"] == gone["version"]
    answer = trash(daemon, page, expected_version=back["version"])
    assert answer.get("code") == "version_conflict", answer
    assert not fake.page(page["id"])["in_trash"]


@pytest.mark.parametrize("by", BROUGHT_BACK)
def test_a_restore_that_waited_for_a_429_is_reverted(
        daemon: Daemon, fake: FakeNotion, by: str) -> None:  # noqa: F811
    """No answer was lost: what was read after it is the page it left."""
    page = made(daemon)
    gone = trash(daemon, page)
    fail_the_patch(fake, page["id"], "429")
    back = bring_back(daemon, page, gone, by)
    assert back["ok"] is True, back

    undone = daemon.call(op="revert", profile="keeper", write_id=back["write_id"])

    assert undone["ok"] is True, undone
    assert fake.page(page["id"])["in_trash"]


@pytest.mark.parametrize("landed", [True, False], ids=["landed", "sent again"])
def test_a_field_edited_as_the_answer_to_a_trash_was_lost_stops_its_revert(
        daemon: Daemon, fake: FakeNotion, landed: bool) -> None:  # noqa: F811
    page = made(daemon)
    fake.fail(f"^/v1/pages/{page['id']}$", 502, times=1, method="PATCH", applied=landed,
              then=lambda: rename(fake, page["id"]))
    gone = trash(daemon, page)
    assert gone["ok"] is True, gone

    answer = daemon.call(op="revert", profile="keeper", write_id=gone["write_id"])

    assert answer.get("code") == "version_conflict", answer
    assert "Name" in answer["error"]
    assert fake.page(page["id"])["in_trash"]
