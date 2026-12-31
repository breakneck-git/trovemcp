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


# The way on from a write that found the page where it was to put it, by whether that is the
# trash.
def then(page_id: str, trashed: bool) -> str:
    if trashed:
        return f"to bring it back all the same, restore_page page_id={page_id}"
    return (f"to trash it all the same, trash_page page_id={page_id} with expected_version "
            "from query")


def assert_nothing_to_revert(d: Daemon, fake: FakeNotion, page_id: str, write_id: int) -> None:
    """Its revert is refused, asked for dry too, and the page is left where it is; the tool
    that does it all the same is named."""
    where = fake.page(page_id).get("in_trash", False)
    there = "in" if where else "out of"
    mark = len(fake.requests)
    for dry_run in (True, False):
        answer = d.call(op="revert", profile="keeper", write_id=write_id, dry_run=dry_run)
        assert answer.get("code") == "invalid_value", answer
        assert answer["error"].endswith(
            f"write {write_id} changed nothing: page {page_id} was {there} the trash before it; "
            f"nothing to revert; {then(page_id, where)}"), answer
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


@pytest.mark.parametrize("op", ["create_page", "trash_page", "restore_page"])
def test_a_write_whose_revert_changed_nothing_names_the_tool_and_not_that_revert(
        daemon: Daemon, fake: FakeNotion, op: str) -> None:  # noqa: F811
    """That one has no revert: sent to it, the caller would go round. The tool named works."""
    page = done = made(daemon)
    if op != "create_page":
        done = trash(daemon, page)
    if op == "restore_page":
        done = daemon.call(op=op, profile="keeper", page_id=page["id"])
    trashed = op != "trash_page"  # where the revert is to put it, and a person did
    fake.page(page["id"])["in_trash"] = trashed
    undone = daemon.call(op="revert", profile="keeper", write_id=done["write_id"])
    assert undone["ok"] is True, undone

    again = daemon.call(op="revert", profile="keeper", write_id=done["write_id"])

    assert again.get("code") == "invalid_value", again
    assert again["error"].endswith(
        f"write {done['write_id']} is already reverted by write {undone['write_id']}, which "
        f"changed nothing; {then(page['id'], trashed)}"), again
    tool = "restore_page" if trashed else "trash_page"
    assert daemon.call(op=tool, profile="keeper", page_id=page["id"])["ok"] is True
    assert fake.page(page["id"])["in_trash"] is not trashed


def body_reads(fake: FakeNotion, page_id: str, mark: int) -> list[str]:
    """The requests for the body of the page since `mark`."""
    return [path for _, path, *_ in fake.requests[mark:]
            if path.startswith(f"/v1/blocks/{page_id}")]


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("known", [True, False], ids=["", "body not known after the write"])
@pytest.mark.parametrize("op", ["create_page", "restore_page"])
def test_the_body_of_a_page_in_the_trash_already_is_not_asked_for(
        daemon: Daemon, fake: FakeNotion, op: str, known: bool, dry_run: bool) -> None:  # noqa: F811
    """Notion lists it 404; and nothing is to go to the trash with the page."""
    def unread() -> None:
        if not known:
            fake.fail("^/v1/blocks/", status=500, times=99, method="GET")

    if op == "create_page":
        unread()
    page = done = made(daemon)
    if op == "restore_page":
        trash(daemon, page)
        unread()
        done = daemon.call(op=op, profile="keeper", page_id=page["id"])
    fake.clear_failures()
    fake.page(page["id"])["in_trash"] = True
    mark = len(fake.requests)

    answer = daemon.call(op="revert", profile="keeper", write_id=done["write_id"],
                         dry_run=dry_run)

    assert answer["ok"] is True, answer
    assert (answer["diff"], answer["inside"]) == ({"in_trash": [True, True]}, [])
    assert body_reads(fake, page["id"], mark) == []


@pytest.mark.parametrize("op", ["create_page", "restore_page"])
def test_a_body_not_found_of_a_page_out_of_the_trash_stops_the_revert(
        daemon: Daemon, fake: FakeNotion, op: str) -> None:  # noqa: F811
    """The page is read, its body 404: whether that was edited is not known."""
    page = done = made(daemon)
    if op == "restore_page":
        trash(daemon, page)
        done = daemon.call(op=op, profile="keeper", page_id=page["id"])
    fake.fail(f"^/v1/blocks/{page['id']}/children", status=404, times=99, method="GET",
              code="object_not_found")
    mark = len(fake.requests)

    answer = daemon.call(op="revert", profile="keeper", write_id=done["write_id"])
    fake.clear_failures()

    assert_failed(daemon, fake, page, answer, "notion_error")
    assert "PATCH" not in sent(fake, page["id"], mark)


@pytest.mark.parametrize("how", FAILURES)
def test_a_page_in_the_trash_still_as_the_revert_is_sent_again_has_no_body_to_read(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    page = made(daemon)
    fake.page(page["id"])["in_trash"] = True
    fail_the_patch(fake, page["id"], how)
    mark = len(fake.requests)

    answer = revert_create(daemon, page)

    assert answer["ok"] is True, answer
    assert body_reads(fake, page["id"], mark) == []


@pytest.mark.parametrize("how", FAILURES)
def test_a_page_brought_back_and_edited_before_the_revert_is_sent_again(
        daemon: Daemon, fake: FakeNotion, how: str) -> None:  # noqa: F811
    """In the trash when the call came, so its body was not read: it is read now."""
    page = made(daemon)
    fake.page(page["id"])["in_trash"] = True

    def back() -> None:
        fake.page(page["id"])["in_trash"] = False
        add_paragraph(fake, page["id"])

    fail_the_patch(fake, page["id"], how, back)

    answer = revert_create(daemon, page)

    assert_kept(daemon, fake, page, answer, "body")


def test_a_write_whose_revert_moved_the_page_names_that_revert(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    page = made(daemon)
    done = trash(daemon, page)
    undone = daemon.call(op="revert", profile="keeper", write_id=done["write_id"])
    assert undone["ok"] is True, undone

    again = daemon.call(op="revert", profile="keeper", write_id=done["write_id"])

    assert again["error"].endswith(f"already reverted by write {undone['write_id']}; revert "
                                   "that one to do it again"), again
    assert daemon.call(op="revert", profile="keeper", write_id=undone["write_id"])["ok"] is True
    assert fake.page(page["id"])["in_trash"] is True


@pytest.mark.parametrize("before", [
    "{}", None, '{"in_trash": tr', "[]", '{"in_trash": true, "x": "\\ud800"}', "[" * 200_000],
    ids=lambda text: (text or "none")[:30])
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


@pytest.mark.parametrize("held", ["null", "0", "1", '"false"'])
@pytest.mark.parametrize("op", ["trash_page", "restore_page"])
def test_a_row_that_holds_no_flag_there_is_refused(
        daemon: Daemon, fake: FakeNotion, op: str, held: str) -> None:  # noqa: F811
    """A write keeps true or false: what stands there instead is not taken for either."""
    page = made(daemon)
    done = trash(daemon, page)
    if op == "restore_page":
        done = daemon.call(op=op, profile="keeper", page_id=page["id"])
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                            (f'{{"in_trash": {held}}}', done["write_id"]))
    daemon.mark = len(fake.requests)

    refused = daemon.call(op="revert", profile="keeper", write_id=done["write_id"])

    assert refused.get("code") == "invalid_value" and "'in_trash'" in refused["error"], refused
    assert daemon.sent() == []
    assert fake.page(page["id"])["in_trash"] is (op == "trash_page")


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
