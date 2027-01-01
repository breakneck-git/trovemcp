"""The revert of an `attach_file` into a files property: its file leaves the property, and
those of other people stay, whatever became of the calls before.

Notion takes the property as a whole list, so the file goes by a PATCH that leaves it out.
The fake one is as in `test_attach_file_property`. Every id, name and value is invented.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from typing import Any

import pytest
from daemon import P1, PROFILES, Daemon
from fake_notion import FakeNotion
from support import link_hash
from test_attach_file import folder, sender  # noqa: F401 - fixtures
from test_attach_file_property import (  # noqa: F401 - a fixture
    FIELD,
    LINK,
    TO_PAGE,
    _by_hand,
    _files,
    _links_of_the_last_read,
    _names,
    _patched,
    _put,
)
from test_attach_file_property_repeat import (
    BESIDE,
    OTHER,
    _by_its_name,
    _lands_late,
    _lost,
    _new_format,
    _there,
)
from test_attach_file_repeat import _gets, _kept, stopped_at  # noqa: F401 - a fixture
from test_revert_attach_file import (
    LEFT_OPEN,
    _left,
    _refused,
    _revert,
    _there_for_now,
    _undo,
)
from test_server_write import _payload

from trove import write_protocol
from trove.sync import page_write, write_journal

NO_FILE = "is not in property 'Files' now, or cannot be told"


def _off(daemon: Daemon, answer: dict[str, Any], made: dict[str, Any]) -> None:
    """The call took the file of the write `made` out, and the journal says so."""
    assert answer["ok"] is True, answer
    rows = {row["id"]: row for row in daemon.writes()}
    row, of = rows[answer["write_id"]], rows[made["write_id"]]
    assert (row["op"], row["state"], row["reverts"]) == ("revert", "done", of["id"])
    assert of["reverted_by"] == row["id"]
    assert _kept(of)["path_hash"] not in map(link_hash, _hosted(daemon.fake))
    assert answer["version"] == daemon.version(P1) and answer["db_fresh"] is True


def _hosted(fake: FakeNotion) -> list[dict[str, Any]]:
    return [one for one in _files(fake) if one["type"] == "file"]


# -- the file goes, and nothing else ------------------------------------------------------------


def test_the_file_goes_and_those_beside_it_stay(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _files(fake).extend([_by_hand("q3.pdf", 5), dict(LINK)])
    made, _ = _put(daemon, sender)
    _files(fake).append(_by_hand("q3.pdf", 6))
    left = [one for one in _files(fake) if one is not _files(fake)[2]]

    answer = _payload(_revert(daemon, made["write_id"]))

    _off(daemon, answer, made)
    assert _files(fake) == left
    assert (answer["page_id"], answer["property"], answer["name"]) == (P1, FIELD, "q3.pdf")
    assert "storage" in answer["warning"] and "not_as_asked" not in answer
    assert [f["name"] for f in daemon.props(P1)["efil"]["files"]] == _names(fake)


def test_what_it_reads_and_sends(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _files(fake).append(_by_hand())
    made, _ = _put(daemon, sender)

    _off(daemon, _undo(daemon, made["write_id"]), made)

    assert daemon.sent() == [("PATCH", f"/v1/pages/{P1}")] and _gets(daemon) == ["page", "page"]


def test_a_full_property_gives_the_file_back(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    _files(fake).extend(_by_hand(f"{n}.pdf", n) for n in range(99))

    _off(daemon, _undo(daemon, made["write_id"]), made)
    assert len(_files(fake)) == 99


def test_a_dry_run_says_what_would_go_and_sends_nothing(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _files(fake).append(_by_hand())
    made, _ = _put(daemon, sender)

    answer = _undo(daemon, made["write_id"], dry_run=True)

    assert answer["dry_run"] is True and daemon.sent() == []
    assert (answer["property"], answer["name"], answer["page_id"]) == (FIELD, "q3.pdf", P1)
    assert answer["beside"] == ["notes.pdf"]
    assert daemon.writes()[0]["reverted_by"] is None and _names(fake) == ["notes.pdf", "q3.pdf"]


def _renamed(fake: FakeNotion) -> None:
    _files(fake)[-1]["name"] = "third quarter.pdf"


def _removed(fake: FakeNotion) -> None:
    _files(fake).pop()


def _replaced(fake: FakeNotion) -> None:
    _files(fake)[-1] = _by_hand("q3.pdf", 6)


@pytest.mark.parametrize(("since", "code", "said"), [
    (_renamed, "version_conflict", "third quarter.pdf"), (_removed, "invalid_value", NO_FILE),
    (_replaced, "version_conflict", NO_FILE), (_new_format, "version_conflict", NO_FILE)])
def test_a_file_that_is_not_as_the_write_left_it_stays(
    daemon: Daemon, fake: FakeNotion, sender: Any,  # noqa: F811
    since: Callable[[FakeNotion], None], code: str, said: str
) -> None:
    _files(fake).append(_by_hand())
    made, _ = _put(daemon, sender)
    since(fake)
    held = list(_files(fake))

    error = _refused(daemon, _undo(daemon, made["write_id"]), code)

    assert said in error and "nothing" in error and _files(fake) == held
    assert _refused(daemon, _undo(daemon, made["write_id"], dry_run=True), code) == error


def test_the_revert_waits_for_the_writes_of_properties_alone(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    daemon.service._write_wait_s = 0.05
    bodies, others = daemon.client.body_turn, daemon.client.write_turn
    assert others.acquire(0, holder="update_page")
    assert _undo(daemon, made["write_id"])["code"] == "busy"
    others.release()
    assert bodies.acquire(0, holder="append_body")
    answer = _undo(daemon, made["write_id"])
    bodies.release()

    _off(daemon, answer, made)


def test_without_the_right_to_write_there_the_file_stays(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    daemon.profiles_path.write_text(PROFILES + '[profiles.sender]\nwrite = ["other_db"]\n')

    _refused(daemon, _undo(daemon, made["write_id"]), "forbidden")
    assert _names(fake) == ["q3.pdf"]


# -- what happens meanwhile -----------------------------------------------------------------------


def test_what_a_person_did_while_notion_asked_to_wait_stays_done(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _files(fake).append(_by_hand())
    made, _ = _put(daemon, sender)

    def edits() -> None:
        _files(fake)[:] = [_files(fake)[-1], _by_hand("added.pdf", 2)]

    fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH", then=edits)

    _off(daemon, _undo(daemon, made["write_id"]), made)
    assert _names(fake) == ["added.pdf"]


@pytest.mark.parametrize(("since", "code"), [
    (_renamed, "version_conflict"), (_removed, "invalid_value")])
def test_a_file_changed_while_notion_asked_to_wait_stops_the_call(
    daemon: Daemon, fake: FakeNotion, sender: Any,  # noqa: F811
    since: Callable[[FakeNotion], None], code: str
) -> None:
    made, _ = _put(daemon, sender)
    fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH", then=lambda: since(fake))

    answer = _undo(daemon, made["write_id"])

    assert answer["code"] == code and _patched(daemon) == 1, answer
    assert daemon.writes()[0]["reverted_by"] is None


def test_a_file_gone_with_it_is_named(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _files(fake).extend([_by_hand("one.pdf", 1), _by_hand("two.pdf", 2)])
    made, _ = _put(daemon, sender)
    real = fake._files
    monkeypatch.setattr(fake, "_files", lambda *a: real(*a)[1:])

    answer = _undo(daemon, made["write_id"])

    _off(daemon, answer, made)
    assert answer["not_as_asked"] == ["one.pdf"] and "one.pdf" in answer["warning"]
    assert "storage" in answer["warning"] and _patched(daemon) == 1


# -- answers that are lost -------------------------------------------------------------------------


@pytest.mark.parametrize("landed", [True, False])
def test_a_list_whose_answer_was_lost_goes_once_and_the_page_tells_what_became_of_it(
    daemon: Daemon, fake: FakeNotion, sender: Any, landed: bool  # noqa: F811
) -> None:
    """A second one, the first landing after it, would not keep what a person added since:
    the next revert sends it, of the page as it is then."""
    _files(fake).append(_by_hand("q3.pdf", 5))
    made, _ = _put(daemon, sender)
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=landed,
              then=lambda: _files(fake).append(_by_hand("added.pdf", 2)))

    answer = _undo(daemon, made["write_id"])

    assert _patched(daemon) == 1
    if landed:
        _off(daemon, answer, made)
        assert _names(fake) == ["q3.pdf"]
        return
    assert answer["code"] == "outcome_unknown", answer
    assert "nothing was written" not in answer["error"]
    assert "had the file still" in answer["error"]
    assert f"revert write {made['write_id']} again" in answer["error"]
    assert _names(fake) == ["q3.pdf", "q3.pdf", "added.pdf"]
    _off(daemon, _undo(daemon, made["write_id"]), made)
    assert _patched(daemon) == 1 and _names(fake) == ["q3.pdf", "added.pdf"]


def test_a_list_that_goes_again_after_a_429_and_loses_its_answer_goes_no_more(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH", then=lambda: _one_more(fake))
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=False)

    answer = _undo(daemon, made["write_id"])

    assert answer["code"] == "outcome_unknown" and _patched(daemon) == 2, answer
    assert _names(fake) == ["q3.pdf", "q3.pdf"]
    _off(daemon, _undo(daemon, made["write_id"]), made)
    assert _files(fake) == [_by_hand("q3.pdf", 6)] or _names(fake) == ["q3.pdf"]


def _unknown(daemon: Daemon, fake: FakeNotion, made: dict[str, Any], landed: bool) -> int:
    """The id of a revert whose PATCH lost its answer, `landed` or not, and that read
    nothing after it."""
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=landed)
    fake.fail(TO_PAGE, 503, times=99, method="GET", after=1)
    answer = _undo(daemon, made["write_id"])
    fake.clear_failures()
    assert answer["code"] == "outcome_unknown" and "nothing was written" not in answer["error"]
    assert "takes out what was added since" in answer["error"]
    assert f"revert write {made['write_id']} again" in answer["error"], answer
    assert daemon.writes()[-1]["state"] == "unknown"
    return answer["write_id"]


@pytest.mark.parametrize("landed", ["at once", "never", "late"])
def test_a_revert_whose_outcome_is_unknown_is_settled_by_the_next(
    daemon: Daemon, fake: FakeNotion, sender: Any, landed: str  # noqa: F811
) -> None:
    _files(fake).append(_by_hand("q3.pdf", 5))
    made, _ = _put(daemon, sender)
    first = _unknown(daemon, fake, made, landed == "at once")
    if landed == "late":
        _lands_late(daemon, fake)
    dry = _undo(daemon, made["write_id"], dry_run=True)
    assert ("off the page already" in dry["warning"]) is (landed != "never")

    answer = _undo(daemon, made["write_id"])

    _off(daemon, answer, made)
    assert answer["write_id"] == first
    assert _patched(daemon) == (1 if landed == "never" else 0)
    # Off the page the file is told by the one read before the write; the other follows it.
    assert _gets(daemon) == ["page", "page"]
    assert _files(fake) == [_by_hand("q3.pdf", 5)] or _names(fake) == ["q3.pdf"]
    rows = {row["id"]: row for row in daemon.writes()}
    assert {row["state"] for row in rows.values()} == {"done", "dry_run"}
    assert "namesakes" not in _kept(rows[first])


def test_a_list_sent_again_that_notion_refuses_leaves_the_one_before_it_unknown(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The row goes on with the files of its name that the second list was made of."""
    made, _ = _put(daemon, sender)
    first = _unknown(daemon, fake, made, landed=False)
    _one_more(fake)
    fake.fail(TO_PAGE, 400, times=1, method="PATCH", code="validation_error")

    answer = _undo(daemon, made["write_id"])

    assert (answer["code"], answer["write_id"]) == ("outcome_unknown", first), answer
    row = daemon.writes()[-1]
    assert (row["id"], row["state"]) == (first, "unknown")
    assert _kept(row)["namesakes"] == [link_hash(_files(fake)[-1])]
    del _files(fake)[0]  # the list of the first call takes the file out, late
    settled = _undo(daemon, made["write_id"])
    _off(daemon, settled, made)
    assert settled["write_id"] == first and daemon.sent() == []


