"""The same file sent to the same files property again: one file there, whatever became of
the calls before, and those of other people as they were.

As `test_attach_file_repeat`, of a property: what tells the file from another there is the
path of its link, kept as a hash in the row of the write, and where that cannot tell, the
call writes nothing. Every id, name and value is invented.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import pytest
from daemon import P1, Daemon, reopen
from fake_notion import FILES_HOST, FakeNotion
from support import link_hash
from test_attach_file import _uploads, folder, sender  # noqa: F401 - fixtures
from test_attach_file_property import (  # noqa: F401 - a fixture
    FIELD,
    TO_PAGE,
    _by_hand,
    _files,
    _links_of_the_last_read,
    _names,
    _patched,
    _put,
)
from test_attach_file_repeat import _again, _block, _gets, _kept
from test_attach_file_repeat import _lost as _lost_in_body
from test_server_write import Session, _config, _payload, _session

from trove import db, write_protocol
from trove.sync import page_write
from trove.sync.write_journal import Failed, trim_past_keep

LATE = "2100-01-01T00:00:00.000Z"
# Another file under the same name: the report of the week after.
OTHER = b"%PDF-1.7 of the week after\n"


def _there(answer: dict[str, Any], made: dict[str, Any]) -> bool:
    """Whether the answer is that of a file there since the write that answered `made`."""
    return answer == {"ok": True, "write_id": made["write_id"], "created": False,
                      "property": FIELD}


def _by_its_name(answer: dict[str, Any], write_id: int, *, created: bool = False) -> bool:
    """Whether the answer is that of a file there that is known by its name alone: the look
    for that of the write `write_id` found it, and a person may have put it there. `created`:
    the look of the call that sent it."""
    said = answer.get("warning", "")
    return ((answer["ok"], answer["created"]) == (True, created)
            and f"the file of write {write_id} is known by its name alone" in said
            and "it was not there under that name before that write" in said
            and "a person may have put it there" in said
            and f"the revert of write {write_id} does not take it out" in said)


def _new_format(fake: FakeNotion) -> None:
    """Notion spells the path of each link anew."""
    for one in _files(fake):
        path = urlsplit(one["file"]["url"]).path
        one["file"]["url"] = f"{FILES_HOST}/v2{path}"


def _nothing_sent(daemon: Daemon, answer: dict[str, Any], asked: bool, code: str) -> str:
    assert (answer["code"], asked, daemon.sent()) == (code, False, []), answer
    return answer["error"]


def test_the_journal_answers_nothing_a_repeat_alone_reads(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The hashes the same file is known by stay in the row, and are no use to who reads it."""
    made, _ = _put(daemon, sender)
    _lost(daemon, fake, sender, landed=False, data=OTHER)
    first, last = map(_kept, daemon.writes())
    assert "path_hash" in first and "namesakes" in last

    async def body(s: Session) -> Any:
        return await s.call("list_writes")

    rows = _payload(_session(_config(daemon), body))["writes"]

    assert [row["after"] for row in rows] == [
        {key: held for key, held in kept.items() if key not in ("path_hash", "namesakes")}
        for kept in (last, first)]
    assert rows[1]["after"]["name"] == "q3.pdf" and rows[1]["id"] == made["write_id"]


