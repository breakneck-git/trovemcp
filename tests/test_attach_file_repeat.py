"""The same file sent to the same page again: one block, whatever became of the calls
before, their lost answers and a daemon stopped in the middle.

The calls go as in `test_attach_file`: by the tool of a real server, or by the socket of
the daemon where a test is of the bytes asked for. The fake Notion answers as the live one
was seen to: an upload expires until it is attached and never after (probe T1), a second
attachment of one upload is a second block (T5), and a block names its file only where it is
of type `file` (T4). Every id, name and value is invented.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from daemon import DS_MAIN, DS_OTHER, P1, P2, PROFILES, Daemon, text, writes_waiting
from fake_notion import BOT_ID, FILES_HOST, PERSON_ID, FakeNotion, database_of
from support import link_hash
from test_attach_file import (  # noqa: F401 - fixtures
    ALL_SENT,
    PDF,
    TAKEN,
    TAKEN_OR_FOLDER,
    _attach,
    _described,
    _sender,
    _sent,
    _uploads,
    folder,
    sender,
)
from test_body import block
from test_read_body import _put
from test_server_write import _payload, _refusal
from test_write_read_last import _as_asked
from test_write_two_turns import _reached, _until, held  # noqa: F401 - a fixture

from trove import db, write_protocol
from trove.notion import NotionHTTPError, Stopped
from trove.sync import attach, write_socket
from trove.sync.write_journal import Journal, trim_past_keep

PUT = ("PATCH", "children")
LOST: dict[str, Any] = {"status": 503, "times": 1, "method": "PATCH"}


def _again(daemon: Daemon, sender: Any, **changed: Any) -> tuple[dict[str, Any], bool]:  # noqa: F811
    """The call made again from here, its answer, and whether it asked for the bytes. The
    requests of the calls before are counted no more."""
    daemon.mark = len(daemon.fake.requests)
    one = sender(**changed)
    answer = one.heard()
    if answer != write_protocol.GO:
        return answer, False
    one.send(PDF)
    return one.heard(), True


def _gets(daemon: Daemon) -> list[str]:
    """What the calls since the mark read of Notion, in order, ids left out."""
    kinds = {"pages": "page", "users": "me", "file_uploads": "upload"}
    read = []
    for method, path in daemon.since_mark():
        if method == "GET":
            parts = path.partition("?")[0].split("/")
            read.append("children" if parts[-1] == "children" else kinds.get(parts[2], "block"))
    return read


def _kept(row: dict[str, Any]) -> dict[str, Any]:
    return json.loads(row["after_json"])


def _lost(daemon: Daemon, fake: FakeNotion, sender: Any, *, landed: bool = True,  # noqa: F811
          **changed: Any) -> dict[str, Any]:
    """The row of a call that lost the answer to putting the file on the page, `landed` or
    not, and that Notion told nothing more after: nobody knows whether it is there."""
    fake.fail("/children$", applied=landed, **LOST)
    fake.fail("/file_uploads/[^/]+$", 503, times=99, method="GET")
    answer, _ = _again(daemon, sender, **changed)
    fake.clear_failures()
    assert answer["code"] == "outcome_unknown", answer
    row = daemon.writes()[-1]
    assert row["state"] == "unknown" and answer["write_id"] == row["id"]
    return row


def _lands(daemon: Daemon, row: dict[str, Any]) -> None:
    """The request of the write of `row` comes to the page late."""
    daemon.client.append_block_children(P1, {"children": [{"type": "pdf", "pdf": {
        "type": "file_upload", "file_upload": {"id": _kept(row)["upload_id"]}}}]})


def _others(daemon: Daemon, name: str = "q3.pdf", kind: str = "pdf", page: str = P1) -> str:
    """The id of a block with a file put on the page by the token's bot, and by no write of
    the journal: another program with the same token."""
    client = daemon.client
    made = client.create_file_upload(name)
    client.send_file_upload(made["id"], name, made["content_type"], PDF)
    shown = {"type": "file_upload", "file_upload": {"id": made["id"]}}
    return client.append_block_children(
        page, {"children": [{"type": kind, kind: shown}]})["results"][0]["id"]


def _block(fake: FakeNotion, block_id: str) -> dict[str, Any]:
    return next(b for blocks in fake._children.values() for b in blocks if b["id"] == block_id)


def _path_of(fake: FakeNotion, block_id: str) -> str:
    """What the row is to know the file of the block by."""
    shown = _block(fake, block_id)
    return link_hash(shown[shown["type"]])


def _edited(fake: FakeNotion, block_id: str, by: str = PERSON_ID) -> dict[str, Any]:
    """What the block shows, for a test to change as `by` does."""
    shown = _block(fake, block_id)
    shown["last_edited_by"] = {"object": "user", "id": by}
    return shown[shown["type"]]


def _replaced(fake: FakeNotion, block_id: str, by: str = PERSON_ID,
              name: str | None = "holiday.txt") -> None:
    """Another file put in the block; `name`: what a block of type `file` calls it."""
    shown = _edited(fake, block_id, by)
    shown["file"] = {**shown["file"], "url": f"{FILES_HOST}/another/upload/holiday"}
    if "name" in shown and name is not None:
        shown["name"] = name


def _spelled_anew(fake: FakeNotion, block_id: str) -> None:
    """Notion spells the path of the link anew: nobody edited the block."""
    shown = _edited(fake, block_id, BOT_ID)
    shown["file"] = {**shown["file"], "url": f"{FILES_HOST}/v2{urlsplit(shown['file']['url']).path}"}


def _on_the_page(daemon: Daemon, op: str, block_id: str, page: str = P1,
                 **changed: Any) -> dict[str, Any]:
    """The answer to a write of Trove's to one block of the body of `page`."""
    of = {"block_ids": [block_id]} if op == "delete_blocks" else {
        "block_id": block_id, "markdown": "anew"}
    return daemon.call(**{"op": op, "profile": "sender", "page_id": page, **of,
                          "expected_body_version": daemon.read_ok(page)["body_version"], **changed})


def _off_and_back(daemon: Daemon, fake: FakeNotion, block_id: str, *,
                  dry_run: bool = False) -> None:
    """Trove takes the block off the page and brings it back, which makes the token's user its
    last editor; a dry run does neither."""
    gone = _on_the_page(daemon, "delete_blocks", block_id, dry_run=dry_run)
    assert gone["ok"] is True, gone
    if not dry_run:
        back = daemon.revert(gone["write_id"], profile="sender")
        assert back["ok"] is True, back
        _block(fake, block_id)["last_edited_by"] = {"object": "user", "id": BOT_ID}


def _moved(fake: FakeNotion, block_id: str, parent: str) -> None:
    """A person drags the block under another parent. Notion names them as the one who edited
    it last, though what it holds is as it was (probe T3)."""
    found = _block(fake, block_id)
    for blocks in fake._children.values():
        if found in blocks:
            blocks.remove(found)
    fake._children.setdefault(parent, []).append(found)
    found["last_edited_by"] = {"object": "user", "id": PERSON_ID}


# -- the same file, the same page --------------------------------------------------


def test_the_same_file_sent_again_is_one_block(
    daemon: Daemon, fake: FakeNotion, folder: Path  # noqa: F811
) -> None:
    first = _payload(_attach(daemon, folder / "q3.pdf"))
    daemon.mark = len(fake.requests)
    second = _payload(_attach(daemon, folder / "q3.pdf"))

    assert first["created"] is True
    assert second == {**first, "created": False}
    assert fake.block_ids(P1) == [first["block_id"]]
    assert daemon.sent() == [] and len(daemon.writes()) == 1
    # The page, as before any write, and the block.
    assert _gets(daemon) == ["page", "block"]


def test_the_bytes_of_a_file_already_there_are_not_asked_for(
    daemon: Daemon, sender: Any  # noqa: F811
) -> None:
    first = _sent(sender)

    assert _again(daemon, sender) == ({**first, "created": False}, False)


