"""The revert of an `attach_file`: its block goes to the trash of Notion, and only it.

A person may have taken the block for their own since: written a caption under it, put
another file in it, moved it. Then nothing is sent, and the refusal says what is not as it
was. The body around it is not compared. The calls go as in `test_attach_file`: by the tools
of a real server, or by the socket of the daemon. Every id, name and value is invented.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest
from daemon import DS_OTHER, P1, P2, PROFILES, Daemon, may_have_landed, text
from failing_database import FailingDatabase, assert_honest_at_every_step
from fake_notion import BOT_ID, PERSON_ID, FakeNotion
from mcp import types
from test_attach_file import _attach, _sent, folder, sender  # noqa: F401 - fixtures
from test_attach_file_repeat import (  # noqa: F401 - a fixture
    LONG,
    NAMED_BY_NOTION,
    ONE_OF_EACH,
    _again,
    _block,
    _gets,
    _lost,
    _moved,
    _no_link,
    _replaced,
    before_names,
    stopped_at,
)
from test_body import block
from test_read_body import _put
from test_server_write import Session, _config, _payload, _refusal, _session

from trove import write_protocol
from trove.sync import attach_repeat, attach_revert
from trove.sync.write_journal import landed_then_failed, trim_past_keep

# An id in a row of the journal as Notion does not spell it: the same id.
SPELLED = pytest.mark.parametrize("other", [str.upper, lambda held: held.replace("-", "")],
                                  ids=["in capitals", "with no dashes"])


def _spelled(daemon: Daemon, write_id: int, key: str, other: Callable[[str], str]) -> None:
    """The id under `key` in the row of the write, spelled as `other` has it."""
    (row,) = (row for row in daemon.writes() if row["id"] == write_id)
    kept = json.loads(row["after_json"])
    assert other(kept[key]) != kept[key]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps({**kept, key: other(kept[key])}), write_id))


def _revert(daemon: Daemon, write_id: int, profile: str = "sender",
            **arguments: Any) -> types.CallToolResult:
    """The call of the tool `revert`, by a server."""
    async def body(s: Session) -> types.CallToolResult:
        return await s.call("revert", write_id=write_id, **arguments)

    return _session(_config(daemon), body, TROVE_PROFILE=profile)


def _undo(daemon: Daemon, write_id: int, **extra: Any) -> dict[str, Any]:
    """The same by the socket; the requests of the calls before are counted no more."""
    daemon.mark = len(daemon.fake.requests)
    return daemon.revert(write_id, **{"profile": "sender", **extra})


def _off(daemon: Daemon, answer: dict[str, Any], made: dict[str, Any]) -> None:
    """The call took the file of the write `made` off the page, and the journal says so."""
    assert answer["ok"] is True, answer
    assert made["block_id"] not in daemon.fake.block_ids(P1)
    rows = {row["id"]: row for row in daemon.writes()}
    row = rows[answer["write_id"]]
    assert (row["op"], row["state"], row["reverts"]) == ("revert", "done", made["write_id"])
    assert rows[made["write_id"]]["reverted_by"] == row["id"]


def _refused(daemon: Daemon, answer: dict[str, Any], code: str) -> str:
    """The call was refused `code` and sent nothing that writes. What it said."""
    assert (answer["ok"], answer["code"]) == (False, code), answer
    assert daemon.sent() == [], answer
    return answer["error"]


# -- the file goes, and nothing else --------------------------------------------------------


def test_the_file_goes_off_the_page_and_the_blocks_beside_it_stay(
    daemon: Daemon, fake: FakeNotion, folder: Path  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "above")])
    [above] = fake.block_ids(P1)
    made = _payload(_attach(daemon, folder / "q3.pdf"))
    daemon.client.append_block_children(P1, {"children": [
        {"type": "paragraph", "paragraph": {"rich_text": text("below")}}]})
    below = fake.block_ids(P1)[-1]
    # An edit beside it since: the version of the body is not that of the write.
    _block(fake, above)["paragraph"]["rich_text"] = text("edited since")

    answer = _payload(_revert(daemon, made["write_id"]))

    _off(daemon, answer, made)
    assert fake.block_ids(P1) == [above, below]
    assert fake.deletes() == [made["block_id"]]
    assert (answer["page_id"], answer["block_id"], answer["name"]) == (
        P1, made["block_id"], "q3.pdf")
    # What a revert cannot do is told.
    assert "storage" in answer["warning"]


@pytest.mark.parametrize(("name", "kind"), [
    ("chart 1.png", "image"), ("talk.mp3", "audio"), ("demo.mp4", "video"), ("notes.txt", "file"),
    ("my notes.txt", "file"), ("r\u00e9sum\u00e9 \U0001f4c4.txt", "file"),
])
def test_a_file_of_any_kind_goes_whether_or_not_notion_gives_its_name(
    daemon: Daemon, fake: FakeNotion, sender: Any, name: str, kind: str  # noqa: F811
) -> None:
    made, _ = _again(daemon, sender, name=name)
    shown = _block(fake, made["block_id"])
    assert shown["type"] == kind and ("name" in shown[kind]) is (kind == "file")

    _off(daemon, _undo(daemon, made["write_id"]), made)


@NAMED_BY_NOTION
def test_a_file_that_has_the_name_of_its_upload_goes(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    name: str, earlier: bool
) -> None:
    with before_names(monkeypatch) if earlier else nullcontext():
        made, _ = _again(daemon, sender, name=name)
    assert _block(fake, made["block_id"])["file"]["name"] not in (name, "")

    assert _undo(daemon, made["write_id"], dry_run=True)["ok"] is True
    _off(daemon, _undo(daemon, made["write_id"]), made)
    assert _gets(daemon).count("upload") == 1


def test_the_upload_is_not_asked_of_where_the_block_has_the_name_sent(
    daemon: Daemon, sender: Any  # noqa: F811
) -> None:
    made, _ = _again(daemon, sender, name="my notes.txt")

    _off(daemon, _undo(daemon, made["write_id"]), made)
    assert "upload" not in _gets(daemon)


def _gone(_daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail("/file_uploads/[^/]+$", 404, times=99, method="GET", code="object_not_found")


def _without_a_name(_daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail("/file_uploads/[^/]+$", 200, times=99, method="GET", raw=b"{}")


def _not_in_the_row(daemon: Daemon, _fake: FakeNotion) -> None:
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET after_json = json_remove(after_json, '$.upload_id')")


@pytest.mark.parametrize("untold", [_gone, _without_a_name, _not_in_the_row])
def test_a_block_of_another_name_stays_where_notion_does_not_tell_that_of_its_upload(
    daemon: Daemon, fake: FakeNotion, sender: Any,  # noqa: F811
    untold: Callable[[Daemon, FakeNotion], None]
) -> None:
    made, _ = _again(daemon, sender, name=LONG)
    untold(daemon, fake)

    for dry_run in (True, False):
        error = _refused(daemon, _undo(daemon, made["write_id"], dry_run=dry_run),
                         "version_conflict")
        assert "another file" in error and "nothing was written" in error
    assert fake.block_ids(P1) == [made["block_id"]]


def test_an_outage_as_the_upload_is_asked_of_is_not_said_to_be_another_file(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _again(daemon, sender, name=LONG)
    fake.fail("/file_uploads/[^/]+$", 503, times=99, method="GET")

    error = _refused(daemon, _undo(daemon, made["write_id"]), "notion_error")

    assert "another file" not in error and fake.block_ids(P1) == [made["block_id"]]
    fake.clear_failures()
    _off(daemon, _undo(daemon, made["write_id"]), made)


@pytest.mark.parametrize("change", ["another file", "a caption", "moved"])
def test_the_name_of_the_upload_is_no_proof_by_itself(
    daemon: Daemon, fake: FakeNotion, sender: Any, change: str  # noqa: F811
) -> None:
    made, _ = _again(daemon, sender, name=LONG)
    if change == "another file":
        _replaced(fake, made["block_id"], by=BOT_ID, name=None)
    elif change == "a caption":
        _captioned(fake, _block(fake, made["block_id"]))
    else:
        _moved(fake, made["block_id"], P2)

    error = _refused(daemon, _undo(daemon, made["write_id"]), "version_conflict")

    said = {"another file": "not known by its link", "a caption": "has a caption",
            "moved": "not in the body"}
    assert said[change] in error, error


def test_a_file_a_person_moved_inside_the_page_stays(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Notion tells a move from an edit by nothing, and of most kinds of block it does not
    give the name of the file: another file put in it by hand would look the same."""
    toggle = block("toggle", "attachments")
    _put(fake, P1, [toggle])
    made = _sent(sender)
    _moved(fake, made["block_id"], toggle["id"])

    error = _refused(daemon, _undo(daemon, made["write_id"]), "version_conflict")

    assert "was edited or moved by someone else since" in error
    assert "nothing was written" in error and made["block_id"] in error
    assert fake.block_ids(toggle["id"]) == [made["block_id"]]
    # The page, the block, once for the daemon who it is, and the block that holds it.
    assert sorted(_gets(daemon)) == ["block", "block", "me", "page"]
    assert daemon.writes()[0]["reverted_by"] is None