def test_a_row_is_not_cut_for_the_length_of_what_is_not_answered(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Thirty files of its name were there: their hashes alone pass the bound of the list."""
    _files(fake).extend(_by_hand("q3.pdf", n) for n in range(30))
    row = _lost(daemon, fake, sender, landed=False)
    assert len(row["after_json"]) > write_protocol.WRITE_VALUE_CHARS_MAX

    async def body(s: Session) -> Any:
        return await s.call("list_writes")

    [listed] = _payload(_session(_config(daemon), body))["writes"]

    assert listed["after"]["name"] == "q3.pdf" and "after_cut" not in listed


# -- a write whose outcome is known -----------------------------------------------------------


@pytest.mark.parametrize("since", ["nothing", "renamed", "a namesake", "past the keep"])
def test_a_file_already_there_is_not_put_there_twice(
    daemon: Daemon, fake: FakeNotion, sender: Any, since: str  # noqa: F811
) -> None:
    _files(fake).append(_by_hand())
    made, _ = _put(daemon, sender)
    if since == "renamed":
        _files(fake)[-1]["name"] = "third quarter.pdf"
    elif since == "a namesake":
        _files(fake).insert(0, _by_hand("q3.pdf", 5))
    elif since == "past the keep":
        assert trim_past_keep(daemon.conn, LATE, LATE) == 1
    before = _names(fake)

    answer, asked = _put(daemon, sender)

    assert _there(answer, made) and not asked, answer
    assert daemon.sent() == [] and _gets(daemon) == ["page"] and _names(fake) == before
    dry, _ = _put(daemon, sender, dry_run=True)
    assert dry["created"] is False and dry["beside"] == [
        name for name, one in zip(before, _files(fake), strict=True)
        if link_hash(one) != _kept(daemon.writes()[0])["path_hash"]]


def test_a_full_property_that_has_the_file_is_no_refusal(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    _files(fake).extend(_by_hand(f"{n}.pdf", n) for n in range(99))

    assert _there(_put(daemon, sender)[0], made)


@pytest.mark.parametrize("beside", ["nothing", "another file", "a namesake of another write"])
def test_a_file_a_person_removed_is_put_there_anew(
    daemon: Daemon, fake: FakeNotion, sender: Any, beside: str  # noqa: F811
) -> None:
    if beside == "another file":
        _files(fake).append(_by_hand())
    made, _ = _put(daemon, sender)
    ours = _files(fake)[-1]
    if beside == "a namesake of another write":
        assert _put(daemon, sender, OTHER)[0]["created"] is True
    _files(fake).remove(ours)
    left = list(_files(fake))

    answer, asked = _put(daemon, sender)

    assert (answer["created"], asked) == (True, True) and answer["write_id"] != made["write_id"]
    assert _files(fake)[:-1] == left and _names(fake)[-1] == "q3.pdf"
    assert _there(_put(daemon, sender)[0], answer)


def test_a_file_of_the_body_a_person_put_in_the_property_too_is_not_taken_for_one_unknown(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Of the name of ours, which was removed; its path is one the journal knows."""
    in_body, _ = _again(daemon, sender)
    assert _put(daemon, sender)[0]["created"] is True
    copied = {"name": "q3.pdf", "type": "file",
              "file": dict(_block(fake, in_body["block_id"])["pdf"]["file"])}
    _files(fake)[:] = [copied]

    answer, asked = _put(daemon, sender)

    assert (answer["ok"], answer.get("created"), asked) == (True, True, True), answer
    assert _names(fake) == ["q3.pdf", "q3.pdf"]
    assert link_hash(_files(fake)[0]) == link_hash(copied)


@pytest.mark.parametrize("since", ["the paths are spelled anew", "a person put one of the name"])
def test_a_file_that_cannot_be_told_from_a_namesake_is_not_put_beside_it(
    daemon: Daemon, fake: FakeNotion, sender: Any, since: str  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    if since == "the paths are spelled anew":
        _new_format(fake)
    else:
        _files(fake)[:] = [_by_hand("q3.pdf", 5)]
    held = list(_files(fake))

    said = _nothing_sent(daemon, *_put(daemon, sender), "version_conflict")
    assert f"write {made['write_id']}" in said and FIELD in said and "q3.pdf" in said
    assert "nothing was written" in said and "under another name" in said
    assert _put(daemon, sender, dry_run=True)[0]["code"] == "version_conflict"
    assert _files(fake) == held
    # The way on it names.
    assert _put(daemon, sender, name="q3 again.pdf")[0]["created"] is True


# -- a write that lost its answer ---------------------------------------------------------------


def _lost(daemon: Daemon, fake: FakeNotion, sender: Any, landed: bool,  # noqa: F811
          patched: int = 1, **changed: Any) -> dict[str, Any]:
    """The row of a call whose PATCH lost its answer, `landed` or not, and that could read
    nothing after it; `patched`: how many times it sent one, the last of them lost."""
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=landed)
    fake.fail("/file_uploads/[^/]+$", 503, times=99, method="GET")
    answer, _ = _put(daemon, sender, **changed)
    fake.clear_failures()
    row = daemon.writes()[-1]
    assert (answer["code"], row["state"]) == ("outcome_unknown", "unknown"), answer
    assert "takes out what was added since" in answer["error"], answer
    assert answer["write_id"] == row["id"] and _patched(daemon) == patched
    return row


def _lands_late(daemon: Daemon, fake: FakeNotion) -> None:
    """The PATCH that lost its answer comes to the page now."""
    body = [body for method, path, body, _ in fake.requests
            if method == "PATCH" and "/pages/" in path][-1]
    fake.last_links_only = False
    daemon.client.patch_page(P1, body)
    fake.last_links_only = True


BESIDE: dict[str, list[dict[str, Any]]] = {
    "alone": [], "a neighbour": [_by_hand()], "a namesake": [_by_hand("q3.pdf", 5)]}


@pytest.mark.parametrize("beside", BESIDE)
def test_a_lost_answer_is_looked_into_by_the_call_itself(
    daemon: Daemon, fake: FakeNotion, sender: Any, beside: str  # noqa: F811
) -> None:
    _files(fake).extend(json.loads(json.dumps(BESIDE[beside])))
    held = list(_files(fake))
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=True)

    answer, _ = _put(daemon, sender)

    *before, ours = _files(fake)
    assert before == held and answer["created"] is True and "not_as_asked" not in answer
    assert _patched(daemon) == 1 and answer["version"] == daemon.version(P1)
    kept = _kept(daemon.writes()[-1])
    assert kept["path_hash"] == link_hash(ours) and "namesakes" not in kept
    assert kept["by_name"] is True and _by_its_name(answer, answer["write_id"], created=True)
    for dry_run in (True, False):
        assert _by_its_name(_put(daemon, sender, dry_run=dry_run)[0], answer["write_id"])