def test_a_list_that_lands_after_the_one_sent_again_was_refused_is_told_by_what_it_held(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """A person put another file of its name in place of the one the first list held: that
    list brings the first back, and the file of the write is off."""
    held, since = _by_hand("q3.pdf", 5), _by_hand("q3.pdf", 6)
    _files(fake).append(held)
    made, _ = _put(daemon, sender)
    first = _unknown(daemon, fake, made, landed=False)
    _files(fake)[0] = since
    fake.fail(TO_PAGE, 400, times=1, method="PATCH", code="validation_error")
    assert _undo(daemon, made["write_id"])["code"] == "outcome_unknown"
    _files(fake)[:] = [held]

    answer = _undo(daemon, made["write_id"])

    assert answer["write_id"] == first and _patched(daemon) == 0
    _off(daemon, answer, made)
    assert _files(fake) == [held]


def test_a_list_that_lands_as_the_one_after_it_waits_is_told_by_that_one(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The list of the first call comes to the page while Notion asks the second to wait, and
    takes out what a person added since."""
    _files(fake).append(_by_hand("q3.pdf", 5))
    made, _ = _put(daemon, sender)
    first = _unknown(daemon, fake, made, landed=False)
    _files(fake).append(_by_hand("added.pdf", 2))

    def lands() -> None:
        _files(fake)[:] = [_by_hand("q3.pdf", 5)]

    fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH", then=lands)

    answer = _undo(daemon, made["write_id"])

    _off(daemon, answer, made)
    assert answer["write_id"] == first and _patched(daemon) == 1
    assert answer["not_as_asked"] == ["added.pdf"]
    assert "namesakes" not in _kept(daemon.writes()[-1])


def test_a_bug_of_ours_before_the_list_goes_again_leaves_the_one_before_it_unknown(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    def broken(*_args: Any, **_named: Any) -> None:
        raise RuntimeError("a bug")

    made, _ = _put(daemon, sender)
    first = _unknown(daemon, fake, made, landed=False)
    _one_more(fake)
    with monkeypatch.context() as patch:
        patch.setattr(write_journal.Journal, "sending", broken)
        answer = _undo(daemon, made["write_id"])

    assert (answer["code"], answer["write_id"]) == ("outcome_unknown", first), answer
    assert _patched(daemon) == 0 and daemon.writes()[-1]["state"] == "unknown"
    _off(daemon, _undo(daemon, made["write_id"]), made)


def test_a_list_that_landed_on_a_page_put_in_the_trash_since_is_done(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    fake.fail(TO_PAGE, 503, times=1, applied=True, method="PATCH")
    fake.fail(TO_PAGE, 503, times=1, after=1, method="GET", then=lambda: fake.trash(P1))

    answer = _undo(daemon, made["write_id"])

    assert answer["ok"] is True and _patched(daemon) == 1, answer
    assert daemon.writes()[0]["reverted_by"] == answer["write_id"]


def test_a_page_put_in_the_trash_while_notion_asked_to_wait_keeps_its_file(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH", then=lambda: fake.trash(P1))

    answer = _undo(daemon, made["write_id"])

    assert answer["code"] == "invalid_value" and "restore it first" in answer["error"], answer
    assert _patched(daemon) == 1 and daemon.writes()[0]["reverted_by"] is None


def test_a_list_notion_refused_leaves_nothing_of_the_files_beside_it_in_the_journal(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _files(fake).append(_by_hand("q3.pdf", 5))
    made, _ = _put(daemon, sender)
    fake.fail(TO_PAGE, 400, times=1, method="PATCH", code="validation_error")

    assert _undo(daemon, made["write_id"])["code"] == "notion_error"
    row = daemon.writes()[-1]
    assert row["state"] == "failed" and set(_kept(row)) == {"name", "property", "path_hash"}


def _one_more(fake: FakeNotion) -> None:
    _files(fake).append(_by_hand("q3.pdf", 6))


@LEFT_OPEN
def test_a_file_whose_revert_may_still_land_is_said_to_be_there_for_now(
    daemon: Daemon, fake: FakeNotion, sender: Any, state: str  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    lost = _unknown(daemon, fake, made, landed=False)
    _left(daemon, lost, state)

    for dry_run in (True, False):
        answer, asked = _put(daemon, sender, dry_run=dry_run)
        assert _there_for_now(answer, made, lost) and not asked, answer
        assert daemon.sent() == [] and _names(fake) == ["q3.pdf"]

    _lands_late(daemon, fake)
    anew, asked = _put(daemon, sender)
    assert (anew["created"], asked) == (True, True) and "warning" not in anew, anew
    assert _names(fake) == ["q3.pdf"]


def test_a_file_known_by_its_name_alone_never_has_a_revert_that_may_still_land(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Before the look its write has no known outcome and after it no revert: neither sends
    anything, so the two warnings never meet."""
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=True)
    fake.fail("/file_uploads/[^/]+$", 503, times=99, method="GET")
    lost, _ = _put(daemon, sender)
    fake.clear_failures()

    before = _undo(daemon, lost["write_id"])
    assert before["ok"] is False and daemon.sent() == [], before
    assert _by_its_name(_put(daemon, sender)[0], lost["write_id"])
    _refused(daemon, _undo(daemon, lost["write_id"]), "version_conflict")

    answer, _ = _put(daemon, sender)
    assert _by_its_name(answer, lost["write_id"]) and "may still land" not in answer["warning"]
    assert [row["state"] for row in daemon.writes() if row["op"] == "revert"] == [
        "refused", "refused"]


@pytest.mark.parametrize("since", [_one_more, _new_format])
def test_the_files_of_its_name_are_told_from_it_by_what_the_row_of_the_revert_keeps(
    daemon: Daemon, fake: FakeNotion, sender: Any,  # noqa: F811
    since: Callable[[FakeNotion], None]
) -> None:
    """The file is off the page, and one of its name is there that the revert did not see:
    it may be the file, its link spelled anew."""
    _files(fake).append(_by_hand("q3.pdf", 5))
    made, _ = _put(daemon, sender)
    first = _unknown(daemon, fake, made, landed=True)
    kept = _kept(daemon.writes()[-1])
    assert kept["namesakes"] == [link_hash(_by_hand("q3.pdf", 5))]
    beside = json.loads(json.dumps(_files(fake)))
    since(fake)

    error = _refused(daemon, _undo(daemon, made["write_id"]), "version_conflict")

    assert NO_FILE in error and "nothing was written by this call" in error
    _files(fake)[:] = beside
    answer = _undo(daemon, made["write_id"])
    _off(daemon, answer, made)
    assert answer["write_id"] == first
    row = next(row for row in daemon.writes() if row["id"] == first)
    assert set(_kept(row)) == {"name", "property", "path_hash"}


def test_a_file_of_its_name_added_as_the_answer_is_lost_leaves_the_outcome_unknown(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=True)
    fake.fail(TO_PAGE, 503, times=1, method="GET", after=1, then=lambda: _one_more(fake))

    answer = _undo(daemon, made["write_id"])

    assert answer["code"] == "outcome_unknown" and NO_FILE in answer["error"], answer
    assert "nothing was written" not in answer["error"] and _patched(daemon) == 1


def test_a_file_of_its_name_added_once_the_list_was_answered_stays(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    fake.fail(TO_PAGE, 503, times=1, method="GET", after=1, then=lambda: _one_more(fake))

    _off(daemon, _undo(daemon, made["write_id"]), made)
    assert _names(fake) == ["q3.pdf"] and _patched(daemon) == 1


def test_a_daemon_stopped_as_the_list_went_leaves_the_files_of_its_name_told_from_it(
    daemon: Daemon, fake: FakeNotion, sender: Any, stopped_at: Any  # noqa: F811
) -> None:
    _files(fake).append(_by_hand("q3.pdf", 5))
    made, _ = _put(daemon, sender)
    start = stopped_at("PATCH")
    _undo(daemon, made["write_id"])
    after = start()
    left = after.writes()[-1]
    assert (left["state"], left["reason"]) == ("unknown", "daemon_stopped")
    assert _kept(left)["namesakes"] == [link_hash(_by_hand("q3.pdf", 5))]

    answer = _undo(after, made["write_id"])

    _off(after, answer, made)
    assert answer["write_id"] == left["id"] and _patched(after) == 0
    assert set(_kept(after.writes()[-1])) == {"name", "property", "path_hash"}
    assert _names(fake) == ["q3.pdf"]


def test_an_answer_that_has_the_file_still_is_not_taken_for_done(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    fake.fail(TO_PAGE, 200, times=1, method="PATCH", raw=json.dumps(fake.page(P1)).encode())

    answer = _undo(daemon, made["write_id"])

    assert answer["code"] == "outcome_unknown" and _patched(daemon) == 1, answer
    _off(daemon, _undo(daemon, made["write_id"]), made)
    assert _files(fake) == []


def test_what_the_row_keeps_for_the_next_revert_is_there_before_the_list_goes(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Of the page as last read: a person adds one of its name as Notion asks to wait."""
    _files(fake).append(_by_hand("q3.pdf", 5))
    made, _ = _put(daemon, sender)
    seen: list[dict[str, Any]] = []
    fake.slow("PATCH", lambda: seen.append(daemon.writes()[-1]))
    fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH",
              then=lambda: _one_more(fake))

    _off(daemon, _undo(daemon, made["write_id"]), made)

    assert [row["state"] for row in seen] == ["pending", "pending"]
    old, new = link_hash(_by_hand("q3.pdf", 5)), link_hash(_by_hand("q3.pdf", 6))
    assert [_kept(row)["namesakes"] for row in seen] == [[old], [old, new]]


@pytest.mark.parametrize("known", [True, False])
def test_the_copy_of_the_body_is_not_read_anew_for_a_property(
    daemon: Daemon, fake: FakeNotion, sender: Any, known: bool  # noqa: F811
) -> None:
    with daemon.conn:
        daemon.conn.execute("INSERT INTO body_queue(page_id, reason, queued_at) "
                            "VALUES (?, 'sweep', '2026-10-01T00:00:00.000Z')", (P1,))
    made, _ = _put(daemon, sender)
    if known:
        _off(daemon, _undo(daemon, made["write_id"]), made)
    else:
        _unknown(daemon, fake, made, landed=True)

    queued = daemon.conn.execute("SELECT reason FROM body_queue WHERE page_id = ?", (P1,))
    assert [reason for (reason,) in queued] == ["sweep"]


def test_a_journal_that_fails_once_the_file_is_off_is_settled_by_the_next(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _files(fake).append(_by_hand("q3.pdf", 5))
    made, _ = _put(daemon, sender)

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(page_write.PageWrites, "taken_in", broken)
        first = _undo(daemon, made["write_id"])
    assert first["ok"] is False and _names(fake) == ["q3.pdf"]

    answer = _undo(daemon, made["write_id"])

    _off(daemon, answer, made)
    assert answer["write_id"] == first["write_id"] and _patched(daemon) == 0


def test_the_list_does_not_go_where_the_read_before_it_took_its_time(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The page read in 0.6 s of the 3.6 the call has: less left than a PATCH and a read take."""
    made, _ = _put(daemon, sender)
    fake.slow("GET", lambda: time.sleep(0.6))
    monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S", write_protocol.ANSWER_MARGIN_S + 3.6)

    said = _refused(daemon, _undo(daemon, made["write_id"]), "busy")

    assert "to take the file off the page" in said and _names(fake) == ["q3.pdf"]


def test_a_file_renamed_as_the_answer_is_lost_leaves_the_outcome_unknown(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=False, then=lambda: _renamed(fake))

    answer = _undo(daemon, made["write_id"])

    assert answer["code"] == "outcome_unknown" and _patched(daemon) == 1, answer
    assert "nothing was written" not in answer["error"]
    assert _names(fake) == ["third quarter.pdf"]


def test_a_revert_refused_leaves_the_one_before_it_unknown(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    first = _unknown(daemon, fake, made, landed=False)
    _renamed(fake)

    error = _refused(daemon, _undo(daemon, made["write_id"]), "version_conflict")

    assert "nothing was written by this call" in error
    assert {row["id"]: row["state"] for row in daemon.writes()}[first] == "unknown"


# -- a write that lost its answer, its repeat and its revert ------------------------------------------


@pytest.mark.parametrize("beside", BESIDE)
@pytest.mark.parametrize("landed", ["at once", "never", "late"])
def test_the_file_of_a_write_that_lost_its_answer_goes_where_its_repeat_put_it_there(
    daemon: Daemon, fake: FakeNotion, sender: Any, landed: str, beside: str  # noqa: F811
) -> None:
    """One the repeat found there is known by its name alone, and stays: a person may have
    put it there."""
    _files(fake).extend(json.loads(json.dumps(BESIDE[beside])))
    held = list(_files(fake))
    row = _lost(daemon, fake, sender, landed == "at once")
    if landed == "late":
        _lands_late(daemon, fake)
    error = _refused(daemon, _undo(daemon, row["id"]), "invalid_value")
    assert "attach_file the same file again" in error
    assert "known by its name alone, take it out by hand instead" in error
    made, _ = _put(daemon, sender)

    answer = _undo(daemon, made["write_id"])

    if landed == "never":
        _off(daemon, answer, made)
        assert _files(fake) == held
    else:
        assert "by its name alone" in _refused(daemon, answer, "version_conflict")
        assert len(_files(fake)) == len(held) + 1


@pytest.mark.parametrize("beside", BESIDE)
def test_the_file_of_a_write_that_found_it_itself_once_its_answer_was_lost_stays(
    daemon: Daemon, fake: FakeNotion, sender: Any, beside: str  # noqa: F811
) -> None:
    """The look of the call that sent it tells it by its name alone too: a person may have
    put one of its name in its place before that look."""
    _files(fake).extend(json.loads(json.dumps(BESIDE[beside])))
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=True)
    made, _ = _put(daemon, sender)
    assert made["created"] is True, made
    held = json.loads(json.dumps(_files(fake)))

    assert "by its name alone" in _refused(daemon, _undo(daemon, made["write_id"]),
                                           "version_conflict")
    assert _files(fake) == held


@pytest.mark.parametrize(("read", "after", "wait"), [
    ("/file_uploads/[^/]+$", 0, 150), (TO_PAGE, 2, 300)], ids=["the upload", "the page"])
def test_a_file_a_person_put_in_place_of_ours_as_the_look_for_it_waited_stays(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    read: str, after: int, wait: int
) -> None:
    """The list landed and its answer was lost; Notion asks the read that looks for the file
    to wait for minutes, and a person acts meanwhile."""
    slept: list[float] = []
    real = time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + sum(s for s in slept if s > 1))
    monkeypatch.setattr(daemon.client, "_sleep", slept.append)
    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=True)
    fake.fail(read, 429, times=1, method="GET", retry_after=str(wait), after=after,
              then=lambda: _replaced(fake))

    _put(daemon, sender)

    assert max(slept) >= wait and _files(fake) == [_by_hand("q3.pdf", 6)]
    made, _ = _put(daemon, sender)
    assert made["ok"] is True and made["created"] is False, made
    assert "by its name alone" in _refused(daemon, _undo(daemon, made["write_id"]),
                                           "version_conflict")
    assert _files(fake) == [_by_hand("q3.pdf", 6)]


def test_a_file_a_person_gave_the_name_of_ours_as_the_look_for_it_waited_stays(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """It was in the property before the write, under another name: the answer does not say
    that it was not there."""
    _files(fake).append(_by_hand())
    theirs = link_hash(_files(fake)[0])

    def person() -> None:
        _files(fake).pop()
        _files(fake)[0]["name"] = "q3.pdf"

    fake.fail(TO_PAGE, 503, times=1, method="PATCH", applied=True)
    fake.fail("/file_uploads/[^/]+$", 429, times=1, method="GET", retry_after="0", then=person)

    made, _ = _put(daemon, sender)

    assert _by_its_name(made, made["write_id"], created=True), made
    assert "by its name alone" in _refused(daemon, _undo(daemon, made["write_id"]),
                                           "version_conflict")
    assert [(link_hash(one), one["name"]) for one in _files(fake)] == [(theirs, "q3.pdf")]


# -- the file there again ------------------------------------------------------------------------------


def test_a_file_put_there_and_taken_out_again_and_again_is_there_once_or_not_at_all(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _files(fake).append(_by_hand("q3.pdf", 5))
    [held] = _files(fake)
    writes = set()
    for _ in range(2):
        made, asked = _put(daemon, sender)
        assert made["created"] is True and asked
        assert _files(fake)[0] == held and len(_files(fake)) == 2
        assert _there(_put(daemon, sender)[0], made)
        _off(daemon, _undo(daemon, made["write_id"]), made)
        assert _files(fake) == [held]
        writes.add(made["write_id"])
    assert len(writes) == 2


def test_a_revert_of_it_has_no_revert_and_is_not_made_twice(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    answer = _undo(daemon, made["write_id"])

    assert "already reverted" in _refused(daemon, _undo(daemon, made["write_id"]),
                                          "invalid_value")
    assert "attach_file the same file" in _refused(
        daemon, _undo(daemon, answer["write_id"]), "invalid_value")
    assert _files(fake) == []


def test_two_files_of_one_name_go_each_by_its_own_write(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    first, _ = _put(daemon, sender)
    second, _ = _put(daemon, sender, OTHER)
    [_one, other] = _files(fake)

    _off(daemon, _undo(daemon, first["write_id"]), first)
    assert _files(fake) == [other]
    _off(daemon, _undo(daemon, second["write_id"]), second)
    assert _files(fake) == []