@pytest.mark.parametrize("known", [True, False])
def test_the_copy_of_the_body_is_read_anew_after_it(
    daemon: Daemon, fake: FakeNotion, sender: Any, known: bool  # noqa: F811
) -> None:
    made = _sent(sender)
    with daemon.conn:
        daemon.conn.execute("INSERT INTO body_queue(page_id, reason, queued_at) "
                            "VALUES (?, 'sweep', '2026-10-01T00:00:00.000Z')", (P1,))

    if known:
        _undo(daemon, made["write_id"])
    else:
        _unknown(daemon, fake, made, landed=True)

    queued = daemon.conn.execute("SELECT reason FROM body_queue WHERE page_id = ?", (P1,))
    assert queued.fetchone()[0] == "refresh"


def test_a_dry_run_says_what_would_go_and_sends_nothing(
    daemon: Daemon, fake: FakeNotion, folder: Path  # noqa: F811
) -> None:
    made = _payload(_attach(daemon, folder / "q3.pdf"))
    daemon.mark = len(fake.requests)

    answer = _payload(_revert(daemon, made["write_id"], dry_run=True))

    row = daemon.writes()[-1]
    assert "storage" in answer.pop("warning")
    assert answer == {"ok": True, "dry_run": True, "write_id": row["id"], "page_id": P1,
                      "block_id": made["block_id"], "name": "q3.pdf"}
    assert (row["op"], row["state"]) == ("revert", "dry_run")
    assert daemon.sent() == [] and fake.block_ids(P1) == [made["block_id"]]
    assert daemon.writes()[0]["reverted_by"] is None
    _off(daemon, _undo(daemon, made["write_id"]), made)


@SPELLED
@pytest.mark.parametrize("key", ["block_id", "upload_id"])
def test_a_file_whose_row_spells_an_id_of_it_otherwise_goes(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    key: str, other: Callable[[str], str]
) -> None:
    """The block has the name of its upload, so Notion is asked of both."""
    with before_names(monkeypatch):
        made, _ = _again(daemon, sender, name="my notes.txt")
    _spelled(daemon, made["write_id"], key, other)

    shown = _undo(daemon, made["write_id"], dry_run=True)
    assert (shown["ok"], shown.get("block_id")) == (True, made["block_id"]), shown
    answer = _undo(daemon, made["write_id"])

    _off(daemon, answer, made)
    assert answer["block_id"] == made["block_id"] and fake.deletes() == [made["block_id"]]
    assert json.loads(daemon.writes()[-1]["after_json"])["block_id"] == made["block_id"]


# -- a block that is not as the write left it ------------------------------------------------


def _captioned(_fake: FakeNotion, shown: dict[str, Any]) -> None:
    shown[shown["type"]]["caption"] = text("the figures of the quarter")