def test_a_file_whose_name_notion_cut_is_found_after_a_lost_answer(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=True)

    answer, _ = _put(daemon, sender, name="q\u200b3.pdf")

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    assert _names(fake) == ["q3.pdf"] and _patched(daemon) == 1
    assert _kept(daemon.writes()[-1])["path_hash"] == link_hash(_files(fake)[-1])


def test_a_file_gone_after_a_lost_answer_is_named(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _files(fake).append(_by_hand())
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=True)
    fake.fail("/file_uploads/[^/]+$", 503, times=1, method="GET",
              then=lambda: _files(fake).pop(0))

    answer, _ = _put(daemon, sender)

    assert answer["not_as_asked"] == ["notes.pdf"], answer
    assert _by_its_name(answer, answer["write_id"], created=True), answer
    assert "is not as asked after the write: notes.pdf. " in answer["warning"], answer
    kept = _kept(daemon.writes()[-1])
    assert (kept["not_as_asked"], kept["by_name"]) == (["notes.pdf"], True)


@pytest.mark.parametrize("beside", BESIDE)
@pytest.mark.parametrize("landed", ["at once", "never", "late"])
def test_a_lost_answer_and_a_repeat_leave_one_new_file(
    daemon: Daemon, fake: FakeNotion, sender: Any, landed: str, beside: str  # noqa: F811
) -> None:
    _files(fake).extend(json.loads(json.dumps(BESIDE[beside])))
    held = list(_files(fake))
    row = _lost(daemon, fake, sender, landed == "at once")
    kept = _kept(row)
    assert kept["namesakes"] == [link_hash(one) for one in held if one["name"] == "q3.pdf"]
    if landed == "late":
        _lands_late(daemon, fake)

    answer, asked = _put(daemon, sender)

    *before, ours = _files(fake)
    found = landed != "never"
    assert before == held and ours["name"] == "q3.pdf" and not asked
    assert (answer["write_id"], answer["created"]) == (row["id"], landed == "never"), answer
    assert answer["version"] == daemon.version(P1) and answer["db_fresh"] is True
    assert _uploads(daemon) == ([("PATCH", P1)] if landed == "never" else [])
    [done] = daemon.writes()
    assert done["state"] == "done" and _kept(done) == {
        "name": "q3.pdf", "size": kept["size"], "property": "efil",
        "upload_id": kept["upload_id"], "path_hash": link_hash(ours),
        **({"by_name": True} if found else {})}
    assert _by_its_name(answer, row["id"]) is found
    once_more, _ = _put(daemon, sender)
    assert _by_its_name(once_more, row["id"]) if found else _there(once_more, answer)


