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
from typing import Any
from urllib.parse import urlsplit

import pytest
from daemon import P1, Daemon
from fake_notion import FILES_HOST, FakeNotion
from test_attach_file import _uploads, folder, sender  # noqa: F401 - fixtures
from test_attach_file_property import (  # noqa: F401 - a fixture
    FIELD,
    TO_PAGE,
    _by_hand,
    _files,
    _hash,
    _links_of_the_last_read,
    _names,
    _patched,
    _put,
)
from test_attach_file_repeat import _again, _gets, _kept
from test_attach_file_repeat import _lost as _lost_in_body

from trove.sync import page_write
from trove.sync.write_journal import Failed, trim_past_keep

LATE = "2100-01-01T00:00:00.000Z"
# Another file under the same name: the report of the week after.
OTHER = b"%PDF-1.7 of the week after\n"


def _there(answer: dict[str, Any], made: dict[str, Any]) -> bool:
    """Whether the answer is that of a file there since the write that answered `made`."""
    return answer == {"ok": True, "write_id": made["write_id"], "created": False,
                      "property": FIELD}


def _new_format(fake: FakeNotion) -> None:
    """Notion spells the path of each link anew."""
    for one in _files(fake):
        path = urlsplit(one["file"]["url"]).path
        one["file"]["url"] = f"{FILES_HOST}/v2{path}"


def _nothing_sent(daemon: Daemon, answer: dict[str, Any], asked: bool, code: str) -> str:
    assert (answer["code"], asked, daemon.sent()) == (code, False, []), answer
    return answer["error"]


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
        if _hash(one) != _kept(daemon.writes()[0])["path_hash"]]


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
          **changed: Any) -> dict[str, Any]:
    """The row of a call whose PATCH lost its answer, `landed` or not, and that could read
    nothing after it."""
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=landed)
    fake.fail("/file_uploads/[^/]+$", 503, times=99, method="GET")
    answer, _ = _put(daemon, sender, **changed)
    fake.clear_failures()
    row = daemon.writes()[-1]
    assert (answer["code"], row["state"]) == ("outcome_unknown", "unknown"), answer
    assert answer["write_id"] == row["id"] and _patched(daemon) == 1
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
    assert kept["path_hash"] == _hash(ours) and "namesakes" not in kept
    assert _there(_put(daemon, sender)[0], answer)


def test_a_file_gone_after_a_lost_answer_is_named(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _files(fake).append(_by_hand())
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=True)
    fake.fail("/file_uploads/[^/]+$", 503, times=1, method="GET",
              then=lambda: _files(fake).pop(0))

    answer, _ = _put(daemon, sender)

    assert answer["ok"] is True and answer["not_as_asked"] == ["notes.pdf"], answer


@pytest.mark.parametrize("beside", BESIDE)
@pytest.mark.parametrize("landed", ["at once", "never", "late"])
def test_a_lost_answer_and_a_repeat_leave_one_new_file(
    daemon: Daemon, fake: FakeNotion, sender: Any, landed: str, beside: str  # noqa: F811
) -> None:
    _files(fake).extend(json.loads(json.dumps(BESIDE[beside])))
    held = list(_files(fake))
    row = _lost(daemon, fake, sender, landed == "at once")
    kept = _kept(row)
    assert kept["namesakes"] == [_hash(one) for one in held if one["name"] == "q3.pdf"]
    if landed == "late":
        _lands_late(daemon, fake)

    answer, asked = _put(daemon, sender)

    *before, ours = _files(fake)
    assert before == held and ours["name"] == "q3.pdf" and not asked
    assert (answer["write_id"], answer["created"]) == (row["id"], landed == "never"), answer
    assert answer["version"] == daemon.version(P1) and answer["db_fresh"] is True
    assert _uploads(daemon) == ([("PATCH", P1)] if landed == "never" else [])
    [done] = daemon.writes()
    assert done["state"] == "done" and _kept(done) == {
        "name": "q3.pdf", "size": kept["size"], "property": "efil",
        "upload_id": kept["upload_id"], "path_hash": _hash(ours)}
    assert _there(_put(daemon, sender)[0], answer)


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


def _late_inside(fake: FakeNotion) -> None:
    """The first PATCH lands as the fake answers the second."""
    body = next(body for method, path, body, _ in fake.requests
                if method == "PATCH" and "/pages/" in path)
    fake.last_links_only = False
    fake._patch_page(P1, body)
    fake.last_links_only = True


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


def test_two_writes_of_one_name_without_an_outcome_are_not_taken_for_each_other(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The file there is of one of them, and nothing tells of which."""
    _lost(daemon, fake, sender, landed=False)
    other = _lost(daemon, fake, sender, landed=True, data=OTHER)

    error = _nothing_sent(daemon, *_put(daemon, sender, data=OTHER),
                          "outcome_unknown")

    assert f"write {other['id']}" in error and _names(fake) == ["q3.pdf"]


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
    assert _kept(row)["namesakes"] == [_hash(_files(fake)[0])]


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
    assert _kept(daemon.writes()[0])["path_hash"] == _hash(_files(fake)[1])


def test_a_page_not_read_once_the_file_is_there_leaves_the_outcome_to_the_repeat(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The daemon stops as it reads the version: the row must not say that nothing was made."""
    def stopping(*_args: Any) -> Any:
        raise Failed("sync_down", "the daemon is stopping")

    with monkeypatch.context() as patch:
        patch.setattr(page_write.PageWrites, "version_written", stopping)
        first, _ = _put(daemon, sender)
    assert first["code"] == "outcome_unknown", first

    answer, asked = _put(daemon, sender)

    assert (answer["write_id"], answer["created"], asked) == (first["write_id"], False, False)
    assert _names(fake) == ["q3.pdf"]