def test_the_plan_does_not_stop_a_file_already_there(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    first = _sent(sender)
    daemon.service._attachments._plan_max = None
    fake.upload_limit = 1

    assert _again(daemon, sender) == ({**first, "created": False}, False)


def test_the_same_bytes_under_another_name_are_another_file(
    daemon: Daemon, fake: FakeNotion, folder: Path  # noqa: F811
) -> None:
    (folder / "copy.pdf").write_bytes(PDF)

    first = _payload(_attach(daemon, folder / "q3.pdf"))
    second = _payload(_attach(daemon, folder / "copy.pdf"))

    assert second["created"] is True
    assert fake.block_ids(P1) == [first["block_id"], second["block_id"]]


def test_other_bytes_under_the_same_name_are_another_file(
    daemon: Daemon, fake: FakeNotion, folder: Path  # noqa: F811
) -> None:
    first = _payload(_attach(daemon, folder / "q3.pdf"))
    (folder / "q3.pdf").write_bytes(PDF + b"corrected\n")
    second = _payload(_attach(daemon, folder / "q3.pdf"))

    assert second["created"] is True
    assert fake.block_ids(P1) == [first["block_id"], second["block_id"]]


def test_the_same_file_on_another_page_has_a_block_of_its_own(
    daemon: Daemon, fake: FakeNotion, folder: Path  # noqa: F811
) -> None:
    first = _payload(_attach(daemon, folder / "q3.pdf"))
    other = _payload(_attach(daemon, folder / "q3.pdf", P2))

    assert other["created"] is True
    assert (fake.block_ids(P1), fake.block_ids(P2)) == ([first["block_id"]], [other["block_id"]])


def test_two_calls_at_once_put_one_block(
    daemon: Daemon, fake: FakeNotion, sender: Any, held: Any  # noqa: F811
) -> None:
    release = held("/send$")
    first = sender()
    assert first.heard() == write_protocol.GO
    first.send(PDF)
    _until(lambda: _reached(daemon, "POST", "/send"), "the file on its way to Notion")
    second = sender()
    release.set()
    made, again = first.heard(), second.heard()

    assert made["created"] is True and again == {**made, "created": False}
    assert fake.block_ids(P1) == [made["block_id"]]


def test_the_row_holds_the_hash_of_the_request_and_not_that_of_the_file(
    daemon: Daemon, sender: Any  # noqa: F811
) -> None:
    _sent(sender)
    _again(daemon, sender, page_id=P2)

    one, other = daemon.writes()
    assert len(one["request_hash"]) == 64 and one["request_hash"] != other["request_hash"]
    assert _described()["sha256"] not in json.dumps(one)


# -- the block since -----------------------------------------------------------------


@pytest.mark.parametrize("since", ["in the trash", "on another page", "of another type",
                                   "not to be read"])
def test_a_file_no_longer_there_is_put_there_anew(
    daemon: Daemon, fake: FakeNotion, folder: Path, since: str  # noqa: F811
) -> None:
    first = _payload(_attach(daemon, folder / "q3.pdf"))
    gone = first["block_id"]
    if since == "in the trash":
        fake._trash_block(gone)
    elif since == "on another page":
        _moved(fake, gone, P2)
    elif since == "of another type":
        shown = _block(fake, gone)
        shown["type"], shown["file"] = "file", shown.pop("pdf")
    else:
        fake.fail(f"/blocks/{gone}$", 404, times=1, code="object_not_found")

    second = _payload(_attach(daemon, folder / "q3.pdf"))

    assert second["created"] is True and second["write_id"] != first["write_id"]
    assert fake.block_ids(P1)[-1] == second["block_id"] != gone
    # And it is the new one that a third call finds.
    assert _payload(_attach(daemon, folder / "q3.pdf")) == {**second, "created": False}


@pytest.mark.parametrize("left", ["nothing", "our file", "another file, by a program",
                                  "another file, by a person"])
@pytest.mark.parametrize("kind", ["bookmark", None, "not given"])
def test_a_block_of_another_kind_has_no_file_whatever_is_left_where_ours_was(
    daemon: Daemon, fake: FakeNotion, sender: Any, kind: str | None, left: str  # noqa: F811
) -> None:
    """Nobody saw Notion leave the old key of a block that changed its kind: nothing is
    concluded from what is there."""
    first = _sent(sender)
    shown = _block(fake, first["block_id"])
    if left == "nothing":
        shown["pdf"] = {}
    elif left != "our file":
        _replaced(fake, first["block_id"], by=PERSON_ID if "person" in left else BOT_ID)
    if kind == "not given":
        del shown["type"]
    else:
        shown["type"] = kind

    second, asked = _again(daemon, sender)

    assert (second["ok"], second.get("created"), asked) == (True, True, True), second
    assert fake.block_ids(P1) == [first["block_id"], second["block_id"]]


def test_a_file_moved_inside_the_page_is_there(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    toggle = block("toggle", "attachments")
    _put(fake, P1, [toggle])
    first = _sent(sender)
    _moved(fake, first["block_id"], toggle["id"])

    assert _again(daemon, sender) == ({**first, "created": False}, False)
    assert _gets(daemon) == ["page", "block", "block"]


@pytest.mark.parametrize("since", ["renamed", "captioned", "moved"])
def test_a_block_a_person_changed_with_our_file_in_it_still_has_it(
    daemon: Daemon, fake: FakeNotion, sender: Any, since: str  # noqa: F811
) -> None:
    toggle = block("toggle", "attachments")
    _put(fake, P1, [toggle])
    first, _ = _again(daemon, sender, name="notes.txt")
    shown = _edited(fake, first["block_id"])
    if since == "renamed":
        shown["name"] = "notes of the quarter.txt"
    elif since == "captioned":
        shown["caption"] = text("the notes")
    else:
        _moved(fake, first["block_id"], toggle["id"])

    assert _again(daemon, sender, name="notes.txt") == ({**first, "created": False}, False)
    assert daemon.sent() == []


@pytest.mark.parametrize("later", ["the block", "a dry run"])
def test_a_later_write_of_ours_to_the_block_does_not_make_the_file_in_it_ours(
    daemon: Daemon, fake: FakeNotion, sender: Any, later: str  # noqa: F811
) -> None:
    """A person put another file in the block, and Trove took the block off and brought it
    back: the token's user is its last editor, and the file is still that of the person."""
    first = _sent(sender)
    if later == "the block":
        _replaced(fake, first["block_id"])
    else:
        _spelled_anew(fake, first["block_id"])
    _off_and_back(daemon, fake, first["block_id"], dry_run=later == "a dry run")
    if later == "a dry run":
        assert _again(daemon, sender) == ({**first, "created": False}, False)
        return

    _cannot_be_told(daemon, sender, first, "q3.pdf")


@pytest.mark.parametrize("lost", [False, True], ids=["answered", "lost"])
@pytest.mark.parametrize("other", ["an update", "a refused delete", "a delete at an old version",
                                   "a delete before it", "a delete on another page",
                                   "a delete of a body changed in a pause"])
def test_a_write_that_brought_no_block_back_leaves_the_file_known(
    daemon: Daemon, fake: FakeNotion, sender: Any, other: str, lost: bool  # noqa: F811
) -> None:
    """An `update_block` takes no block with a file."""
    beside, elsewhere = block("paragraph", "beside"), block("paragraph", "elsewhere")
    holds = block("paragraph", "left", children=[block("paragraph", "below")])
    _put(fake, P1, [beside, holds])
    _put(fake, P2, [elsewhere, block("paragraph", "left there")])
    if other == "a delete before it":
        assert _on_the_page(daemon, "delete_blocks", beside["id"])["ok"] is True
    write_id = _lost(daemon, fake, sender)["id"] if lost else _sent(sender)["write_id"]
    *_, ours = fake.block_ids(P1)
    if not lost:
        _spelled_anew(fake, ours)
    if other == "an update":
        assert _on_the_page(daemon, "update_block", beside["id"])["ok"] is True
    elif other == "a delete on another page":
        assert _on_the_page(daemon, "delete_blocks", elsewhere["id"], P2)["ok"] is True
    elif other == "a refused delete":
        refused = _on_the_page(daemon, "delete_blocks", beside["id"], expected_body_version="")
        assert (daemon.writes()[-1]["state"], daemon.writes()[-1]["target_id"]) == (
            "refused", P1), refused
    elif other == "a delete at an old version":
        version = daemon.read_ok(P1)["body_version"]
        _put(fake, P1, [*fake._children[P1], block("paragraph", "added since")])
        old = _on_the_page(daemon, "delete_blocks", beside["id"], expected_body_version=version)
        assert (old["code"], daemon.writes()[-1]["state"]) == ("version_conflict", "failed"), old
    elif other == "a delete of a body changed in a pause":
        # The first level is read where the pause begins (`after`: past the read of the version):
        # the body is looked at anew before the first request, and is another one.
        fake.fail(f"/blocks/{holds['id']}/children", 429, 1, retry_after="1", method="GET", after=1,
                  then=lambda: _put(fake, P1, [*fake._children[P1], block("paragraph", "since")]))
        old = _on_the_page(daemon, "delete_blocks", beside["id"])
        assert (old["code"], daemon.writes()[-1]["state"]) == ("version_conflict", "failed"), old
        assert "since" not in daemon.writes()[-1]["before_json"], daemon.writes()[-1]
        assert not [asked for asked in daemon.sent() if asked[0] == "DELETE"], daemon.sent()

    answer, asked = _again(daemon, sender)

    assert (answer, asked) == ({"ok": True, "write_id": write_id, "created": False,
                                "block_id": ours}, False)


@pytest.mark.parametrize(("fails", "state"), [
    (None, "done"), ({"status": 503, "times": 9, "applied": True}, "unknown"),
    ({"status": 400, "times": 1}, "failed")], ids=["done", "its answer lost", "refused by Notion"])
def test_a_delete_of_another_block_is_named_where_it_hides_whether_the_file_is_ours(
    daemon: Daemon, fake: FakeNotion, sender: Any,  # noqa: F811
    fails: dict[str, Any] | None, state: str
) -> None:
    """The block of the file was not touched, and the words do not say that it was."""
    beside = block("paragraph", "beside")
    _put(fake, P1, [beside, block("paragraph", "left")])
    first = _sent(sender)
    _spelled_anew(fake, first["block_id"])
    if fails is not None:
        fake.fail(f"/blocks/{beside['id']}$", **fails)
    _on_the_page(daemon, "delete_blocks", beside["id"])
    fake.clear_failures()
    assert daemon.writes()[-1]["state"] == state

    answer, asked = _again(daemon, sender)

    assert (answer["code"], asked) == ("version_conflict", False), answer
    assert "or a later delete_blocks on the page hides whether it was" in answer["error"]


ONE_OF_EACH = pytest.mark.parametrize("name", ["notes.txt", "q3.pdf"], ids=["file", "pdf"])


@ONE_OF_EACH
def test_a_link_put_in_the_block_in_place_of_the_file_leaves_none_there(
    daemon: Daemon, fake: FakeNotion, sender: Any, name: str  # noqa: F811
) -> None:
    first, _ = _again(daemon, sender, name=name)
    shown = _edited(fake, first["block_id"])
    del shown["file"]
    shown.update(type="external", external={"url": "https://example.com/other"})

    second, asked = _again(daemon, sender, name=name)

    assert (second["created"], asked) == (True, True), second
    assert fake.block_ids(P1) == [first["block_id"], second["block_id"]]


def _cannot_be_told(daemon: Daemon, sender: Any, made: dict[str, Any], name: str) -> None:  # noqa: F811
    """The file sent again is refused before its bytes, in a dry run too: the block may show
    it or another. The way on the refusal names is one."""
    for dry_run in (True, False):
        answer, asked = _again(daemon, sender, name=name, dry_run=dry_run)
        assert (answer["ok"], answer["code"], asked) == (False, "version_conflict", False), answer
        assert f"write {made['write_id']}" in answer["error"] and made["block_id"] in answer["error"]
        assert "nothing was written" in answer["error"] and "under another name" in answer["error"]
        assert daemon.sent() == []
    assert _again(daemon, sender, name=f"again {name}")[0]["created"] is True


@ONE_OF_EACH
def test_another_file_a_person_put_in_the_block_is_not_taken_for_ours(
    daemon: Daemon, fake: FakeNotion, sender: Any, name: str  # noqa: F811
) -> None:
    first, _ = _again(daemon, sender, name=name)
    _replaced(fake, first["block_id"])

    _cannot_be_told(daemon, sender, first, name)


def test_another_file_of_the_same_name_a_person_put_in_the_block_is_not_taken_for_ours(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    first, _ = _again(daemon, sender, name="notes.txt")
    _replaced(fake, first["block_id"], name=None)

    _cannot_be_told(daemon, sender, first, "notes.txt")


def test_a_file_of_another_name_put_in_the_block_by_a_program_is_not_taken_for_ours(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """One of the same token: the last editor is the daemon's own user."""
    first, _ = _again(daemon, sender, name="notes.txt")
    _replaced(fake, first["block_id"], by=BOT_ID)

    _cannot_be_told(daemon, sender, first, "notes.txt")


@ONE_OF_EACH
@pytest.mark.parametrize("moved", [False, True])
def test_with_the_paths_of_links_spelled_anew_a_file_is_known_where_nobody_edited_its_block(
    daemon: Daemon, fake: FakeNotion, sender: Any, name: str, moved: bool  # noqa: F811
) -> None:
    first, _ = _again(daemon, sender, name=name)
    _spelled_anew(fake, first["block_id"])
    if moved:
        # As one a person put another file in: Notion says no more of a move.
        _edited(fake, first["block_id"])
        _cannot_be_told(daemon, sender, first, name)
    else:
        assert _again(daemon, sender, name=name) == ({**first, "created": False}, False)
        assert fake.block_ids(P1) == [first["block_id"]]


@ONE_OF_EACH
@pytest.mark.parametrize("editor", ["not given", None, {"object": "user"}],
                         ids=["not given", "null", "without an id"])
def test_a_block_whose_last_editor_is_not_told_is_not_taken_for_ours(
    daemon: Daemon, fake: FakeNotion, sender: Any, name: str, editor: Any  # noqa: F811
) -> None:
    first, _ = _again(daemon, sender, name=name)
    _spelled_anew(fake, first["block_id"])
    if editor == "not given":
        del _block(fake, first["block_id"])["last_edited_by"]
    else:
        _block(fake, first["block_id"])["last_edited_by"] = editor

    _cannot_be_told(daemon, sender, first, name)


def _no_link(daemon: Daemon, patch: pytest.MonkeyPatch) -> None:
    """Notion answers the request that puts a file on the page without the link of it."""
    append = daemon.client.append_block_children

    def without(*args: Any, **kwargs: Any) -> dict[str, Any]:
        answer = append(*args, **kwargs)
        for one in answer["results"]:
            one[one["type"]].pop("file")
        return answer

    patch.setattr(daemon.client, "append_block_children", without)


def test_a_file_put_there_with_no_link_in_the_answer_is_there(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    with monkeypatch.context() as patch:
        _no_link(daemon, patch)
        first = _sent(sender)
    assert first["created"] is True and daemon.writes()[0]["state"] == "done", first
    assert "path_hash" not in _kept(daemon.writes()[0])

    assert _again(daemon, sender) == ({**first, "created": False}, False)
    _edited(fake, first["block_id"])
    _cannot_be_told(daemon, sender, first, "q3.pdf")


def test_what_the_file_is_known_by_is_kept_and_not_told(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    first = _sent(sender)
    known = _path_of(fake, first["block_id"])
    assert _kept(daemon.writes()[0])["path_hash"] == known

    again, _ = _again(daemon, sender)
    dry, _ = _again(daemon, sender, dry_run=True)

    assert dry["block_id"] == first["block_id"] and dry["created"] is False
    for answer in (first, again, dry):
        assert known not in json.dumps(answer) and "path_hash" not in answer


def test_a_block_that_cannot_be_read_now_stops_the_call(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    first = _sent(sender)
    fake.fail(f"/blocks/{first['block_id']}$", 503, times=99)

    answer, asked = _again(daemon, sender)

    assert (answer["code"], asked) == ("notion_error", False), answer
    assert f"write {first['write_id']}" in answer["error"]
    assert "nothing was written" in answer["error"]
    fake.clear_failures()
    # The call that failed hides the one that put the file there from no later one.
    assert _again(daemon, sender) == ({**first, "created": False}, False)


def test_a_write_past_the_keep_of_the_journal_is_known_by_its_block(
    daemon: Daemon, sender: Any  # noqa: F811
) -> None:
    first = _sent(sender)
    assert trim_past_keep(daemon.conn, "2100-01-01T00:00:00.000Z",
                          "2100-01-01T00:00:00.000Z") == 1

    assert _again(daemon, sender) == ({**first, "created": False}, False)


def _put_and_not_kept(daemon: Daemon, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
                      **changed: Any) -> dict[str, Any]:
    """The row of a call whose file came to the page, and whose journal could not be told:
    past the keep of the journal since."""
    def locked(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(attach, "then_queued", locked)
        assert _again(daemon, sender, **changed)[0]["code"] == "outcome_unknown"
    assert trim_past_keep(daemon.conn, "2100-01-01T00:00:00.000Z",
                          "2100-01-01T00:00:00.000Z") == 1
    row = daemon.writes()[-1]
    assert row["state"] == "failed"
    return row


def test_a_file_put_there_and_not_kept_is_found_past_the_keep_of_the_journal(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    row = _put_and_not_kept(daemon, sender, monkeypatch)

    answer, asked = _again(daemon, sender)

    assert (answer["created"], answer["write_id"], asked) == (False, row["id"], False), answer
    assert fake.block_ids(P1) == [answer["block_id"]]


@pytest.mark.parametrize("landed", [True, False])
def test_a_file_taken_up_past_the_keep_of_the_journal_can_be_reverted(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    landed: bool
) -> None:
    """The call that ends the write is a new one: the days of the journal go on from it."""
    if not landed:
        fake.fail("/children$", applied=False, **LOST)
    row = _put_and_not_kept(daemon, sender, monkeypatch)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET created_at = '2020-01-01T00:00:00.000Z'")
    answer, _ = _again(daemon, sender)
    assert (answer["created"], answer["write_id"]) == (not landed, row["id"]), answer
    trim_past_keep(daemon.conn, "2021-01-01T00:00:00.000Z", db.utc_now())

    undone = daemon.revert(row["id"], profile="sender")

    assert undone["ok"] is True, undone
    assert fake.block_ids(P1) == []


def test_the_name_of_another_file_is_known_past_the_keep_of_the_journal(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """A write left without an outcome whose file is of another kind made no block of this."""
    _put_and_not_kept(daemon, sender, monkeypatch, name="other.txt")
    _lost(daemon, fake, sender)

    answer, _ = _again(daemon, sender)

    assert answer.get("created") is False and answer["block_id"] == fake.block_ids(P1)[-1], answer


# -- where a call broke off ------------------------------------------------------------


def _leaves(daemon: Daemon, sender: Any) -> None:  # noqa: F811
    one = sender()
    assert one.heard() == write_protocol.GO
    one.send(PDF[:9])
    one.leave()
    _until(daemon.writes, "the row of the call cut off")


def _body_busy(daemon: Daemon, sender: Any) -> dict[str, Any]:  # noqa: F811
    daemon.service._write_wait_s = 0.05
    assert daemon.client.body_turn.acquire(0, holder="append_body")
    try:
        return _again(daemon, sender)[0]
    finally:
        daemon.client.body_turn.release()


@pytest.mark.parametrize(("path", "applied", "code"), [
    ("/file_uploads$", True, "notion_error"), ("/file_uploads$", False, "notion_error"),
    ("/send$", False, "notion_error"), ("/send$", True, None), ("/children$", True, None),
], ids=["create", "create not made", "send not made", "send", "put"])
def test_a_lost_answer_and_a_repeat_leave_one_block(
    daemon: Daemon, fake: FakeNotion, folder: Path,  # noqa: F811
    path: str, applied: bool, code: str | None
) -> None:
    """`code` None: the call itself found that its request had been carried out."""
    fake.fail(path, 503, times=1, applied=applied, method="PATCH" if "child" in path else "POST")

    first = _attach(daemon, folder / "q3.pdf")
    second = _payload(_attach(daemon, folder / "q3.pdf"))

    if code is None:
        assert _payload(first)["created"] is True
        assert second == {**_payload(first), "created": False}
    else:
        said = _refusal(first)
        assert said.startswith(f"{code}: ") and "nothing was put on the page" in said
        assert second["created"] is True
    assert fake.block_ids(P1) == [second["block_id"]]
    assert daemon.writes()[-1]["state"] == "done"


def test_a_call_cut_off_before_its_bytes_came_and_a_repeat_leave_one_block(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _leaves(daemon, sender)

    answer, asked = _again(daemon, sender)

    assert answer["created"] is True and asked
    assert fake.block_ids(P1) == [answer["block_id"]]


def test_a_file_uploaded_and_not_put_is_uploaded_anew(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    assert _body_busy(daemon, sender)["code"] == "busy"

    answer, asked = _again(daemon, sender)

    assert answer["created"] is True and asked and _uploads(daemon) == ALL_SENT
    assert fake.block_ids(P1) == [answer["block_id"]]


def test_bytes_that_did_not_come_whole_are_not_put_on_the_page(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    fake.fail("/send$", 503, times=1, applied=False)

    answer = _sent(sender)

    assert "the upload of the file was lost" in answer["error"]
    assert _uploads(daemon) == ALL_SENT[:2] and _gets(daemon)[-1] == "upload"


def test_a_put_that_landed_is_found_by_the_repeat(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender)

    answer, asked = _again(daemon, sender)

    [block_id] = fake.block_ids(P1)
    assert (answer, asked) == ({"ok": True, "write_id": row["id"], "created": False,
                                "block_id": block_id}, False)
    assert _gets(daemon) == ["page", "upload", "me", "children"] and daemon.sent() == []
    [done] = daemon.writes()
    assert (done["state"], done["reason"]) == ("done", None)
    assert _kept(done) == {**_kept(row), "block_id": block_id, "path_hash": _path_of(fake, block_id)}
    assert _again(daemon, sender) == (answer, False)
    assert _gets(daemon) == ["page", "block"]


def test_a_put_that_did_not_land_is_made_again_with_the_same_upload(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender, landed=False)
    assert fake.block_ids(P1) == []

    answer, asked = _again(daemon, sender)

    [block_id] = fake.block_ids(P1)
    assert (answer, asked) == ({"ok": True, "write_id": row["id"], "created": True,
                                "block_id": block_id}, False)
    assert _uploads(daemon) == [PUT]
    # The page and the upload are looked at again right before the file is put there, the page last.
    assert _gets(daemon) == ["page", "upload", "page", "upload", "page"]
    [done] = daemon.writes()
    assert done["state"] == "done" and _kept(done)["upload_id"] == _kept(row)["upload_id"]
    assert _again(daemon, sender) == ({**answer, "created": False}, False)


def test_a_page_moved_out_while_the_upload_of_a_put_made_again_is_asked_about_gets_no_file(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _lost(daemon, fake, sender, landed=False)
    asked: list[str] = []

    def hook() -> None:
        asked.append(fake.requests[-1][1])
        if sum("/file_uploads/" in path for path in asked) == 2:
            fake.set_parent(P1, {"type": "data_source_id", "data_source_id": DS_OTHER})

    fake.slow("GET", hook)

    answer, _ = _again(daemon, sender)

    # The put that lost its answer may land yet: the call can say no more than that.
    assert answer["ok"] is False, answer
    assert daemon.sent() == [] and fake.block_ids(P1) == []


def test_a_put_made_again_is_a_request_of_its_own_time(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Its answer lost too, the row says when that one was: what another call holds a block
    to, that this request may have made."""
    row = _lost(daemon, fake, sender, landed=False)
    long_ago = "2020-01-01T00:00:00.000Z"
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET created_at = ?, finished_at = ?",
                            (long_ago, long_ago))
    seen: list[dict[str, Any]] = []
    fake.slow("PATCH", lambda: seen.extend(daemon.writes()))
    fake.fail("/children$", applied=False, **LOST)

    answer, _ = _again(daemon, sender)

    [on_its_way], [after] = seen, daemon.writes()
    assert (answer["code"], after["id"], after["state"]) == ("outcome_unknown", row["id"],
                                                            "unknown")
    assert (on_its_way["state"], on_its_way["reason"]) == ("pending", None)
    assert after["finished_at"] > row["finished_at"]


def test_the_plan_does_not_stop_a_file_uploaded_already(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _lost(daemon, fake, sender, landed=False)
    daemon.service._attachments._plan_max, fake.upload_limit = None, 1

    answer, _ = _again(daemon, sender)

    assert answer["created"] is True and _uploads(daemon) == [PUT]


def test_a_put_that_had_not_landed_yet_is_not_said_to_have_failed(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Notion has not put the file there when the call looks, and may still: what the
    repeat asks about is the same upload."""
    fake.fail("/children$", applied=False, **LOST)

    answer = _sent(sender)

    assert answer["code"] == "outcome_unknown" and "may have landed" in answer["error"]
    [row] = daemon.writes()
    _lands(daemon, row)
    again, asked = _again(daemon, sender)
    assert (again["created"], again["write_id"], asked) == (False, row["id"], False)
    assert len(fake.block_ids(P1)) == 1


@pytest.mark.parametrize("said", [
    {}, {"results": None}, {"results": []}, {"results": [7]}, {"results": [{"id": None}]}, [],
])
def test_an_answer_that_names_no_block_and_a_repeat_leave_one_block(
    daemon: Daemon, fake: FakeNotion, sender: Any, said: Any  # noqa: F811
) -> None:
    fake.fail("/children$", 200, times=1, applied=True, raw=json.dumps(said).encode(),
              method="PATCH")

    first = _sent(sender)

    assert first["ok"] is True and first["created"] is True, first
    assert fake.block_ids(P1) == [first["block_id"]]
    assert _again(daemon, sender) == ({**first, "created": False}, False)


def test_an_upload_past_its_hour_is_begun_anew(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender, landed=False)
    fake.date = lambda: datetime.now(UTC) + timedelta(hours=2)

    answer, asked = _again(daemon, sender)

    assert answer["created"] is True and asked and answer["write_id"] != row["id"]
    assert _uploads(daemon) == ALL_SENT
    assert fake.block_ids(P1) == [answer["block_id"]]
    # Nothing can come of the first one any more, and its row says so.
    before, after = daemon.writes()
    assert (before["state"], before["reason"], after["state"]) == ("failed", "not_landed", "done")


def test_an_upload_past_its_hour_and_not_said_to_have_expired_yet_is_begun_anew(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _lost(daemon, fake, sender, landed=False)
    fake.fail("/file_uploads/[^/]+$", 200, times=1, method="GET", raw=json.dumps(
        {"status": "uploaded", "expiry_time": "2020-01-01T00:00:00.000Z"}).encode())

    answer, asked = _again(daemon, sender)

    assert answer["created"] is True and asked and _uploads(daemon) == ALL_SENT


def test_the_hour_of_an_upload_is_told_by_this_machine_where_notion_gives_no_time(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _lost(daemon, fake, sender, landed=False)
    fake.date = lambda: "no date"
    now = db.now_utc
    monkeypatch.setattr(db, "now_utc", lambda: now() + timedelta(hours=2))

    answer, asked = _again(daemon, sender)

    assert (answer.get("created"), asked) == (True, True), answer
    assert [row["state"] for row in daemon.writes()] == ["failed", "done"]


def test_the_hour_of_an_upload_is_told_by_the_clock_of_notion(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The clock of this machine two hours ahead ends no upload: its request may still land,
    and a second one would put the file there twice."""
    row = _lost(daemon, fake, sender, landed=False)
    now = db.now_utc
    monkeypatch.setattr(db, "now_utc", lambda: now() + timedelta(hours=2))

    answer, asked = _again(daemon, sender)

    assert (answer["ok"], answer["write_id"], asked) == (True, row["id"], False), answer
    assert _uploads(daemon) == [PUT]


def test_a_block_of_another_kind_is_not_taken_for_the_file_of_a_lost_answer(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Whatever Notion leaves under the old key of a block that changed its kind."""
    row = _lost(daemon, fake, sender)
    _block(fake, fake.block_ids(P1)[0])["type"] = "bookmark"

    answer, asked = _again(daemon, sender)

    assert (answer.get("code"), asked) == ("outcome_unknown", False), answer
    assert daemon.writes() == [{**row, "finished_at": daemon.writes()[0]["finished_at"]}]


SINCE = {"created_time": "2020-01-01T00:00:00.000Z"}


@pytest.mark.parametrize("answered", [
    {"status": "uploaded", **SINCE}, {"status": "uploaded", "expiry_time": 7, **SINCE},
    {"status": "pending", "expiry_time": None, **SINCE}, {"expiry_time": None, **SINCE}, {},
    {"status": "uploaded", "expiry_time": None},
])
def test_an_upload_not_told_of_as_it_should_be_settles_nothing(
    daemon: Daemon, fake: FakeNotion, sender: Any, answered: dict[str, Any]  # noqa: F811
) -> None:
    """The last of them says it is attached, and not since when to look for it."""
    row = _lost(daemon, fake, sender)
    fake.fail("/file_uploads/[^/]+$", 200, times=1, method="GET",
              raw=json.dumps(answered).encode())

    answer, asked = _again(daemon, sender)

    assert (answer["code"], answer["write_id"], asked) == ("outcome_unknown", row["id"], False)
    assert daemon.sent() == [] and len(fake.block_ids(P1)) == 1
    assert _again(daemon, sender)[0]["created"] is False


def test_a_repeat_that_put_the_file_there_is_not_said_to_have_written_nothing(
    daemon: Daemon, fake: FakeNotion, folder: Path, sender: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The upload of the call before is put on the page with no byte asked for, and the
    answer to this one never comes to the server."""
    _lost(daemon, fake, sender, landed=False)
    assert fake.block_ids(P1) == []
    whole = write_protocol.json_line

    def cut_off(message: dict[str, Any]) -> bytes:
        if "ok" in message:
            raise OSError("the connection is gone")
        return whole(message)

    monkeypatch.setattr(write_socket, "json_line", cut_off)

    said = _refusal(_attach(daemon, folder / "q3.pdf"))

    assert len(fake.block_ids(P1)) == 1 and daemon.writes()[-1]["state"] == "done"
    assert said.startswith("outcome_unknown: ") and "see `list_writes`" in said, said
    assert "nothing was" not in said, said


# -- a daemon stopped in the middle --------------------------------------------------------


@pytest.fixture
def stopped_at(
    daemon: Daemon, fake: FakeNotion, short_dir: Path
) -> Iterator[Callable[[str | None], Callable[[], Daemon]]]:
    """`stopped_at(method)`: the daemon dies as Notion gets the last request of `method`,
    or, with None, now: what it gives starts another over the database as it stood on the
    disk then."""
    started: list[Daemon] = []
    root = short_dir / "again"
    root.mkdir()

    def at(method: str | None) -> Callable[[], Daemon]:
        def copied() -> None:
            (root / "t.db").unlink(missing_ok=True)
            live, copy = sqlite3.connect(short_dir / "t.db"), sqlite3.connect(root / "t.db")
            live.backup(copy)
            live.close()
            copy.close()

        def start() -> Daemon:
            fake._slow.clear()
            started.append(Daemon(root, fake))
            started[-1].profiles_path.write_text(daemon.profiles_path.read_text())
            return started[-1]

        if method is None:
            copied()
        else:
            fake.slow(method, copied)
        return start

    yield at
    for one in started:
        one.close()


@pytest.mark.parametrize("landed", [True, False])
def test_a_daemon_stopped_as_it_put_the_file_there_and_a_repeat_leave_one_block(
    daemon: Daemon, fake: FakeNotion, folder: Path, sender: Any,  # noqa: F811
    stopped_at: Any, landed: bool
) -> None:
    start = stopped_at("PATCH")
    _lost(daemon, fake, sender, landed=landed)
    after = start()
    [row] = after.writes()
    assert (row["state"], row["reason"]) == ("unknown", "daemon_stopped")

    answer = _payload(_attach(after, folder / "q3.pdf"))

    assert (answer["created"], answer["write_id"]) == (not landed, row["id"])
    assert fake.block_ids(P1) == [answer["block_id"]]
    assert _uploads(after) == ([] if landed else [PUT])


def test_a_daemon_stopped_before_it_put_the_file_there_begins_anew(
    daemon: Daemon, fake: FakeNotion, folder: Path, sender: Any,  # noqa: F811
    stopped_at: Any
) -> None:
    start = stopped_at("POST")
    fake.fail("/send$", 400, times=1)  # nothing more came of the call that died there
    _sent(sender)
    after = start()
    [row] = after.writes()
    assert row["state"] == "unknown" and _kept(row)["unsent"] is True

    answer = _payload(_attach(after, folder / "q3.pdf"))

    assert answer["created"] is True and _uploads(after) == ALL_SENT
    assert fake.block_ids(P1) == [answer["block_id"]]


@pytest.mark.parametrize("stopped", [False, True], ids=["busy", "stopped"])
def test_a_file_that_waited_for_the_write_of_a_body_was_put_nowhere_and_begins_anew(
    daemon: Daemon, fake: FakeNotion, folder: Path, sender: Any,  # noqa: F811
    stopped_at: Any, monkeypatch: pytest.MonkeyPatch, stopped: bool
) -> None:
    """The file is uploaded and its turn does not come, or the daemon dies in that wait."""
    starts: list[Callable[[], Daemon]] = []

    def waited(_timeout: float, **_holder: str) -> bool:
        starts.append(stopped_at(None))
        return False

    with monkeypatch.context() as patch:
        patch.setattr(daemon.client.body_turn, "acquire", waited)
        assert _sent(sender)["code"] == "busy"
    after = starts[0]() if stopped else daemon
    [row] = after.writes()
    assert row["state"] == ("unknown" if stopped else "failed") and _kept(row)["unsent"] is True
    assert "upload_id" not in _kept(row)
    after.mark = len(fake.requests)

    answer = _payload(_attach(after, folder / "q3.pdf"))

    assert answer["created"] is True and _uploads(after) == ALL_SENT
    assert fake.block_ids(P1) == [answer["block_id"]]


def test_a_file_left_with_no_time_to_be_put_there_was_put_nowhere_and_begins_anew(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The file is uploaded, and the read of the page after it takes the rest of the call."""
    with monkeypatch.context() as patch:
        fake.slow("POST", lambda: fake.slow(
            "GET", lambda: patch.setattr(write_protocol, "ANSWER_TIMEOUT_S", 0)))
        assert _sent(sender)["code"] == "busy"
        fake._slow.clear()
    assert _uploads(daemon) == ALL_SENT[:-1], daemon.sent()
    [row] = daemon.writes()
    assert row["state"] == "failed" and _kept(row).get("unsent") is True, row
    assert "upload_id" not in _kept(row)

    answer, asked = _again(daemon, sender)

    assert answer["created"] is True and asked and answer["write_id"] != row["id"]
    assert fake.block_ids(P1) == [answer["block_id"]]


# -- a repeat that comes to nothing itself ---------------------------------------------------


def test_a_repeat_refused_on_its_way_hides_the_write_before_it_from_no_later_one(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The last row of the file is the one refused, and nothing of it went: what decides is
    the one before, whose file came to the page late."""
    row = _lost(daemon, fake, sender, landed=False)
    busy = _body_busy(daemon, sender)
    assert busy["code"] == "busy" and busy["write_id"] != row["id"]
    assert daemon.writes()[0] == row
    _lands(daemon, row)

    answer, asked = _again(daemon, sender)

    assert (answer["created"], answer["write_id"], asked) == (False, row["id"], False)
    assert len(fake.block_ids(P1)) == 1


@pytest.mark.parametrize("fails", [
    {"status": 400}, {"status": 429, "retry_after": "1"}, {"status": 503},
])
def test_a_put_made_again_that_fails_leaves_the_write_as_unknown_as_it_was(
    daemon: Daemon, fake: FakeNotion, sender: Any, fails: dict[str, Any]  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender, landed=False)
    fake.fail("/children$", times=99, method="PATCH", **fails)

    answer, _ = _again(daemon, sender)

    assert (answer["code"], answer["write_id"]) == ("outcome_unknown", row["id"]), answer
    assert [r["state"] for r in daemon.writes()] == ["unknown"]
    fake.clear_failures()
    assert _again(daemon, sender)[0]["created"] is True
    assert len(fake.block_ids(P1)) == 1


def test_a_put_refused_because_the_first_one_landed_answers_the_file(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The first request comes to the page once Notion was asked of the upload for the last
    time: that of this call is refused, and the file is there."""
    row = _lost(daemon, fake, sender, landed=False)
    fake.fail("/children$", 400, times=1, method="PATCH", then=lambda: _lands(daemon, row))

    answer, asked = _again(daemon, sender)

    [block_id] = fake.block_ids(P1)
    assert answer == {"ok": True, "write_id": row["id"], "created": False, "block_id": block_id}
    [done] = daemon.writes()
    assert (done["state"], done["reason"], asked) == ("done", None, False)
    assert _again(daemon, sender) == (answer, False)


def test_a_bug_of_ours_before_the_file_is_put_again_leaves_the_write_without_an_outcome(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """No request of this call went, and the first one may still land: the file is looked
    for by the next call, not uploaded anew."""
    row = _lost(daemon, fake, sender, landed=False)

    def breaks(*_args: Any) -> Any:
        raise RuntimeError("a bug")

    with monkeypatch.context() as patch:
        patch.setattr(daemon.client, "append_block_children", breaks)
        answer, _ = _again(daemon, sender)

    assert (answer["code"], answer["write_id"]) == ("outcome_unknown", row["id"]), answer
    assert "may have landed" in answer["error"] and "nothing was" not in answer["error"]
    _lands(daemon, row)
    again, asked = _again(daemon, sender)
    assert (again["created"], again["write_id"], asked) == (False, row["id"], False)
    assert len(fake.block_ids(P1)) == 1


def test_a_row_past_its_hour_ended_and_no_other_opened_wrote_nothing(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The first write is known to have made nothing by then: the answer says so."""
    _lost(daemon, fake, sender, landed=False)
    _two_hours_on(fake)

    def breaks(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("a bug")

    with monkeypatch.context() as patch:
        patch.setattr(Journal, "open_unsent", breaks)
        answer, asked = _again(daemon, sender)

    assert asked and answer["code"] == "internal_error", answer
    assert "nothing was written by this call" in answer["error"] and daemon.sent() == []


def test_a_name_is_told_from_another_as_notion_keeps_it(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Two names Notion shows as one, both answers lost, and one block left of the two."""
    other = _lost(daemon, fake, sender, name=" notes.txt")
    _lost(daemon, fake, sender, name="notes.txt")
    fake._trash_block(fake.block_ids(P1)[1])

    answer, _ = _again(daemon, sender, name="notes.txt")

    assert answer["code"] == "outcome_unknown" and f"write {other['id']}" in answer["error"]


@pytest.mark.parametrize("left", [3, 3.9], ids=["to ask of the upload", "to read the page"])
def test_with_no_time_left_the_file_put_again_is_not(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    left: float
) -> None:
    """There is time to put it on the page, and none to ask Notion of the upload before, or to
    read the page once more after that."""
    row = _lost(daemon, fake, sender, landed=False)
    with monkeypatch.context() as patch:
        patch.setattr(write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S + left)
        answer, _ = _again(daemon, sender)

    assert answer["code"] == "busy" and "nothing was put on the page by this call" in \
        answer["error"]
    assert daemon.sent() == [] and daemon.writes()[0] == row
    assert _again(daemon, sender)[0]["created"] is True


@pytest.mark.parametrize("left", [2, 3], ids=["for the put", "for the page before it"])
@pytest.mark.parametrize("after_a_429", [False, True])
def test_a_look_at_the_upload_that_took_the_time_left_puts_no_file_there(
    daemon: Daemon, fake: FakeNotion, sender: Any, folder: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch, after_a_429: bool, left: float
) -> None:
    """Notion says that the upload waits still, and less of the wait for the answer is left
    than putting it on the page takes, or than that and the page read once more before it."""
    row = _lost(daemon, fake, sender, landed=False)
    asked: list[str] = []
    ask = daemon.client.get_file_upload

    def slow(upload_id: str) -> dict[str, Any]:
        asked.append(upload_id)
        if len(asked) == (3 if after_a_429 else 2):  # the look right before the request
            patch.setattr(write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S + left)
        return ask(upload_id)

    if after_a_429:
        fake.fail("/children$", 429, times=1, retry_after="1", method="PATCH")
    with monkeypatch.context() as patch:
        patch.setattr(daemon.client, "get_file_upload", slow)
        daemon.mark = len(fake.requests)
        said = _refusal(_attach(daemon, folder / "q3.pdf"))

    assert said.startswith("outcome_unknown: " if after_a_429 else "busy: "), said
    assert "nothing was put on the page by this call" in said and "the call has taken" in said
    assert len(daemon.sent()) == after_a_429 and fake.block_ids(P1) == []
    first = daemon.writes()[0]
    assert {**first, "reason": None, "finished_at": None} == {
        **row, "reason": None, "finished_at": None}
    assert _again(daemon, sender)[0]["created"] is True and len(fake.block_ids(P1)) == 1


def test_a_bug_of_ours_before_the_turn_of_the_file_put_again_speaks_of_its_own_call_alone(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The request of the first call may have come to the page meanwhile."""
    row = _lost(daemon, fake, sender, landed=False)

    def breaks() -> None:
        raise KeyError("a bug")

    with monkeypatch.context() as patch:
        patch.setattr(daemon.client, "look_if_paused", breaks)
        answer, _ = _again(daemon, sender)

    assert answer["code"] == "internal_error" and daemon.sent() == [], answer
    assert "nothing was written by this call" in answer["error"]
    assert daemon.writes()[0] == row


def test_the_wait_for_the_turn_leaves_the_time_to_ask_of_the_upload_again(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _lost(daemon, fake, sender, landed=False)
    waits: list[float] = []

    def turn(timeout: float, **_holder: str) -> bool:
        waits.append(timeout)
        return False

    monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S + 10)
    monkeypatch.setattr(daemon.client.body_turn, "acquire", turn)

    assert _again(daemon, sender)[0]["code"] == "busy"
    assert 0 < waits[0] <= 10 - write_protocol.call_seconds(gets=3, patches=1)


def test_with_no_time_left_the_page_is_not_looked_through(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender)
    with monkeypatch.context() as patch:
        patch.setattr(write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S + 0.5)
        answer, _ = _again(daemon, sender)

    assert (answer["code"], answer["write_id"]) == ("outcome_unknown", row["id"])
    assert _gets(daemon) == ["page"]
    assert _again(daemon, sender)[0]["created"] is False


def _not_told(fake: FakeNotion) -> None:
    fake.fail("/file_uploads/[^/]+$", 503, times=99, method="GET")


def _two_hours_on(fake: FakeNotion) -> None:
    fake.date = lambda: datetime.now(UTC) + timedelta(hours=2)


@pytest.fixture(params=["while it waits for its turn", "in the pause after a 429"])
def meanwhile(
    daemon: Daemon, fake: FakeNotion, sender: Any, request: Any  # noqa: F811
) -> Callable[[Callable[[], None]], dict[str, Any]]:
    """`meanwhile(happens)`: the call made again, and what happens after it asked Notion of
    the upload and before its own request to the page is taken. Its answer; every turn is
    free after it."""
    def run(happens: Callable[[], None]) -> dict[str, Any]:
        turn = daemon.client.body_turn
        if request.param.startswith("in"):
            fake.fail("/children$", 429, times=1, retry_after="1", method="PATCH", then=happens)
            answer, asked = _again(daemon, sender)
        else:
            with ThreadPoolExecutor(1) as pool:
                assert turn.acquire(0, holder="append_body")
                call = pool.submit(_again, daemon, sender)
                _until(lambda: writes_waiting(turn), "the file waiting for the turn of bodies")
                happens()
                turn.release()
                answer, asked = call.result(30)
        assert not asked and turn.acquire(0)
        turn.release()
        return answer

    return run


def test_a_put_that_lands_while_the_repeat_is_on_its_way_is_not_made_twice(
    daemon: Daemon, fake: FakeNotion, sender: Any, meanwhile: Any  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender, landed=False)

    answer = meanwhile(lambda: _lands(daemon, row))

    [block_id] = fake.block_ids(P1)
    assert answer == {"ok": True, "write_id": row["id"], "created": False, "block_id": block_id}
    [done] = daemon.writes()
    assert (done["state"], done["reason"]) == ("done", None)
    assert _again(daemon, sender) == (answer, False)


def test_an_upload_not_told_of_right_before_it_is_put_again_is_not_put(
    daemon: Daemon, fake: FakeNotion, sender: Any, meanwhile: Any  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender, landed=False)

    answer = meanwhile(lambda: _not_told(fake))

    assert (answer["code"], answer["write_id"]) == ("outcome_unknown", row["id"]), answer
    [after] = daemon.writes()
    # No request of this call was taken: the first one is as lost as it was, and since then.
    assert {**after, "reason": None} == {**row, "reason": None} and fake.block_ids(P1) == []
    fake.clear_failures()
    assert _again(daemon, sender)[0]["created"] is True
    assert len(fake.block_ids(P1)) == 1


@pytest.mark.parametrize("fails", ["503", "429", "stopped", "no time"])
def test_a_look_right_before_the_file_is_put_again_that_fails_says_nothing_was_put(
    daemon: Daemon, fake: FakeNotion, sender: Any, meanwhile: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    row = _lost(daemon, fake, sender, landed=False)

    def stopped(_id: str) -> Any:
        raise Stopped

    with monkeypatch.context() as patch:
        def happens() -> None:
            if fails == "stopped":
                patch.setattr(daemon.client, "get_file_upload", stopped)
            elif fails == "no time":  # there was some to begin the look, and it is gone
                one_read = write_protocol.call_seconds(gets=1)
                patch.setattr(write_protocol, "past_answer",
                              lambda _spent, left, _slowed: left == one_read)
            else:
                fake.fail("/file_uploads/[^/]+$", int(fails), times=99, method="GET",
                          retry_after="1" if fails == "429" else None)
        answer = meanwhile(happens)

    assert (answer["code"], answer["write_id"]) == ("outcome_unknown", row["id"]), answer
    assert "nothing was put on the page by this call" in answer["error"], answer
    [after] = daemon.writes()
    assert {**after, "reason": None} == {**row, "reason": None} and fake.block_ids(P1) == []


def test_an_upload_that_runs_out_before_it_is_put_again_is_not_put_and_the_next_call_begins_anew(
    daemon: Daemon, fake: FakeNotion, sender: Any, meanwhile: Any  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender, landed=False)

    answer = meanwhile(lambda: _two_hours_on(fake))

    # The first request made nothing and can make nothing any more: that alone is said.
    assert answer["code"] == "busy" and "expired" in answer["error"], answer
    assert "call again" in answer["error"] and "may have landed" not in answer["error"]
    assert fake.block_ids(P1) == []
    first = daemon.writes()[0]
    assert (first["id"], first["state"], first["reason"]) == (row["id"], "failed", "not_landed")
    again, asked = _again(daemon, sender)
    assert (again["created"], asked) == (True, True) and again["write_id"] != row["id"]
    assert fake.block_ids(P1) == [again["block_id"]]


def test_a_page_moved_since_gets_no_file_again(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender, landed=False)
    fake.fail("/file_uploads/[^/]+$", 200, times=1, method="GET",
              raw=json.dumps({"status": "uploaded",
                              "expiry_time": "2100-01-01T00:00:00.000Z"}).encode(),
              then=lambda: fake.page(P1).update(
                  parent={"type": "data_source_id", "data_source_id": DS_OTHER}))

    answer, _ = _again(daemon, sender)

    assert answer["ok"] is False and "nothing was put on the page" in answer["error"]
    assert daemon.sent() == [] and daemon.writes()[0] == row


@pytest.mark.parametrize(("take", "code", "why"), TAKEN)
def test_a_right_taken_back_before_the_file_is_put_again_stops_it(
    daemon: Daemon, fake: FakeNotion, folder: Path, sender: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch, take: Callable[..., None], code: str, why: str
) -> None:
    row = _lost(daemon, fake, sender, landed=False)
    bodies = daemon.client.body_turn
    with ThreadPoolExecutor(1) as pool, monkeypatch.context() as patch:
        assert bodies.acquire(0, holder="append_body")
        call = pool.submit(_again, daemon, sender)
        _until(lambda: writes_waiting(bodies), "the file waiting for the turn of bodies")
        take(daemon, folder, patch)
        bodies.release()
        answer, asked = call.result(30)
        refused_by = daemon.service._profiles.load().sha

    assert (answer["code"], asked) == (code, False) and why in answer["error"], answer
    assert "nothing was put on the page by this call" in answer["error"]
    assert daemon.sent() == [] and fake.block_ids(P1) == []
    # The write whose answer was lost is as unknown as it was; the refusal has its own row.
    before, refused = daemon.writes()
    assert before == row and answer["write_id"] == refused["id"]
    assert (refused["reason"], refused["profiles_sha"]) == (code, refused_by)
    daemon.profiles_path.write_text(PROFILES + _sender(folder))
    again, _ = _again(daemon, sender)
    assert (again["created"], again["write_id"]) == (True, row["id"])


@pytest.mark.parametrize(("take", "code", "why"), TAKEN_OR_FOLDER)
def test_a_right_taken_back_while_notion_asks_the_repeat_to_wait_stops_it(
    daemon: Daemon, fake: FakeNotion, folder: Path, sender: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch, take: Callable[..., None], code: str, why: str
) -> None:
    row = _lost(daemon, fake, sender, landed=False, folder=str(folder))
    with monkeypatch.context() as patch:
        fake.fail("/children$", 429, times=1, retry_after="1", method="PATCH",
                  then=lambda: take(daemon, folder, patch))
        answer, asked = _again(daemon, sender, folder=str(folder))

    # The request of the first call may land yet.
    assert (answer["code"], answer["write_id"], asked) == ("outcome_unknown", row["id"], False)
    assert why in answer["error"], answer
    assert "nothing was put on the page by this call" in answer["error"]
    assert _uploads(daemon) == [PUT] and fake.block_ids(P1) == []
    # The write is of the call that may have put the file there, let by the file of then.
    [now] = daemon.writes()
    assert (now["state"], now["profiles_sha"]) == ("unknown", row["profiles_sha"])


# -- whose block it is -------------------------------------------------------------------


def test_the_file_is_found_past_the_first_hundred_blocks(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", f"line {n}") for n in range(150)])
    _lost(daemon, fake, sender)

    answer, _ = _again(daemon, sender)

    assert answer["created"] is False and answer["block_id"] == fake.block_ids(P1)[-1]
    assert _gets(daemon) == ["page", "upload", "me", "children", "children"]


def test_a_file_sent_with_its_name_is_told_from_another_past_the_keep_of_the_journal(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    rows = [_put_and_not_kept(daemon, sender, monkeypatch, name=name)
            for name in ("a_b.txt", "a b.txt")]

    answer, _ = _again(daemon, sender, name="a_b.txt")

    assert (answer["ok"], answer["write_id"]) == (True, rows[0]["id"]), answer
    assert answer["block_id"] == fake.block_ids(P1)[0]


def test_two_blocks_that_could_be_the_file_are_not_chosen_between(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender)
    other = _others(daemon)
    both = fake.block_ids(P1)

    answer, asked = _again(daemon, sender)

    assert (answer["code"], answer["write_id"], asked) == ("outcome_unknown", row["id"], False)
    assert all(one in answer["error"] for one in both) and other in both
    assert "another name" in answer["error"]
    assert fake.block_ids(P1) == both and daemon.writes()[-1]["state"] == "unknown"


def test_a_file_block_is_told_by_its_name_too(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _others(daemon, "before.txt", "file")
    _lost(daemon, fake, sender, name="notes.txt")
    _others(daemon, "after.txt", "file")

    answer, _ = _again(daemon, sender, name="notes.txt")

    assert answer["created"] is False
    assert _block(fake, answer["block_id"])["file"]["name"] == "notes.txt"


# Names Notion changes in an upload: a blank and U+00A0 to `_`, an emoji and a `#` gone.
CHANGED = ["r\u00e9sum\u00e9 \U0001f4c4.txt", "my\u00a0notes.txt", "a #1.txt", "no\u200btes.txt"]


@pytest.mark.parametrize("said", CHANGED, ids=ascii)
def test_a_file_whose_name_notion_changes_in_an_upload_is_found_after_a_lost_answer(
    daemon: Daemon, fake: FakeNotion, sender: Any, said: str  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender, name=said)

    answer, asked = _again(daemon, sender, name=said)

    assert (answer.get("created"), answer["write_id"], asked) == (False, row["id"], False), answer
    (block_id,) = fake.block_ids(P1)
    # The block has the name the file has here, but for what Notion leaves out of any text.
    assert _block(fake, block_id)["file"]["name"] == said.replace("\u200b", "")


@pytest.mark.parametrize(("name", "shown"), [
    ("a b.pdf", None), ("n n" * 32 + ".txt", "n n" * 32 + ".txt"),
    ("n n" * 32 + "n.txt", "n_n" * 32 + "n.txt"),
    ("a b" + "\U0001f4c4" * 46 + "n.txt", "a b" + "\U0001f4c4" * 46 + "n.txt"),
    ("a b" + "\U0001f4c4" * 47 + ".txt", "a_b.txt"),
], ids=["another kind of block", "100 signs", "101 signs", "100 with emoji", "101 with emoji"])
def test_a_name_goes_with_a_file_block_alone_and_is_of_100_signs_at_most(
    daemon: Daemon, fake: FakeNotion, sender: Any,  # noqa: F811
    name: str, shown: str | None
) -> None:
    answer, _ = _again(daemon, sender, name=name)

    assert answer["ok"] is True, answer
    put = _block(fake, answer["block_id"])
    assert put[put["type"]].get("name") == shown


@pytest.mark.parametrize(("kind", "said", "why"), [
    ("file", "n" * 101, "file.name.length should be \u2264 `100`, instead was `101`"),
    ("file", "", "body.children[0].file.name should be populated or `undefined`"),
    ("pdf", "own.pdf", 'body.children[0].pdf.name should be not present, instead was `"own.pdf"`'),
], ids=["a long one", "an empty one", "another kind"])
def test_the_fake_refuses_the_name_of_a_block_as_live_notion_does(
    daemon: Daemon, kind: str, said: str, why: str
) -> None:
    client = daemon.client
    made = client.create_file_upload("notes.txt")
    client.send_file_upload(made["id"], "notes.txt", made["content_type"], PDF)
    shown = {"type": "file_upload", "file_upload": {"id": made["id"]}, "name": said}

    with pytest.raises(NotionHTTPError) as refused:
        client.append_block_children(P1, {"children": [{"type": kind, kind: shown}]})

    assert refused.value.status == 400 and why in (refused.value.message or "")


# -- a block that has the name of the upload ---------------------------------------------


@contextmanager
def before_names(patch: pytest.MonkeyPatch) -> Iterator[None]:
    """The calls inside put the file there as an earlier version did: the block with no name of
    its own, so it has that of the upload."""
    with patch.context() as inside:
        inside.setattr(attach, "_goes_named", lambda asked: False)
        yield


# What a file is called here, and whether the version that put it there gave the block a name.
LONG = "a b\U0001f4c4" * 20 + ".txt"  # 104 units of UTF-16
NAMED_BY_NOTION = pytest.mark.parametrize(("name", "earlier"), [
    (LONG, False), ("my notes.txt", True), ("a #1.txt", True)],
    ids=["a long name", "an earlier version", "an earlier version, a sign gone"])


@NAMED_BY_NOTION
def test_a_file_that_has_the_name_of_its_upload_is_found_after_a_lost_answer(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    name: str, earlier: bool
) -> None:
    with before_names(monkeypatch) if earlier else nullcontext():
        row = _lost(daemon, fake, sender, name=name)
    (block_id,) = fake.block_ids(P1)
    assert _block(fake, block_id)["file"]["name"] not in (name, "")

    answer, asked = _again(daemon, sender, name=name)

    assert (answer.get("created"), answer["write_id"], asked) == (False, row["id"], False), answer
    assert answer["block_id"] == block_id and daemon.writes()[-1]["state"] == "done"
    # The upload is read for what became of it anyway: its name costs no request.
    assert _gets(daemon) == ["page", "upload", "me", "children"]


def test_a_file_whose_link_is_spelled_anew_is_known_by_the_name_of_its_upload(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    first, _ = _again(daemon, sender, name=LONG)
    _spelled_anew(fake, first["block_id"])

    assert _again(daemon, sender, name=LONG) == ({**first, "created": False}, False)
    assert _gets(daemon).count("upload") == 1


@pytest.mark.parametrize("told", [{}, {"filename": None}, {"filename": ""},
                                  {"filename": "another.txt"}], ids=str)
def test_a_block_whose_upload_has_no_such_name_is_not_taken_for_the_file(
    daemon: Daemon, fake: FakeNotion, sender: Any, told: dict[str, Any]  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender, name=LONG)
    upload = {k: v for k, v in fake._upload_answer(_kept(row)["upload_id"]).items()
              if k != "filename"}
    fake.fail("/file_uploads/[^/]+$", 200, times=99, method="GET",
              raw=json.dumps({**upload, **told}).encode())

    answer, asked = _again(daemon, sender, name=LONG)

    assert (answer["code"], answer["write_id"], asked) == ("outcome_unknown", row["id"], False)
    assert daemon.sent() == [] and len(fake.block_ids(P1)) == 1


def test_a_block_sent_with_its_name_is_not_known_by_that_of_its_upload(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _again(daemon, sender, name="my notes.txt")
    _replaced(fake, made["block_id"], by=BOT_ID, name="my_notes.txt")

    answer, asked = _again(daemon, sender, name="my notes.txt")

    assert (answer.get("code"), asked) == ("version_conflict", False), answer
    assert "may show another file" in answer["error"]


def test_a_block_and_an_upload_with_no_name_are_not_of_one_name(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender, name=LONG)
    (block_id,) = fake.block_ids(P1)
    _block(fake, block_id)["file"]["name"] = ""
    fake._uploads[_kept(row)["upload_id"]]["filename"] = ""

    answer, asked = _again(daemon, sender, name=LONG)

    assert (answer["code"], answer["write_id"], asked) == ("outcome_unknown", row["id"], False)


# Two files each, of one name as uploads: a blank is `_` there, and `\u2460`, `\u2139` and an
# accent of its own (U+0301) are left out.
ONE_AS_UPLOADS = [("a b.txt", "a_b.txt"), ("a_b.txt", "a b.txt"), ("\u2460.txt", "\u2461.txt"),
                  ("\u2139\ufe0f n.txt", "_n.txt"), ("1\ufe0f\u20e3.txt", "1.txt"),
                  ("e.txt", "e\u0301.txt"), ("e\u0301.txt", "e.txt")]


@pytest.mark.parametrize(("name", "other"), ONE_AS_UPLOADS, ids=ascii)
def test_a_block_another_lost_write_may_have_made_under_the_name_of_its_upload_is_not_taken(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    name: str, other: str
) -> None:
    """Of two files with one name as uploads, both answers lost, one is left on the page, and
    it is not the one asked for."""
    with before_names(monkeypatch):
        rows = {one: _lost(daemon, fake, sender, name=one) for one in (other, name)}
    of_other, of_ours = fake.block_ids(P1)
    assert len({_block(fake, one)["file"]["name"] for one in (of_other, of_ours)}) == 1
    fake._trash_block(of_ours)

    answer, asked = _again(daemon, sender, name=name)

    assert (answer["code"], answer["write_id"], asked) == (
        "outcome_unknown", rows[name]["id"], False), answer
    assert f"write {rows[other]['id']}" in answer["error"] and daemon.sent() == []


@pytest.mark.parametrize(("name", "other"), [("a.b.txt", "ab.txt"), ("a-b.txt", "a b.txt"),
                                             ("aB.txt", "ab.txt"), ("a1.txt", "a2.txt"),
                                             ("A.txt", "B.txt"), ("a.txt", "b.txt")])
def test_files_of_an_earlier_version_are_told_by_the_signs_an_upload_is_known_to_keep(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    name: str, other: str
) -> None:
    with before_names(monkeypatch):
        rows = [_lost(daemon, fake, sender, name=one) for one in (name, other)]

    for one, row, block_id in zip((name, other), rows, fake.block_ids(P1), strict=True):
        answer, asked = _again(daemon, sender, name=one)
        assert (answer.get("block_id"), answer["write_id"], asked) == (
            block_id, row["id"], False), answer


def test_files_of_an_earlier_version_that_differ_by_other_letters_are_not_told_apart(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """Which letters beyond ASCII an upload keeps is known of a few alone."""
    names = ("\u6f22.txt", "\ud55c.txt")
    with before_names(monkeypatch):
        rows = [_lost(daemon, fake, sender, name=one) for one in names]

    for name, row, other in zip(names, rows, reversed(rows), strict=True):
        answer, asked = _again(daemon, sender, name=name)
        assert (answer["code"], answer["write_id"], asked) == (
            "outcome_unknown", row["id"], False), answer
        assert f"write {other['id']}" in answer["error"] and daemon.sent() == []


def test_a_new_file_beside_a_lost_one_of_an_earlier_version_is_not_told_from_it(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """Though its own block stands there with its name: as README and CHANGELOG say."""
    with before_names(monkeypatch):
        other = _lost(daemon, fake, sender, name="\u2460.txt")
    row = _lost(daemon, fake, sender, name="\u2461.txt")
    assert _block(fake, fake.block_ids(P1)[-1])["file"]["name"] == "\u2461.txt"

    answer, asked = _again(daemon, sender, name="\u2461.txt")

    assert (answer["code"], answer["write_id"], asked) == ("outcome_unknown", row["id"], False)
    assert f"write {other['id']}" in answer["error"] and daemon.sent() == []


def test_the_block_of_an_earlier_version_is_not_taken_for_one_sent_with_that_name(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """`a_b.txt` is what an earlier version made of `a b.txt`."""
    with before_names(monkeypatch):
        other = _lost(daemon, fake, sender, name="a b.txt")
    row = _lost(daemon, fake, sender, name="a_b.txt")
    fake._trash_block(fake.block_ids(P1)[-1])

    answer, asked = _again(daemon, sender, name="a_b.txt")

    assert (answer["code"], answer["write_id"], asked) == ("outcome_unknown", row["id"], False)
    assert f"write {other['id']}" in answer["error"] and daemon.sent() == []


def test_a_file_put_again_may_still_be_the_one_an_earlier_version_sent_with_no_name(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The request of the earlier version, its answer lost, lands after this version put the
    same upload again and lost that answer too."""
    with before_names(monkeypatch):
        other = _lost(daemon, fake, sender, name="a b.txt", landed=False)
    fake.fail("/children$", applied=False, **LOST)
    again, _ = _again(daemon, sender, name="a b.txt")
    assert (again["code"], again["write_id"]) == ("outcome_unknown", other["id"])
    assert _uploads(daemon) == [PUT]
    daemon.client.append_block_children(P1, {"children": [{"type": "file", "file": {
        "type": "file_upload", "file_upload": {"id": _kept(other)["upload_id"]}}}]})
    _lost(daemon, fake, sender, name="a_b.txt")
    fake._trash_block(fake.block_ids(P1)[-1])

    answer, _ = _again(daemon, sender, name="a_b.txt")

    assert answer["code"] == "outcome_unknown" and f"write {other['id']}" in answer["error"]


def _not_ours(daemon: Daemon, fake: FakeNotion, whose: str, ours: str) -> None:
    """The block the lost request made taken off the page, and one like it left there."""
    fake._trash_block(ours)
    if whose == "another write's":
        return  # there already
    like = _block(fake, _others(daemon))
    if whose == "a person's":
        like["created_by"] = {"object": "user", "id": PERSON_ID}
    elif whose == "an older one":
        like["created_time"] = "2026-12-01T10:00:00.000Z"
    elif whose == "a link":
        like["pdf"] = {"type": "external", "external": {"url": "https://example.com/q3.pdf"}}
    else:
        like["type"], like["image"] = "image", like.pop("pdf")


@pytest.mark.parametrize("whose", ["a person's", "an older one", "a link", "an image",
                                   "another write's"])
def test_a_block_like_it_is_not_taken_for_the_file(
    daemon: Daemon, fake: FakeNotion, sender: Any, whose: str  # noqa: F811
) -> None:
    if whose == "another write's":
        _again(daemon, sender, name="another.pdf")
    row = _lost(daemon, fake, sender)
    _not_ours(daemon, fake, whose, fake.block_ids(P1)[-1])
    left = fake.block_ids(P1)
    assert len(left) == 1

    answer, asked = _again(daemon, sender)

    assert (answer["code"], answer["write_id"], asked) == ("outcome_unknown", row["id"], False)
    assert "another name" in answer["error"] and fake.block_ids(P1) == left


def test_a_block_found_that_a_person_edited_since_is_not_said_to_show_the_file(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Its path would be kept as that of our file, and may be that of another."""
    row = _lost(daemon, fake, sender)
    [block_id] = fake.block_ids(P1)
    _replaced(fake, block_id)

    answer, asked = _again(daemon, sender)

    assert (answer["code"], answer["write_id"], asked) == ("outcome_unknown", row["id"], False)
    assert block_id in answer["error"] and "under another name" in answer["error"]
    assert daemon.sent() == [] and fake.block_ids(P1) == [block_id]
    assert daemon.writes() == [row]


@pytest.mark.parametrize("later", ["the block", "a dry run"])
def test_a_later_write_of_ours_does_not_make_the_file_in_the_block_of_a_lost_answer_ours(
    daemon: Daemon, fake: FakeNotion, sender: Any, later: str  # noqa: F811
) -> None:
    """Were the file of the person taken for ours, the row would keep its path, and the revert
    of the write would take it off. A dry run touches no block: the file is found."""
    row = _lost(daemon, fake, sender)
    [block_id] = fake.block_ids(P1)
    if later == "the block":
        _replaced(fake, block_id)
    _off_and_back(daemon, fake, block_id, dry_run=later == "a dry run")

    answer, asked = _again(daemon, sender)

    if later == "a dry run":
        assert (answer["ok"], answer["write_id"], answer["block_id"], asked) == (
            True, row["id"], block_id, False), answer
        return
    assert (answer.get("code"), answer["write_id"], asked) == (
        "outcome_unknown", row["id"], False), answer
    assert block_id in answer["error"] and "under another name" in answer["error"]
    assert "or a later delete_blocks on the page hides whether it was" in answer["error"]
    assert daemon.sent() == [] and daemon.writes()[0] == row
    assert daemon.revert(row["id"], profile="sender")["ok"] is False
    assert fake.block_ids(P1) == [block_id]


@pytest.mark.parametrize("person", ["put a block of their own", "edited ours"])
def test_what_a_person_did_while_the_call_looked_for_its_file_is_not_taken_for_it(
    daemon: Daemon, fake: FakeNotion, sender: Any, person: str  # noqa: F811
) -> None:
    def acts() -> None:
        [ours] = fake.block_ids(P1)
        if person == "edited ours":
            _edited(fake, ours)
            return
        fake._trash_block(ours)
        like = _block(fake, _others(daemon))
        like["created_by"] = like["last_edited_by"] = {"object": "user", "id": PERSON_ID}

    fake.fail("/children$", applied=True, **LOST)
    fake.fail("/file_uploads/[^/]+$", 429, times=1, method="GET", retry_after="1", then=acts)

    answer, _ = _again(daemon, sender)

    left = fake.block_ids(P1)
    assert answer["code"] == "outcome_unknown" and len(left) == 1, answer
    assert daemon.revert(answer["write_id"], profile="sender")["ok"] is False
    assert fake.block_ids(P1) == left


@pytest.mark.parametrize(("name", "settled"), [("other.pdf", False), ("other.txt", True)])
def test_a_block_another_lost_write_may_have_made_is_not_taken(
    daemon: Daemon, fake: FakeNotion, sender: Any, name: str, settled: bool  # noqa: F811
) -> None:
    """Two files sent to one page, both answers lost: of the blocks one is left, and it is
    the other's. Where that one could not have made it, it is the file."""
    other = _lost(daemon, fake, sender, name=name)
    _lost(daemon, fake, sender)
    of_other, of_ours = fake.block_ids(P1)
    if not settled:
        fake._trash_block(of_ours)

    answer, _ = _again(daemon, sender)

    if settled:
        assert (answer["created"], answer["block_id"]) == (False, of_ours)
    else:
        assert answer["code"] == "outcome_unknown" and f"write {other['id']}" in answer["error"]
        assert fake.block_ids(P1) == [of_other]


@pytest.mark.parametrize("ours", ["deleted", "there still"])
def test_a_block_made_long_after_the_answer_was_lost_is_not_taken_for_the_file(
    daemon: Daemon, fake: FakeNotion, sender: Any, ours: str  # noqa: F811
) -> None:
    """Another program with the same token put it there: the request of ours had long ended."""
    row = _lost(daemon, fake, sender)
    [block_id] = fake.block_ids(P1)
    if ours == "deleted":
        fake._trash_block(block_id)
    _two_hours_on(fake)
    theirs = _others(daemon)

    answer, asked = _again(daemon, sender)

    if ours == "deleted":
        assert (answer["code"], answer["write_id"], asked) == ("outcome_unknown", row["id"], False)
        assert "moved or deleted" in answer["error"], answer
        assert daemon.revert(row["id"], profile="sender")["ok"] is False
    else:
        assert (answer.get("block_id"), answer.get("created")) == (block_id, False), answer
        assert daemon.revert(row["id"], profile="sender")["ok"] is True
    assert fake.block_ids(P1) == [theirs]


def test_a_block_made_by_the_file_put_again_long_after_is_the_file(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The time the answer was lost is that of the last request, not of the one before."""
    row = _lost(daemon, fake, sender, landed=False)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET created_at = ?, finished_at = ?", tuple(
            db.stamp(datetime.now(UTC) - timedelta(minutes=m)) for m in (31, 30)))
    fake.fail("/children$", applied=True, **LOST)

    answer, asked = _again(daemon, sender)

    assert (answer.get("write_id"), answer.get("created"), asked) == (row["id"], True, False), answer
    assert fake.block_ids(P1) == [answer["block_id"]]


# -- a page in the trash ----------------------------------------------------------------------


IN_PLACE = pytest.mark.parametrize("place", [{}, {"property": "Files"}], ids=["body", "property"])


@pytest.mark.parametrize("dry_run", [True, False])
@IN_PLACE
def test_a_file_for_a_page_in_the_trash_is_refused_before_its_bytes(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: dict[str, str], dry_run: bool  # noqa: F811
) -> None:
    """The sync has not seen it there yet."""
    fake.trash(P1)

    answer, asked = _again(daemon, sender, **place, **({"dry_run": True} if dry_run else {}))

    assert (answer["code"], asked) == ("invalid_value", False), answer
    assert f"page {P1} is in the trash: restore it first" in answer["error"]
    assert daemon.sent() == []
    fake.restore(P1)
    assert _again(daemon, sender, **place)[0]["created"] is True


@pytest.mark.parametrize("answered", ["answered", "lost"])
@IN_PLACE
def test_a_file_put_there_before_the_page_went_to_the_trash_is_told_as_before(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: dict[str, str], answered: str  # noqa: F811
) -> None:
    if answered == "lost":
        fake.fail("/children$|/pages/[^/]+$", applied=True, **LOST)
        fake.fail("/file_uploads/[^/]+$", 503, times=99, method="GET")
    first, _ = _again(daemon, sender, **place)
    fake.clear_failures()
    assert first["ok"] is (answered == "answered"), first
    fake.trash(P1)

    answer, asked = _again(daemon, sender, **place)

    if answered == "lost" and "property" not in place:
        # Notion does not list the body of a page in the trash: it is looked at once back.
        assert (answer["code"], asked) == ("outcome_unknown", False), answer
        fake.restore(P1)
        answer, asked = _again(daemon, sender, **place)

    assert (answer.get("ok"), answer.get("created"), asked) == (True, False, False), answer
    assert answer["write_id"] == first["write_id"]


def _in_trash_or_back(fake: FakeNotion, what: str, back: bool = False) -> str:
    """The page, or the database above it, to the trash or out of it; how a refusal names it."""
    if what == "the page":
        (fake.restore if back else fake.trash)(P1)
        return P1
    database = database_of(DS_MAIN)
    fake.database(database).update(in_trash=not back)
    return f"database {database}"


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("what", ["the page", "its database"])
def test_a_lost_file_of_a_page_in_the_trash_is_told_with_what_to_restore(
    daemon: Daemon, fake: FakeNotion, sender: Any, what: str, dry_run: bool  # noqa: F811
) -> None:
    """Notion lists no block of the page then, and answers so under a database in the trash as
    of a page that holds none: the file may well be there, and a second one is not advised."""
    fake.set_parent(P1, {"type": "data_source_id", "data_source_id": DS_MAIN,
                         "database_id": database_of(DS_MAIN)})
    row = _lost(daemon, fake, sender)
    named = _in_trash_or_back(fake, what)

    answer, asked = _again(daemon, sender, **({"dry_run": True} if dry_run else {}))

    assert (answer["code"], asked) == ("outcome_unknown", False), answer
    assert f"restore {named} from the trash" in answer["error"], answer
    assert "another name" not in answer["error"] and "moved" not in answer["error"], answer
    assert daemon.sent() == []
    _in_trash_or_back(fake, what, back=True)
    answer, asked = _again(daemon, sender)
    assert (answer.get("ok"), answer.get("created"), asked) == (True, False, False), answer
    assert answer["write_id"] == row["id"]


def test_a_lost_file_of_a_page_in_the_trash_and_out_of_the_collection_is_not_told_of_either(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """What became of a page the profile does not hold is not told."""
    fake.set_parent(P1, {"type": "data_source_id", "data_source_id": DS_MAIN})
    _lost(daemon, fake, sender)

    def gone() -> None:
        fake.trash(P1)
        fake.set_parent(P1, {"type": "data_source_id", "data_source_id": DS_OTHER})

    _as_asked(fake, f"/v1/blocks/{P1}/children", gone)

    answer, asked = _again(daemon, sender)

    assert (answer["code"], asked) == ("outcome_unknown", False), answer
    assert "trash" not in answer["error"] and "other_db" in answer["error"], answer
    assert daemon.sent() == []


def test_a_page_back_before_the_look_at_the_trash_shows_the_lost_file(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender)
    _in_trash_or_back(fake, "its database")
    # The page is read as the call begins, and by the look after its blocks are listed.
    fake.fail(f"^/v1/pages/{P1}$", 429, 1, method="GET", after=1, retry_after="1",
              then=lambda: _in_trash_or_back(fake, "its database", back=True))

    answer, asked = _again(daemon, sender)

    assert (answer.get("ok"), answer.get("created"), asked) == (True, False, False), answer
    assert answer["write_id"] == row["id"]


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_page_gone_under_the_trash_as_its_list_is_asked_for_once_more_is_not_told_as_empty(
    daemon: Daemon, fake: FakeNotion, sender: Any, dry_run: bool  # noqa: F811
) -> None:
    """The list is not found, the page is out of the trash when looked at, and its database goes
    there before the list is asked for again: the empty one does not say the file is gone, and
    a second one is not advised."""
    fake.set_parent(P1, {"type": "data_source_id", "data_source_id": DS_MAIN,
                         "database_id": database_of(DS_MAIN)})
    row = _lost(daemon, fake, sender)
    fake.fail(f"^/v1/blocks/{P1}/children", 404, 1, method="GET", code="object_not_found")
    fake.fail(f"^/v1/blocks/{P1}/children", 429, 1, method="GET", retry_after="1",
              then=lambda: _in_trash_or_back(fake, "its database"))

    answer, asked = _again(daemon, sender, **({"dry_run": True} if dry_run else {}))

    assert (answer["code"], asked) == ("outcome_unknown", False), answer
    assert fake.database(database_of(DS_MAIN))["in_trash"] is True
    assert "could not be read" in answer["error"] and "HTTP 404" in answer["error"], answer
    assert "another name" not in answer["error"] and "moved" not in answer["error"], answer
    assert daemon.sent() == []
    _in_trash_or_back(fake, "its database", back=True)
    answer, asked = _again(daemon, sender)
    assert (answer.get("ok"), answer.get("created"), asked) == (True, False, False), answer
    assert answer["write_id"] == row["id"] and len(fake.block_ids(P1)) == 1


def test_a_lost_file_deleted_from_a_page_with_nothing_else_is_told_as_moved_or_deleted(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _lost(daemon, fake, sender)
    [block_id] = fake.block_ids(P1)
    fake._trash_block(block_id)

    answer, asked = _again(daemon, sender)

    assert (answer["code"], asked) == ("outcome_unknown", False), answer
    assert "moved or deleted" in answer["error"] and "another name" in answer["error"], answer
    assert _gets(daemon) == ["page", "upload", "me", "children", "page", "children"]


@pytest.mark.parametrize("what", ["the page", "its database"])
def test_a_look_at_the_trash_with_no_time_left_says_nothing_of_the_file(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    what: str
) -> None:
    """The caller waits no longer than its answer takes: no look is begun past that."""
    _lost(daemon, fake, sender)
    _in_trash_or_back(fake, what)
    listed = daemon.client.block_children

    def slow(*args: Any, **more: Any) -> dict[str, Any]:
        monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S)
        return listed(*args, **more)

    monkeypatch.setattr(daemon.client, "block_children", slow)
    answer, asked = _again(daemon, sender)

    assert (answer["code"], asked) == ("outcome_unknown", False), answer
    assert "could not be read" in answer["error"] and "another name" not in answer["error"]
    assert ("HTTP 404" if what == "the page" else "no time left") in answer["error"], answer
    assert _gets(daemon) == ["page", "upload", "me", "children"]


# -- a dry run --------------------------------------------------------------------------------


@pytest.mark.parametrize("names", [
    ("a.txt", "b.txt"), *ONE_AS_UPLOADS[1:-1], ("report (1).txt", "report 1.txt"),
    ("ab.txt", "a, b.txt"), ("\U0001f4c4.txt", "\U0001f389.txt"),
    ("\u0915\u093f.txt", "\u0915\u093e.txt"), ("\u6f22.txt", "\ud55c.txt"),
    ("\u041e\u0442\u0447\u0451\u0442 \u0437\u0430 \u043c\u0430\u0439.txt",
     "\u041e\u0442\u0447\u0451\u0442 \u0437\u0430 \u043c\u0430\u0440\u0442.txt"),
], ids=ascii)
def test_two_lost_files_of_other_names_each_find_their_own_block(
    daemon: Daemon, fake: FakeNotion, sender: Any, names: tuple[str, str]  # noqa: F811
) -> None:
    """Notion names the file of a `file` block: the lost write of one could not have made
    the block of the other, though both are of one kind and made at one time, and have one
    name as uploads."""
    lost = [_lost(daemon, fake, sender, name=name) for name in names]
    blocks = fake.block_ids(P1)
    assert [_block(fake, block_id)["file"]["name"] for block_id in blocks] == list(names)

    for name, row, block_id in zip(names, lost, blocks, strict=True):
        answer, asked = _again(daemon, sender, name=name)

        assert (answer["ok"], asked) == (True, False), answer
        assert (answer["write_id"], answer["block_id"]) == (row["id"], block_id)
    assert fake.block_ids(P1) == blocks


@pytest.mark.parametrize("before", ["nothing", "there", "removed", "landed", "not landed",
                                    "past its hour"])
def test_a_dry_run_says_whether_the_file_would_be_put_there(
    daemon: Daemon, fake: FakeNotion, folder: Path, sender: Any, before: str  # noqa: F811
) -> None:
    if before in ("there", "removed"):
        made = _sent(sender)
        if before == "removed":
            fake._trash_block(made["block_id"])
    elif before != "nothing":
        _lost(daemon, fake, sender, landed=before == "landed")
        if before == "past its hour":
            fake.date = lambda: datetime.now(UTC) + timedelta(hours=2)
    rows, on_page = daemon.writes(), fake.block_ids(P1)
    daemon.mark = len(fake.requests)

    answer = _payload(_attach(daemon, folder / "q3.pdf", dry_run=True))

    there = before in ("there", "landed")
    assert answer["dry_run"] is True and answer["created"] is not there
    assert answer.get("block_id") == (on_page[0] if there else None)
    # Nothing is written, in the row of the call before either.
    assert daemon.writes()[:-1] == rows and daemon.writes()[-1]["state"] == "dry_run"
    assert daemon.sent() == [] and fake.block_ids(P1) == on_page
    assert _again(daemon, sender)[0]["created"] is not there


def test_a_dry_run_that_cannot_tell_says_so_and_is_no_write(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender)
    extra = _others(daemon)

    answer, _ = _again(daemon, sender, dry_run=True)

    assert answer["code"] == "outcome_unknown" and "nothing was written" in answer["error"]
    assert f"write {row['id']}" in answer["error"] and answer["write_id"] != row["id"]
    before, dry = daemon.writes()
    assert before == row and dry["state"] == "failed"
    fake._trash_block(extra)
    assert _again(daemon, sender)[0]["write_id"] == row["id"]


# -- the words -----------------------------------------------------------------------------


def test_what_a_lost_answer_says_to_do_is_what_a_repeat_does(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    fake.fail("/children$", applied=False, **LOST)

    said = _sent(sender)["error"]

    assert "the same file sent again is looked for there first" in said