def _in_place_of_ours(fake: FakeNotion, ours: str) -> None:
    """The file of the write is `ours`, and one of its name is there that is a person's."""
    if ours == "renamed":
        _files(fake)[-1]["name"] = "final.pdf"
        _files(fake).append(_by_hand("q3.pdf", 6))
    elif ours == "removed":
        _files(fake)[-1] = _by_hand("q3.pdf", 6)
    else:
        _files(fake).pop()
        _new_format(fake)


@pytest.mark.parametrize("kept", ["within the keep", "past the keep"])
@pytest.mark.parametrize("ours", ["renamed", "removed", "removed, the paths spelled anew"])
def test_a_file_a_person_put_in_place_of_ours_is_said_to_be_known_by_its_name_and_stays(
    daemon: Daemon, fake: FakeNotion, sender: Any, ours: str, kept: str  # noqa: F811
) -> None:
    """The answer of the write was lost, and nothing tells its file from the other one."""
    _files(fake).append(_by_hand("q3.pdf", 5))
    row = _lost(daemon, fake, sender, landed=True)
    _in_place_of_ours(fake, ours)
    held = json.loads(json.dumps(_files(fake)))
    assert _by_its_name(_put(daemon, sender, dry_run=True)[0], row["id"])

    first, asked = _put(daemon, sender)
    if kept == "past the keep":
        assert trim_past_keep(daemon.conn, LATE, LATE) > 0
    second, _ = _put(daemon, sender)
    dry, _ = _put(daemon, sender, dry_run=True)

    for answer in (first, second, dry):
        assert _by_its_name(answer, row["id"]), answer
    assert first["write_id"] == second["write_id"] == row["id"] and not asked
    daemon.mark = len(fake.requests)
    for dry_run in (True, False):
        undone = daemon.revert(row["id"], profile="sender", dry_run=dry_run)
        assert undone["ok"] is False and daemon.sent() == [], undone
        if kept == "within the keep":
            assert undone["code"] == "version_conflict" and "nothing was written" in undone["error"]
            assert "by its name alone" in undone["error"] and "by hand" in undone["error"]
    assert _files(fake) == held and daemon.writes()[0]["reverted_by"] is None