def test_a_block_changed_after_a_lost_delete_is_refused_with_no_way_by_hand(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The first DELETE may land yet: the way on is the call's, not that of the look."""
    made = _sent(sender)
    shown = _block(fake, made["block_id"])
    fake.fail("/blocks/", 503, times=1, method="DELETE", then=lambda: _captioned(fake, shown))

    said = _undo(daemon, made["write_id"])["error"]

    assert "has a caption now" in said, said
    assert "None" not in said and "delete_blocks" not in said, said


def test_a_first_revert_refused_says_that_nothing_was_written_at_all(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """"By this call" is said only after a revert whose outcome is not known."""
    made = _sent(sender)
    _captioned(fake, _block(fake, made["block_id"]))

    said = _undo(daemon, made["write_id"])["error"]

    assert "nothing was written" in said and "by this call" not in said, said


def test_a_file_is_taken_off_where_the_time_left_is_that_of_one_delete_and_the_look_before_it(
    daemon: Daemon, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """What is asked of the time left is the price of one DELETE, and of the page read once more
    right before it."""
    made = _sent(sender)
    asked: list[float] = []
    real = attach_repeat.time_for

    def time_for(arrived: float, seconds: float, to_do: str) -> None:
        if to_do == "take the file off the page":
            asked.append(seconds)
        real(arrived, seconds, to_do)

    monkeypatch.setattr("trove.sync.attach_revert.time_for", time_for)

    assert _undo(daemon, made["write_id"])["ok"] is True
    assert asked and set(asked) == {write_protocol.GET_COST_S + write_protocol.DELETE_COST_S}
    assert daemon.since_mark()[-2:] == [
        ("GET", f"/v1/pages/{P1}"), ("DELETE", f"/v1/blocks/{made['block_id']}")]


def _with_children(fake: FakeNotion, shown: dict[str, Any]) -> None:
    fake._children[shown["id"]] = [block("paragraph", "a note under it")]
    shown["has_children"] = True


def _of_another_type(_fake: FakeNotion, shown: dict[str, Any]) -> None:
    held = shown.pop(shown["type"])
    shown["type"], shown["image"] = "image", held


def _edited_by_a_person(_fake: FakeNotion, shown: dict[str, Any]) -> None:
    shown["last_edited_by"] = {"object": "user", "id": PERSON_ID}


def _a_link_now(_fake: FakeNotion, shown: dict[str, Any]) -> None:
    held = shown[shown["type"]]
    del held["file"]
    held.update(type="external", external={"url": "https://example.com/q4.pdf"})


def _renamed(_fake: FakeNotion, shown: dict[str, Any]) -> None:
    shown["file"]["name"] = "q4.txt"


def _of_no_editor(_fake: FakeNotion, shown: dict[str, Any]) -> None:
    del shown["last_edited_by"]


def _on_another_page(fake: FakeNotion, shown: dict[str, Any]) -> None:
    _moved(fake, shown["id"], P2)


@pytest.mark.parametrize(("change", "name", "said"), [
    pytest.param(_captioned, "q3.pdf", "caption", id="caption"),
    pytest.param(_with_children, "q3.pdf", "blocks under it", id="children"),
    pytest.param(_of_another_type, "q3.pdf", "of type image", id="type"),
    pytest.param(_edited_by_a_person, "q3.pdf", "edited", id="editor"),
    pytest.param(_of_no_editor, "q3.pdf", "edited", id="editor not told"),
    pytest.param(_a_link_now, "q3.pdf", "another file", id="link"),
    pytest.param(_renamed, "notes.txt", "another file", id="name"),
    pytest.param(_renamed, LONG, "another file", id="name, a long one"),
    pytest.param(_on_another_page, "q3.pdf", "not in the body", id="page"),
])
def test_a_block_changed_since_stays_and_the_refusal_says_what_changed(
    daemon: Daemon, fake: FakeNotion, sender: Any,  # noqa: F811
    change: Callable[..., None], name: str, said: str
) -> None:
    made, _ = _again(daemon, sender, name=name)
    change(fake, _block(fake, made["block_id"]))
    before = json.dumps(fake._children, sort_keys=True)

    for dry_run in (True, False):
        answer = _undo(daemon, made["write_id"], dry_run=dry_run)
        error = _refused(daemon, answer, "version_conflict")
        assert said in error and "nothing was written" in error
        # The way on, where the block is not needed all the same.
        assert "delete_blocks" in error and made["block_id"] in error
        assert ("on the page that holds it" in error) is (change is _on_another_page)
    assert json.dumps(fake._children, sort_keys=True) == before
    first, *_, last = daemon.writes()
    assert first["reverted_by"] is None and last["state"] == "refused"


@pytest.mark.parametrize(("change", "said"), [
    pytest.param(lambda fake, shown: _replaced(fake, shown["id"]), "not known by its link",
                 id="path"),
    pytest.param(_a_link_now, "another file", id="link"),
    pytest.param(_of_another_type, "of type image", id="type"),
])
def test_a_block_changed_and_moved_to_another_page_is_said_to_be_deleted_there(
    daemon: Daemon, fake: FakeNotion, sender: Any,  # noqa: F811
    change: Callable[..., None], said: str
) -> None:
    made = _sent(sender)
    change(fake, _block(fake, made["block_id"]))
    _moved(fake, made["block_id"], P2)

    for dry_run in (True, False):
        answer = _undo(daemon, made["write_id"], dry_run=dry_run)
        error = _refused(daemon, answer, "version_conflict")
        assert said in error and "nothing was written" in error
        assert f"delete_blocks block {made['block_id']} on the page that holds it" in error
    assert fake.block_ids(P2) == [made["block_id"]]


@pytest.mark.parametrize("status", [429, 500, 401])
@pytest.mark.parametrize(("change", "said"), [
    pytest.param(lambda fake, shown: _replaced(fake, shown["id"]), "not known by its link",
                 id="path"),
    pytest.param(_a_link_now, "another file", id="link"),
    pytest.param(_of_another_type, "of type image", id="type"),
])
def test_a_changed_block_is_refused_for_its_change_where_what_holds_it_cannot_be_read(
    daemon: Daemon, fake: FakeNotion, sender: Any,  # noqa: F811
    change: Callable[..., None], said: str, status: int
) -> None:
    """The block that holds it is read for the words of the refusal alone: they say then
    nothing of the place."""
    toggle = block("toggle", "attachments")
    _put(fake, P1, [toggle])
    made = _sent(sender)
    change(fake, _block(fake, made["block_id"]))
    _moved(fake, made["block_id"], toggle["id"])
    fake.fail(f"/blocks/{toggle['id']}", status, times=99, method="GET", retry_after="1")

    for dry_run in (True, False):
        error = _refused(daemon, _undo(daemon, made["write_id"], dry_run=dry_run),
                         "version_conflict")
        assert said in error and "nothing was written" in error
        assert error.endswith(f"delete_blocks block {made['block_id']}")
    first, *_, last = daemon.writes()
    assert first["reverted_by"] is None
    assert (last["op"], last["state"]) == ("revert", "refused")
    assert fake.block_ids(toggle["id"]) == [made["block_id"]]


def _not_known_by_its_link(daemon: Daemon, fake: FakeNotion, made: dict[str, Any]) -> None:
    for dry_run in (True, False):
        error = _refused(daemon, _undo(daemon, made["write_id"], dry_run=dry_run),
                         "version_conflict")
        assert "is not known by its link to be" in error and "nothing was written" in error
        assert "delete_blocks" in error and made["block_id"] in error
    assert fake.block_ids(P1) == [made["block_id"]]
    assert daemon.writes()[0]["reverted_by"] is None


@ONE_OF_EACH
def test_a_block_with_another_file_in_it_stays_though_nobody_else_edited_it(
    daemon: Daemon, fake: FakeNotion, sender: Any, name: str  # noqa: F811
) -> None:
    """The last editor is the token's user, as after an edit by another program with it."""
    made, _ = _again(daemon, sender, name=name)
    _replaced(fake, made["block_id"], by=BOT_ID, name=None)

    _not_known_by_its_link(daemon, fake, made)


def test_a_file_whose_link_was_not_given_as_it_was_put_there_stays(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    with monkeypatch.context() as patch:
        _no_link(daemon, patch)
        made = _sent(sender)

    _not_known_by_its_link(daemon, fake, made)


@pytest.mark.parametrize("since", ["in the trash", "not to be read"])
def test_a_file_taken_off_since_leaves_nothing_to_revert(
    daemon: Daemon, fake: FakeNotion, folder: Path, since: str  # noqa: F811
) -> None:
    made = _payload(_attach(daemon, folder / "q3.pdf"))
    if since == "in the trash":
        fake._trash_block(made["block_id"])
    else:
        fake.fail(f"/blocks/{made['block_id']}$", 404, times=1, code="object_not_found")
    daemon.mark = len(fake.requests)

    said = _refusal(_revert(daemon, made["write_id"]))

    assert said.startswith("invalid_value: ") and "nothing to revert" in said
    assert daemon.sent() == [] and daemon.writes()[0]["reverted_by"] is None


def test_a_file_whose_block_cannot_be_read_now_stays(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made = _sent(sender)
    fake.fail(f"/blocks/{made['block_id']}$", 503, times=99, method="GET")

    _refused(daemon, _undo(daemon, made["write_id"]), "notion_error")
    fake.clear_failures()
    _off(daemon, _undo(daemon, made["write_id"]), made)


def test_a_block_changed_while_notion_asked_to_wait_stays(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made = _sent(sender)
    shown = _block(fake, made["block_id"])
    fake.fail("/blocks/", 429, times=1, retry_after="1", method="DELETE",
              then=lambda: _captioned(fake, shown))

    answer = _undo(daemon, made["write_id"])

    assert (answer["code"], len(daemon.sent())) == ("version_conflict", 1), answer
    assert "caption" in answer["error"] and fake.block_ids(P1) == [made["block_id"]]
    # No answer was lost: Notion did not take that DELETE.
    assert "nothing was written" in answer["error"]
    assert daemon.writes()[-1]["state"] == "failed"


def test_a_delete_notion_asked_to_wait_with_goes_again(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made = _sent(sender)
    fake.fail("/blocks/", 429, times=1, retry_after="1", method="DELETE")

    _off(daemon, _undo(daemon, made["write_id"]), made)
    # The page and the block are looked at once more, and the page right before each request.
    assert sorted(_gets(daemon)) == ["block", "block", "me", *["page"] * 4]


def test_with_no_time_left_nothing_is_sent(
    daemon: Daemon, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    made = _sent(sender)
    with monkeypatch.context() as patch:
        patch.setattr(write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S + 0.5)
        _refused(daemon, _undo(daemon, made["write_id"]), "busy")

    _off(daemon, _undo(daemon, made["write_id"]), made)


def test_the_delete_is_not_begun_where_the_reads_before_it_took_its_time(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The page, the block and who the daemon is: 1.8 s of the 2.5 the call has, each begun
    with the time for it, and less left than a DELETE takes."""
    made = _sent(sender)
    fake.slow("GET", lambda: time.sleep(0.6))
    monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S + 2.5)

    said = _refused(daemon, _undo(daemon, made["write_id"]), "busy")

    assert "to take the file off the page" in said and fake.block_ids(P1) == [made["block_id"]]


# -- who may, and where ----------------------------------------------------------------------


def test_a_profile_that_sends_no_file_may_take_one_off(
    daemon: Daemon, sender: Any  # noqa: F811
) -> None:
    made = _sent(sender)

    _off(daemon, _undo(daemon, made["write_id"], profile="editor"), made)


@pytest.mark.parametrize("level", ["comment", "delete"])
def test_without_the_right_to_write_there_the_file_stays(
    daemon: Daemon, fake: FakeNotion, sender: Any, level: str  # noqa: F811
) -> None:
    made = _sent(sender)
    daemon.profiles_path.write_text(
        PROFILES + f'\n[profiles.other]\n{level} = ["example_db"]\nwrite = ["other_db"]\n')

    _refused(daemon, _undo(daemon, made["write_id"], profile="other"), "forbidden")
    assert fake.block_ids(P1) == [made["block_id"]]


def test_a_page_moved_out_of_the_profile_keeps_its_file(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made = _sent(sender)
    fake.page(P1)["parent"] = {"type": "data_source_id", "data_source_id": DS_OTHER}

    _refused(daemon, _undo(daemon, made["write_id"]), "forbidden")
    assert fake.block_ids(P1) == [made["block_id"]]


def test_a_page_in_the_trash_is_restored_first(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made = _sent(sender)
    fake.trash(P1)

    assert "restore it first" in _refused(daemon, _undo(daemon, made["write_id"]),
                                          "invalid_value")
    fake.restore(P1)
    _off(daemon, _undo(daemon, made["write_id"]), made)


# -- a lost answer ---------------------------------------------------------------------------


@pytest.mark.parametrize("landed", [True, False])
def test_a_lost_answer_to_the_delete_is_looked_into(
    daemon: Daemon, fake: FakeNotion, sender: Any, landed: bool  # noqa: F811
) -> None:
    made = _sent(sender)
    fake.fail("/blocks/", 503, times=1, applied=landed, method="DELETE")

    answer = _undo(daemon, made["write_id"])

    _off(daemon, answer, made)
    assert len(daemon.sent()) == (1 if landed else 2)


def _settled_by_the_next(daemon: Daemon, fake: FakeNotion, made: dict[str, Any],
                         answer: dict[str, Any], landed: bool) -> None:
    """The call whose first DELETE lost its answer says that it may have landed, and the
    next revert tells whether it did: late, once the call had ended, or never."""
    may_have_landed(answer)
    assert f"revert write {made['write_id']} again" in answer["error"]
    for nothing in ("nothing was written", "nothing to revert"):
        assert nothing not in answer["error"], answer
    lost = daemon.writes()[-1]
    assert (lost["id"], lost["state"]) == (answer["write_id"], "unknown")
    assert fake.block_ids(P1) == [made["block_id"]]

    if landed:
        fake._trash_block(made["block_id"])
    again = _undo(daemon, made["write_id"])

    _off(daemon, again, made)
    assert again["write_id"] == lost["id"] and len(daemon.writes()) == 2
    assert len(daemon.sent()) == (0 if landed else 1)


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize(("status", "said"), [
    (503, "twice"), (400, "HTTP 400"), (403, "HTTP 403"), (429, "rate_limited"),
])
def test_a_second_delete_that_fails_does_not_say_that_the_first_made_nothing(
    daemon: Daemon, fake: FakeNotion, sender: Any,  # noqa: F811
    status: int, said: str, landed: bool
) -> None:
    made = _sent(sender)
    fake.fail("/blocks/", 503, times=1, method="DELETE")
    fake.fail("/blocks/", status, times=99, method="DELETE")

    answer = _undo(daemon, made["write_id"])
    fake.clear_failures()

    assert said in answer["error"] and "not in the trash when last read" in answer["error"]
    assert len(daemon.sent()) > 1
    _settled_by_the_next(daemon, fake, made, answer, landed)


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize("times", [1, 99], ids=["once", "to the last"])
def test_a_block_not_to_be_read_before_the_second_delete_is_not_said_to_leave_nothing(
    daemon: Daemon, fake: FakeNotion, sender: Any, times: int, landed: bool  # noqa: F811
) -> None:
    """Read before the first DELETE and after its lost answer, and not before the second."""
    made = _sent(sender)
    fake.fail("/blocks/", 503, times=1, method="DELETE")
    fake.fail("/blocks/", 404, times=times, after=2, method="GET", code="object_not_found")

    answer = _undo(daemon, made["write_id"])
    fake.clear_failures()

    assert "cannot be read by the integration" in answer["error"]
    # Said only of a block that was read.
    assert ("when last read" in answer["error"]) is (times == 1)
    assert len(daemon.sent()) == 1
    _settled_by_the_next(daemon, fake, made, answer, landed)


def _no_time(patch: pytest.MonkeyPatch) -> None:
    patch.setattr(write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S)


@pytest.mark.parametrize("landed", [True, False])
@pytest.mark.parametrize(("stop", "said"), [
    ("caption", "has a caption now"), ("time", "no time left"), ("page", "other_db"),
])
def test_a_look_that_stops_the_second_delete_does_not_say_that_the_first_made_nothing(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    stop: str, said: str, landed: bool
) -> None:
    """The first lost its answer and may land yet, after the call has ended."""
    made = _sent(sender)
    shown = _block(fake, made["block_id"])
    parent = fake.page(P1)["parent"]
    with monkeypatch.context() as patch:
        stops: dict[str, Callable[[], None]] = {
            "caption": lambda: _captioned(fake, shown),
            "time": lambda: _no_time(patch),
            "page": lambda: fake.page(P1).update(
                parent={"type": "data_source_id", "data_source_id": DS_OTHER}),
        }
        fake.fail("/blocks/", 503, times=1, method="DELETE", then=stops[stop])
        answer = _undo(daemon, made["write_id"])

    assert said in answer["error"] and "not in the trash when last read" in answer["error"]
    assert len(daemon.sent()) == 1
    fake.page(P1)["parent"] = parent
    shown[shown["type"]]["caption"] = []
    _settled_by_the_next(daemon, fake, made, answer, landed)


def _unknown(daemon: Daemon, fake: FakeNotion, made: dict[str, Any], landed: bool) -> int:
    """The row of a revert that lost the answer to its DELETE, `landed` or not, and could
    not read the block after."""
    fake.fail("/blocks/", 503, times=1, applied=landed, method="DELETE")
    fake.fail("/blocks/", 503, times=99, after=1, method="GET")
    answer = _undo(daemon, made["write_id"])
    fake.clear_failures()
    may_have_landed(answer)
    # The way on is the same call.
    assert f"revert write {made['write_id']} again" in answer["error"], answer
    row = daemon.writes()[-1]
    assert (row["id"], row["state"]) == (answer["write_id"], "unknown")
    return row["id"]


@pytest.mark.parametrize("landed", [True, False])
def test_a_revert_whose_outcome_is_unknown_is_settled_by_the_next(
    daemon: Daemon, fake: FakeNotion, sender: Any, landed: bool  # noqa: F811
) -> None:
    made = _sent(sender)
    lost = _unknown(daemon, fake, made, landed)
    tried = _undo(daemon, made["write_id"], dry_run=True)
    assert tried["ok"] is True and daemon.sent() == []
    assert daemon.writes()[1]["state"] == "unknown"
    # It does not say that a file off the page would be taken off it.
    assert ("off the page already" in tried["warning"]) is landed
    assert (f"write {lost}" in tried["warning"]) is landed
    assert "comments people left on its block go to the trash with it" in tried["warning"]

    answer = _undo(daemon, made["write_id"])

    _off(daemon, answer, made)
    # The row of that write goes on, and is done, whichever request did it.
    assert answer["write_id"] == lost and len(daemon.sent()) == (0 if landed else 1)
    assert [row["state"] for row in daemon.writes()] == ["done", "done", "dry_run"]


@pytest.mark.parametrize("fails", [
    {"status": 400}, {"status": 429, "retry_after": "1"}, {"status": 503},
], ids=["refused", "asked to wait", "lost"])
def test_a_revert_sent_again_that_fails_leaves_the_one_before_it_unknown(
    daemon: Daemon, fake: FakeNotion, sender: Any, fails: dict[str, Any]  # noqa: F811
) -> None:
    """The DELETE of the first call comes to the page once the second one has ended."""
    made = _sent(sender)
    lost = _unknown(daemon, fake, made, landed=False)
    fake.fail("/blocks/", times=99, method="DELETE", **fails)

    answer = _undo(daemon, made["write_id"])

    fake.clear_failures()
    may_have_landed(answer)
    assert answer["write_id"] == lost, answer
    assert f"revert write {made['write_id']} again" in answer["error"]
    assert [row["state"] for row in daemon.writes()] == ["done", "unknown"]
    fake._trash_block(made["block_id"])
    settled = _undo(daemon, made["write_id"])
    _off(daemon, settled, made)
    assert settled["write_id"] == lost and daemon.sent() == []


@pytest.mark.parametrize("fails", [
    {"status": 400}, {"status": 429, "retry_after": "1"},
], ids=["refused", "asked to wait"])
def test_a_page_trashed_as_a_revert_is_sent_again_leaves_the_one_before_it_unknown(
    daemon: Daemon, fake: FakeNotion, sender: Any, fails: dict[str, Any]  # noqa: F811
) -> None:
    """The look at what became of the first DELETE is refused, for the page is in the trash:
    that does not end `failed` a write whose request may land yet."""
    made = _sent(sender)
    lost = _unknown(daemon, fake, made, landed=False)

    def trashed() -> None:
        fake.trash(P1)
        fake.fail("/blocks/", 404, times=99, method="GET", code="object_not_found")

    fake.fail("/blocks/", times=1, method="DELETE", then=trashed, **fails)

    answer = _undo(daemon, made["write_id"])

    may_have_landed(answer)
    assert answer["write_id"] == lost, answer
    assert [row["state"] for row in daemon.writes()] == ["done", "unknown"]


def test_a_revert_that_lands_as_the_one_after_it_waits_is_told_by_that_one(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The DELETE of the first call comes to the page while Notion asks the second to wait."""
    made = _sent(sender)
    lost = _unknown(daemon, fake, made, landed=False)
    fake.fail("/blocks/", 429, times=1, retry_after="1", method="DELETE",
              then=lambda: fake._trash_block(made["block_id"]))

    answer = _undo(daemon, made["write_id"])

    _off(daemon, answer, made)
    assert answer["write_id"] == lost and len(daemon.sent()) == 1


def test_a_revert_sent_again_is_pending_and_lost_at_a_time_of_its_own(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made = _sent(sender)
    lost = _unknown(daemon, fake, made, landed=False)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET finished_at = created_at WHERE id = ?", (lost,))
    seen: list[dict[str, Any]] = []
    fake.slow("DELETE", lambda: seen.append(daemon.writes()[-1]))
    fake.fail("/blocks/", 503, times=99, method="DELETE")

    may_have_landed(_undo(daemon, made["write_id"]))

    fake.clear_failures()
    assert {(row["id"], row["state"], row["reason"]) for row in seen} == {(lost, "pending", None)}
    row = daemon.writes()[-1]
    assert (row["id"], row["state"]) == (lost, "unknown")
    assert row["finished_at"] > row["created_at"]


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_page_that_cannot_be_read_any_more_does_not_say_that_the_file_is_off_it(
    daemon: Daemon, fake: FakeNotion, sender: Any, dry_run: bool  # noqa: F811
) -> None:
    """The integration loses its access between the read of the page and that of the block:
    Notion answers as for a block that is not there."""
    made = _sent(sender)
    lost = _unknown(daemon, fake, made, landed=False)
    fake.fail("/blocks/", 404, times=9, method="GET", code="object_not_found")
    fake.fail(f"/pages/{P1}$", 404, times=9, after=1, method="GET", code="object_not_found")

    answer = _undo(daemon, made["write_id"], dry_run=dry_run)

    fake.clear_failures()
    assert answer["ok"] is False and daemon.sent() == [], answer
    assert daemon.writes()[1]["state"] == "unknown"
    assert fake.block_ids(P1) == [made["block_id"]]
    settled = _undo(daemon, made["write_id"])
    _off(daemon, settled, made)
    assert settled["write_id"] == lost


def test_a_page_put_in_the_trash_while_notion_asked_to_wait_keeps_its_file(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made = _sent(sender)
    fake.fail("/blocks/", 429, times=1, retry_after="1", method="DELETE",
              then=lambda: fake.trash(P1))

    answer = _undo(daemon, made["write_id"])

    assert answer["code"] == "invalid_value" and "restore it first" in answer["error"], answer
    assert len(daemon.sent()) == 1 and daemon.writes()[0]["reverted_by"] is None


def test_the_comments_on_the_block_are_said_to_go_with_it(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Whether there are any is not asked of Notion."""
    made = _sent(sender)

    said = [_undo(daemon, made["write_id"], dry_run=dry_run)["warning"]
            for dry_run in (True, False)]

    for warning in said:
        assert "comments people left on its block go to the trash with it" in warning
        assert "storage" in warning


def test_what_is_read_and_sent_to_take_a_file_off(
    daemon: Daemon, sender: Any  # noqa: F811
) -> None:
    made = _sent(sender)

    _off(daemon, _undo(daemon, made["write_id"]), made)

    # The page once more right before the request.
    assert sorted(_gets(daemon)) == ["block", "me", "page", "page"] and len(daemon.sent()) == 1


def test_a_revert_refused_leaves_the_one_before_it_unknown(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The DELETE of the one before may land yet: only a revert that sends its own, or finds
    the file off the page, tells what became of it."""
    made = _sent(sender)
    lost = _unknown(daemon, fake, made, landed=False)
    _captioned(fake, _block(fake, made["block_id"]))

    error = _refused(daemon, _undo(daemon, made["write_id"]), "version_conflict")

    assert "nothing was written by this call" in error
    _attached, before, refused = daemon.writes()
    assert (before["id"], before["state"], refused["state"]) == (lost, "unknown", "refused")
    fake._trash_block(made["block_id"])
    answer = _undo(daemon, made["write_id"])
    _off(daemon, answer, made)
    assert answer["write_id"] == lost and daemon.sent() == []


def _there_for_now(answer: dict[str, Any], made: dict[str, Any], lost: int) -> bool:
    """Whether the answer is that of a file there since the write that answered `made`, which
    the revert `lost`, its outcome not known, may yet take off."""
    said = answer.get("warning", "")
    return ((answer["ok"], answer["created"]) == (True, False)
            and f"the outcome of write {lost}" in said and "may still land" in said
            and "attach_file again later" in said and f"revert write {made['write_id']}" in said
            and "where that is refused, take the file off by hand" in said)


def _left(daemon: Daemon, write_id: int, state: str) -> None:
    """The write, its outcome not known, as left `pending`, or `failed` by a bug of ours once
    its request went."""
    reason = landed_then_failed(RuntimeError()) if state == "failed" else None
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = ?, reason = ? WHERE id = ?",
                            (state, reason, write_id))


LEFT_OPEN = pytest.mark.parametrize("state", ["unknown", "pending", "failed"])


@LEFT_OPEN
def test_a_file_whose_revert_may_still_land_is_said_to_be_there_for_now(
    daemon: Daemon, fake: FakeNotion, sender: Any, state: str  # noqa: F811
) -> None:
    made = _sent(sender)
    lost = _unknown(daemon, fake, made, landed=False)
    _left(daemon, lost, state)

    for dry_run in (True, False):
        answer, asked = _again(daemon, sender, dry_run=dry_run)
        assert _there_for_now(answer, made, lost) and not asked, answer
        assert answer["block_id"] == made["block_id"] and daemon.sent() == []
    assert daemon.writes()[1]["state"] == state

    daemon.client.delete_block(made["block_id"])  # it lands
    anew, asked = _again(daemon, sender)
    assert (anew["created"], asked) == (True, True) and "warning" not in anew
    assert fake.block_ids(P1) == [anew["block_id"]]
    assert _again(daemon, sender) == ({**anew, "created": False}, False)


@pytest.mark.parametrize("landed", [True, False])
def test_a_daemon_stopped_as_it_took_the_file_off_is_followed_by_one_that_settles_it(
    daemon: Daemon, fake: FakeNotion, sender: Any, stopped_at: Any, landed: bool  # noqa: F811
) -> None:
    made = _sent(sender)
    start = stopped_at("DELETE")
    if not landed:
        fake.fail("/blocks/", 400, times=1, method="DELETE")
    _undo(daemon, made["write_id"])
    after = start()
    lost = after.writes()[-1]
    assert (lost["op"], lost["state"], lost["reason"]) == ("revert", "unknown", "daemon_stopped")

    answer = _undo(after, made["write_id"])

    _off(after, answer, made)
    assert len(after.sent()) == (0 if landed else 1)


def test_a_bug_of_ours_once_the_file_is_off_is_settled_by_the_next(
    daemon: Daemon, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    def broken(*_args: Any, **_named: Any) -> None:
        raise RuntimeError("a bug")

    made = _sent(sender)
    with monkeypatch.context() as patch:
        patch.setattr(attach_revert, "then_queued", broken)
        answer = _undo(daemon, made["write_id"])
    may_have_landed(answer)
    assert f"revert write {made['write_id']} again" in answer["error"]
    lost = daemon.writes()[-1]["id"]
    # The revert of that revert says the same.
    said = _refused(daemon, _undo(daemon, lost), "invalid_value")
    assert f"revert write {made['write_id']} again" in said

    _off(daemon, _undo(daemon, made["write_id"]), made)


@pytest.mark.parametrize("landed", [True, False])
def test_a_bug_of_ours_as_the_revert_before_is_settled_says_what_may_have_landed(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    landed: bool
) -> None:
    """The file off the page, this call takes up the row of the revert before, whose request
    did it. Still on it, the look at the block breaks before that row is touched: this call
    has written nothing, and the one before stays unknown."""
    def broken(*_args: Any, **_named: Any) -> None:
        raise RuntimeError("a bug")

    made = _sent(sender)
    lost = _unknown(daemon, fake, made, landed)
    with monkeypatch.context() as patch:
        patch.setattr(attach_revert, "then_queued" if landed else "_as_it_was", broken)
        answer = _undo(daemon, made["write_id"])

    before = daemon.writes()[1]
    assert daemon.sent() == [] and (before["id"], before["state"]) == (lost, "unknown")
    if landed:
        may_have_landed(answer)
        assert answer["write_id"] == lost
    else:
        assert answer["code"] == "internal_error", answer
        assert "nothing was written by this call" in answer["error"]
        assert answer["write_id"] != lost
    _off(daemon, _undo(daemon, made["write_id"]), made)


def test_a_database_that_fails_at_any_step_leaves_an_honest_answer_and_the_way_on(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    made = _sent(sender)
    said: list[str] = []

    def undo() -> dict[str, Any]:
        answer = _undo(daemon, made["write_id"])
        said.append(answer["error"])
        return answer

    assert_honest_at_every_step(daemon, FailingDatabase(monkeypatch), undo,
                                lambda: fake.block_ids(P1))

    assert f"revert write {made['write_id']} again" in said[-1]
    _off(daemon, _undo(daemon, made["write_id"]), made)


# -- once and again --------------------------------------------------------------------------


def test_a_file_put_there_and_taken_off_again_and_again_is_there_once_or_not_at_all(
    daemon: Daemon, fake: FakeNotion, folder: Path  # noqa: F811
) -> None:
    seen = set()
    for _time in range(2):
        made = _payload(_attach(daemon, folder / "q3.pdf"))
        assert made["created"] is True and fake.block_ids(P1) == [made["block_id"]]
        seen.add(made["write_id"])
        _off(daemon, _payload(_revert(daemon, made["write_id"])), made)
        assert fake.block_ids(P1) == []
    assert len(seen) == 2


def test_a_file_whose_write_was_reverted_is_put_there_anew_whatever_became_of_its_block(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """A person took the block out of the trash. Its write is reverted and has no revert
    any more: to answer it would leave the caller with none."""
    first = _sent(sender)
    _undo(daemon, first["write_id"])
    daemon.client.update_block(first["block_id"], {"in_trash": False})

    second, asked = _again(daemon, sender)

    assert (second["created"], asked) == (True, True)
    assert second["write_id"] != first["write_id"]
    _off(daemon, _undo(daemon, second["write_id"]), second)
    assert fake.block_ids(P1) == [first["block_id"]]


def test_a_revert_made_again_is_refused_and_says_how_to_put_the_file_back(
    daemon: Daemon, sender: Any  # noqa: F811
) -> None:
    made = _sent(sender)
    undone = _undo(daemon, made["write_id"])

    said = _refused(daemon, _undo(daemon, made["write_id"]), "invalid_value")

    assert f"already reverted by write {undone['write_id']}" in said
    assert "attach_file" in said and "revert that one" not in said


def test_the_revert_has_no_revert_and_says_how_to_put_the_file_back(
    daemon: Daemon, fake: FakeNotion, folder: Path  # noqa: F811
) -> None:
    made = _payload(_attach(daemon, folder / "q3.pdf"))
    undone = _payload(_revert(daemon, made["write_id"]))
    daemon.mark = len(fake.requests)

    said = _refusal(_revert(daemon, undone["write_id"]))

    assert said.startswith("invalid_value: ") and "attach_file" in said
    # Nothing of what is said of the reverts of other writes of a body.
    assert "delete_blocks" not in said and "partly" not in said
    assert daemon.requests() == []


def test_a_revert_that_failed_is_not_reverted_nor_taken_up_by_its_own_id(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made = _sent(sender)
    fake.fail("/blocks/", 400, times=1, method="DELETE")
    failed = _undo(daemon, made["write_id"])
    assert (failed["code"], daemon.writes()[-1]["state"]) == ("notion_error", "failed")

    said = _refused(daemon, _undo(daemon, failed["write_id"]), "invalid_value")

    assert f"write {failed['write_id']} is failed" in said and "partly" not in said
    assert fake.block_ids(P1) == [made["block_id"]]
    _off(daemon, _undo(daemon, made["write_id"]), made)


def test_a_revert_of_a_revert_whose_outcome_is_unknown_says_which_call_settles_it(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made = _sent(sender)
    lost = _unknown(daemon, fake, made, landed=True)

    said = _refused(daemon, _undo(daemon, lost), "invalid_value")

    assert f"revert write {made['write_id']} again" in said


@pytest.mark.parametrize("landed", [True, False])
def test_a_file_whose_write_is_unknown_is_sent_again_and_that_write_reverted(
    daemon: Daemon, fake: FakeNotion, sender: Any, landed: bool  # noqa: F811
) -> None:
    row = _lost(daemon, fake, sender, landed=landed)
    daemon.mark = len(fake.requests)

    said = _refused(daemon, _undo(daemon, row["id"]), "invalid_value")

    assert "attach_file the same file again" in said and "revert the write" in said
    # As it says.
    made, _ = _again(daemon, sender)
    assert made["ok"] is True and len(fake.block_ids(P1)) == 1
    _off(daemon, _undo(daemon, made["write_id"]), made)
    assert fake.block_ids(P1) == []


def test_a_file_that_was_still_on_its_way_put_nothing_there_to_revert(
    daemon: Daemon, fake: FakeNotion, sender: Any, stopped_at: Any  # noqa: F811
) -> None:
    """The daemon stopped as it uploaded the file: no request to the page had gone."""
    start = stopped_at("POST")
    fake.fail("/send$", 400, times=1)  # nothing more came of the call that died there
    _sent(sender)
    after = start()
    [row] = after.writes()
    assert row["state"] == "unknown"

    for dry_run in (True, False):
        said = _refused(after, _undo(after, row["id"], dry_run=dry_run), "invalid_value")

        assert f"write {row['id']} put nothing on the page" in said and "nothing to revert" in said
        assert "may have landed" not in said and "attach_file" not in said


def test_a_write_past_the_keep_of_the_journal_has_no_revert(
    daemon: Daemon, sender: Any  # noqa: F811
) -> None:
    made = _sent(sender)
    trim_past_keep(daemon.conn, "2100-01-01T00:00:00.000Z", "2100-01-01T00:00:00.000Z")

    assert "writes_keep_days" in _refused(daemon, _undo(daemon, made["write_id"]),
                                          "invalid_value")