def test_a_file_known_by_its_name_is_not_taken_for_that_of_another_write(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Its path is one the journal knows: with the file of the other write gone, that one is
    put there anew, and is not refused for a namesake it cannot tell."""
    _lost(daemon, fake, sender, landed=True)
    _in_place_of_ours(fake, "removed")
    assert _put(daemon, sender)[0]["created"] is False
    assert _put(daemon, sender, OTHER)[0]["created"] is True
    _files(fake).pop()

    answer, _ = _put(daemon, sender, OTHER)

    assert answer["ok"] is True and answer["created"] is True, answer
    assert _names(fake) == ["q3.pdf", "q3.pdf"]


def test_the_list_put_there_again_is_of_a_new_read(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """What a person did since the lost request stays done; the page is read before the
    upload is asked about, so that one that lands between them is seen."""
    _files(fake).extend([_by_hand("one.pdf", 1), _by_hand("two.pdf", 2)])
    _lost(daemon, fake, sender, landed=False)
    _files(fake)[:] = [_files(fake)[1], _by_hand("three.pdf", 3)]

    answer, _ = _put(daemon, sender)

    assert answer["ok"] is True and _names(fake) == ["two.pdf", "three.pdf", "q3.pdf"]
    assert _gets(daemon) == ["page", "upload", "page", "upload", "page"]


def test_one_that_lands_while_notion_asks_to_wait_is_not_put_there_twice(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _files(fake).append(_by_hand())
    row = _lost(daemon, fake, sender, landed=False)
    fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH",
              then=lambda: _late_inside(fake))

    answer, _ = _put(daemon, sender)

    assert (answer["write_id"], answer["created"]) == (row["id"], False), answer
    assert _names(fake) == ["notes.pdf", "q3.pdf"]
    assert _by_its_name(answer, row["id"]) and _by_its_name(_put(daemon, sender)[0], row["id"])
    daemon.mark = len(fake.requests)
    assert daemon.revert(row["id"], profile="sender")["code"] == "version_conflict"
    assert daemon.sent() == [] and _names(fake) == ["notes.pdf", "q3.pdf"]


def test_a_list_refused_because_the_first_one_landed_is_known_by_its_name(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The first list comes to the page once Notion was asked of the upload for the last
    time: that of this call is refused, and the file is there."""
    row = _lost(daemon, fake, sender, landed=False)
    fake.fail(TO_PAGE, 400, times=1, method="PATCH", then=lambda: _lands_late(daemon, fake))

    answer, asked = _put(daemon, sender)

    assert _by_its_name(answer, row["id"]) and not asked, answer
    assert answer["write_id"] == row["id"] and _names(fake) == ["q3.pdf"]
    assert [write["state"] for write in daemon.writes()] == ["done"]


def test_one_that_lands_while_the_repeat_waits_its_turn_is_known_by_its_name(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The writes of properties before it take a while, and a person may act meanwhile."""
    row = _lost(daemon, fake, sender, landed=False)
    turn = daemon.client.write_turn
    real = turn.acquire

    def waited(*args: Any, **holder: Any) -> bool:
        _late_inside(fake)
        _in_place_of_ours(fake, "removed")
        return real(*args, **holder)

    with monkeypatch.context() as patch:
        patch.setattr(turn, "acquire", waited)
        answer, _ = _put(daemon, sender)

    assert _by_its_name(answer, row["id"]) and _patched(daemon) == 0, answer
    daemon.mark = len(fake.requests)
    assert daemon.revert(row["id"], profile="sender")["code"] == "version_conflict"
    assert daemon.sent() == [] and _files(fake) == [_by_hand("q3.pdf", 6)]


def _late_inside(fake: FakeNotion, which: int = 0) -> None:
    """The first PATCH, or the one at `which` of them, lands as the fake answers another."""
    body = [body for method, path, body, _ in fake.requests
            if method == "PATCH" and "/pages/" in path][which]
    fake.last_links_only = False
    fake._patch_page(P1, body)
    fake.last_links_only = True


def test_the_version_told_is_of_the_page_with_the_file_though_it_is_not_read_back(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The lost list lands as the repeat waits, and the last read of the page fails: the next
    write goes by the version the call answered."""
    _lost(daemon, fake, sender, landed=False)
    fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH",
              then=lambda: _late_inside(fake))
    fake.fail(TO_PAGE, 404, times=99, method="GET", after=4, code="object_not_found")
    answer, _ = _put(daemon, sender)
    fake.clear_failures()
    assert (answer["ok"], answer["db_fresh"]) == (True, False), answer
    assert _names(fake) == ["q3.pdf"]

    written = daemon.call(op="update_page", profile="sender", page_id=P1,
                          expected_version=answer["version"], properties={"Amount": 7})

    assert written["ok"] is True, written


@pytest.mark.parametrize("since", ["as Notion asks to wait", "between two calls"])
def test_a_namesake_put_there_before_the_list_went_last_is_told_from_the_file(
    daemon: Daemon, fake: FakeNotion, sender: Any, since: str  # noqa: F811
) -> None:
    """The row keeps those of its name as the list that lost its answer was made."""
    def person() -> None:
        _files(fake).append(_by_hand("q3.pdf", 5))
        fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=True)

    if since == "between two calls":
        _lost(daemon, fake, sender, landed=False)
        person()
    else:
        fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH", then=person)

    answer, _ = _put(daemon, sender)

    assert _by_its_name(answer, answer["write_id"], created=True), answer
    assert _names(fake) == ["q3.pdf", "q3.pdf"]
    assert _kept(daemon.writes()[0])["path_hash"] == link_hash(_files(fake)[-1])


def test_a_file_there_before_another_write_that_lost_its_answer_is_not_of_that_one(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    first = _lost(daemon, fake, sender, landed=True)
    _lost(daemon, fake, sender, landed=False, data=OTHER)

    answer, _ = _put(daemon, sender)

    assert _by_its_name(answer, first["id"]) and answer["write_id"] == first["id"], answer


def test_the_list_does_not_go_again_without_the_time_to_read_the_page_after_it(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """There is time for the request and one read, and two are needed."""
    _lost(daemon, fake, sender, landed=False)
    left = write_protocol.call_seconds(gets=1, patches=1) + write_protocol.GET_COST_S / 2
    monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S + left)

    answer, _ = _put(daemon, sender)

    assert (answer["code"], _patched(daemon)) == ("busy", 0), answer


def test_the_row_of_an_upload_that_ran_out_keeps_nothing_of_the_files_beside_it(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _files(fake).append(_by_hand("q3.pdf", 5))
    assert "namesakes" in _kept(_lost(daemon, fake, sender, landed=False))
    fake.date = lambda: datetime.now(UTC) + timedelta(hours=2)

    answer, _ = _put(daemon, sender)

    assert answer["created"] is True, answer
    before = daemon.writes()[0]
    assert before["reason"] == "not_landed" and "namesakes" not in _kept(before)


def _gone(fake: FakeNotion) -> None:
    _files(fake).pop()


def _another(fake: FakeNotion) -> None:
    _files(fake).append(_by_hand("q3.pdf", 6))


@pytest.mark.parametrize(("since", "said"), [
    (_gone, "renamed or removed"), (_another, "more than one")])
def test_a_file_that_landed_and_cannot_be_told_leaves_the_outcome_unknown(
    daemon: Daemon, fake: FakeNotion, sender: Any,  # noqa: F811
    since: Callable[[FakeNotion], None], said: str
) -> None:
    _files(fake).append(_by_hand("q3.pdf", 5))
    row = _lost(daemon, fake, sender, landed=True)
    since(fake)
    held = list(_files(fake))

    for _ in range(2):
        error = _nothing_sent(daemon, *_put(daemon, sender), "outcome_unknown")
        assert said in error and "under another name" in error
    assert _files(fake) == held and daemon.writes()[0]["state"] == "unknown"
    assert daemon.writes()[0]["id"] == row["id"]


@pytest.mark.parametrize("refused", ["at once", "once Notion asked to wait"])
def test_a_namesake_of_the_first_list_put_back_since_is_not_taken_for_the_file(
    daemon: Daemon, fake: FakeNotion, sender: Any, refused: str  # noqa: F811
) -> None:
    """A person put another file of its name in place of the one the first list held, and the
    list sent again was refused. Then the person takes that back, the first list lands, and
    the file of the write is removed."""
    held, since = _by_hand("q3.pdf", 5), _by_hand("q3.pdf", 6)
    _files(fake).append(held)
    row = _lost(daemon, fake, sender, landed=False)
    _files(fake)[:] = [since]
    if refused != "at once":
        fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH")
    fake.fail(TO_PAGE, 400, times=1, method="PATCH", code="validation_error")
    assert _put(daemon, sender)[0]["code"] == "outcome_unknown"
    _files(fake)[:] = [held]
    _late_inside(fake)
    assert _names(fake) == ["q3.pdf", "q3.pdf"]
    _gone(fake)

    error = _nothing_sent(daemon, *_put(daemon, sender), "outcome_unknown")

    assert "renamed or removed" in error and _files(fake) == [held]
    [still] = daemon.writes()
    assert (still["id"], still["state"]) == (row["id"], "unknown")
    assert _kept(still)["namesakes"] == [link_hash(held), link_hash(since)]


@pytest.mark.parametrize("lost", ["once", "twice"])
def test_a_namesake_of_a_list_that_notion_asked_to_wait_with_is_not_taken_for_the_file(
    daemon: Daemon, fake: FakeNotion, sender: Any, lost: str  # noqa: F811
) -> None:
    """A person put another file of its name in place of the one held as the call began, while
    that call waited; the list it sent then lost its answer, and where `lost` twice, so did
    that of a second call. The last list lands, the person takes the first file back and
    removes the other two."""
    held, since = _by_hand("q3.pdf", 5), _by_hand("q3.pdf", 6)
    _files(fake).append(held)

    def swapped() -> None:
        _files(fake)[:] = [since]

    fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH", then=swapped)
    row = _lost(daemon, fake, sender, landed=False, patched=2)
    if lost == "twice":
        fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=False)
        assert _put(daemon, sender)[0]["code"] == "outcome_unknown"
        fake.clear_failures()
    _late_inside(fake, -1)
    assert _names(fake) == ["q3.pdf", "q3.pdf"]
    _files(fake)[:] = [held]

    error = _nothing_sent(daemon, *_put(daemon, sender), "outcome_unknown")

    assert "renamed or removed" in error and _files(fake) == [held]
    [still] = daemon.writes()
    assert (still["id"], still["state"]) == (row["id"], "unknown")
    assert _kept(still)["namesakes"] == [link_hash(held), link_hash(since)]


def test_a_namesake_of_a_repeat_that_notion_asked_to_wait_is_not_taken_for_the_file(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Each list of the second call held another file of the name than the first call's did. The
    person takes the first one back, the first list lands, and the person puts the one the
    second call found in place of both."""
    held, found, since = (_by_hand("q3.pdf", n) for n in (5, 6, 7))
    _files(fake).append(held)
    row = _lost(daemon, fake, sender, landed=False)
    _files(fake)[:] = [found]

    def swapped() -> None:
        _files(fake)[:] = [since]

    fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH", then=swapped)
    fake.fail(TO_PAGE, 400, times=1, method="PATCH", code="validation_error")
    assert _put(daemon, sender)[0]["code"] == "outcome_unknown"
    _files(fake)[:] = [held]
    _late_inside(fake)
    assert _names(fake) == ["q3.pdf", "q3.pdf"]
    _files(fake)[:] = [found]

    error = _nothing_sent(daemon, *_put(daemon, sender), "outcome_unknown")

    assert "renamed or removed" in error and _files(fake) == [found]
    [still] = daemon.writes()
    assert (still["id"], still["state"]) == (row["id"], "unknown")
    assert _kept(still)["namesakes"] == [link_hash(one) for one in (held, found, since)]


def test_two_writes_of_one_name_without_an_outcome_are_not_taken_for_each_other(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The file there is of one of them, and nothing tells of which."""
    _lost(daemon, fake, sender, landed=False)
    other = _lost(daemon, fake, sender, landed=True, data=OTHER)

    error = _nothing_sent(daemon, *_put(daemon, sender, data=OTHER),
                          "outcome_unknown")

    assert f"write {other['id']}" in error and _names(fake) == ["q3.pdf"]


def test_two_writes_of_names_an_upload_has_alike_each_find_their_own_file(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """A property keeps the name as sent: `a b.pdf` there is never `a_b.pdf`."""
    names = ("a b.pdf", "a_b.pdf")
    rows = [_lost(daemon, fake, sender, landed=True, name=name) for name in names]

    for name, row in zip(names, rows, strict=True):
        answer, asked = _put(daemon, sender, name=name)
        assert (answer["ok"], answer["write_id"], asked) == (True, row["id"], False), answer
    assert _names(fake) == list(names)


def _opened_and_lost(daemon: Daemon, row: dict[str, Any], before: dict[str, Any],
                     lost_s: float | None) -> None:
    """The write of `row` lost its answer `lost_s` seconds before that of `before` was
    opened; None: no time of it is known."""
    opened = datetime.fromisoformat(before["created_at"])
    lost = None if lost_s is None else db.stamp(opened - timedelta(seconds=lost_s))
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET created_at = ?, finished_at = ? WHERE id = ?",
            (db.stamp(opened - timedelta(seconds=(lost_s or 0) + 60)), lost, row["id"]))


@pytest.mark.parametrize(("lost_s", "rival"), [(3600, False), (125, False), (60, True),
                                               (None, True)])
def test_a_write_that_lost_its_answer_long_before_is_not_the_one_whose_file_is_there(
    daemon: Daemon, fake: FakeNotion, sender: Any, lost_s: float | None, rival: bool  # noqa: F811
) -> None:
    """Its request had ended before that of ours began, and the file was not there then."""
    first = _lost(daemon, fake, sender, landed=False)
    ours = _lost(daemon, fake, sender, landed=True, data=OTHER)
    _opened_and_lost(daemon, first, ours, lost_s)

    answer, asked = _put(daemon, sender, data=OTHER)

    if rival:
        assert answer["code"] == "outcome_unknown" and f"write {first['id']}" in answer["error"]
    else:
        assert _by_its_name(answer, ours["id"]) and answer["write_id"] == ours["id"], answer
    assert not asked and _names(fake) == ["q3.pdf"] and _patched(daemon) == 0


def test_a_write_put_again_and_open_still_may_be_the_one_whose_file_is_there(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Its row keeps the end of the request before, of long ago."""
    first = _lost(daemon, fake, sender, landed=False)
    ours = _lost(daemon, fake, sender, landed=True, data=OTHER)
    _opened_and_lost(daemon, first, ours, 3600)
    reopen(daemon, first["id"])

    error = _nothing_sent(daemon, *_put(daemon, sender, data=OTHER), "outcome_unknown")

    assert f"write {first['id']}" in error and _names(fake) == ["q3.pdf"]


def test_a_write_begun_long_after_ours_may_be_the_one_whose_file_is_there(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Ours landed, a person removed it, and the file there is of the other."""
    ours = _lost(daemon, fake, sender, landed=True)
    _files(fake).clear()
    later = _lost(daemon, fake, sender, landed=True, data=OTHER)
    _opened_and_lost(daemon, ours, later, 3600)

    error = _nothing_sent(daemon, *_put(daemon, sender), "outcome_unknown")

    assert f"write {later['id']}" in error and _names(fake) == ["q3.pdf"]


def test_the_file_of_a_later_write_is_not_taken_for_one_that_lost_its_answer(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The first landed and a person removed it; the second, of the same name, came after what
    the row of the first keeps of those beside it."""
    first = _lost(daemon, fake, sender, True)
    second, _ = _put(daemon, sender, OTHER)
    assert second["created"] is True, second
    del _files(fake)[0]

    answer, asked = _put(daemon, sender)

    assert (answer["code"], answer["write_id"], asked) == ("outcome_unknown", first["id"], False)
    assert _patched(daemon) == 0 and _names(fake) == ["q3.pdf"]


@pytest.mark.parametrize("first", ["body", "property"])
def test_a_write_of_the_body_and_one_of_the_property_do_not_hide_each_other(
    daemon: Daemon, fake: FakeNotion, sender: Any, first: str  # noqa: F811
) -> None:
    """Of whichever is looked for `first`, the other is without an outcome still."""
    rows = {"body": _lost_in_body(daemon, fake, sender),
            "property": _lost(daemon, fake, sender, landed=True)}
    again = {"body": _again, "property": _put}

    for place in sorted(rows, key=lambda place: place != first):
        answer, _ = again[place](daemon, sender)
        assert (answer.get("write_id"), answer.get("created")) == (rows[place]["id"], False), answer


def test_what_the_row_keeps_for_the_look_is_there_before_the_list_goes(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """A daemon killed as it waits for the answer leaves the row as it is then."""
    _files(fake).append(_by_hand("q3.pdf", 5))
    seen: list[dict[str, Any]] = []
    fake.slow("PATCH", lambda: seen.extend(daemon.writes()))
    _put(daemon, sender)

    [row] = seen
    assert row["state"] == "pending" and "unsent" not in _kept(row)
    assert _kept(row)["namesakes"] == [link_hash(_files(fake)[0])]


def test_a_journal_that_fails_once_the_file_is_there_is_settled_past_its_keep(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _files(fake).append(_by_hand("q3.pdf", 5))

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(page_write.PageWrites, "taken_in", broken)
        assert _put(daemon, sender)[0]["code"] == "outcome_unknown"
    assert trim_past_keep(daemon.conn, LATE, LATE) == 1
    [row] = daemon.writes()
    assert row["state"] == "failed"

    answer, asked = _put(daemon, sender)

    assert (answer["write_id"], answer["created"], asked) == (row["id"], False, False), answer
    assert _kept(daemon.writes()[0])["path_hash"] == link_hash(_files(fake)[1])
    assert _by_its_name(answer, row["id"])


def test_a_page_not_read_once_the_file_is_there_leaves_the_outcome_to_the_repeat(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The daemon stops as it reads the version: the row must not say that nothing was made."""
    def stopping(*_args: Any) -> Any:
        raise Failed("sync_down", "the daemon is stopping")

    with monkeypatch.context() as patch:
        patch.setattr(page_write.PageWrites, "as_written", stopping)
        first, _ = _put(daemon, sender)
    assert first["code"] == "outcome_unknown", first

    answer, asked = _put(daemon, sender)

    assert (answer["write_id"], answer["created"], asked) == (first["write_id"], False, False)
    assert _names(fake) == ["q3.pdf"]
