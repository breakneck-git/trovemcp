"""What the `revert` of a `replace_body` answers and says: `trashed` in every
answer of it, the next step after a call broken off while it wrote the body
before back (a revert again where the body it left is known, the way by hand
where it is not), the row a way by hand names for the revert of a revert, and
what a refusal says of the body read once the body before stood written.
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import json

import pytest
from daemon import DS_MAIN, P1, Daemon
from fake_notion import FakeNotion, database_of
from test_append_body import _append, journaled_revert, priced
from test_body import block
from test_body_after_failed_write import DEEP
from test_partial_write import _broken_append
from test_read_body import _put
from test_revert_replace_broken_off import APPENDS
from test_revert_replace_in_parts import _edited, _replaced
from test_revert_replace_in_place import (
    _moved_away,
    _replace,
    _row,
    _stopped_before_the_trash,
    _to_the_end,
)

ANSWER = {"ok", "write_id", "written", "trashed", "left", "body_version"}
AGAIN = "revert write {} again to write the body before back anew"


def _the_way_by_hand(error: str, write_id: int) -> None:
    assert f"the body before is in 'before' of write {write_id} (tool list_writes): " in error, error
    assert "in several calls if there are many; where append_body refuses even the " in error, error
    assert error.endswith("put the body back by hand from the page history in Notion"), error


# -- the answer ------------------------------------------------------------------------


def test_a_revert_with_no_block_to_trash_answers_with_none_trashed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """An empty body replaced by an empty one: the blocks before stand, all none
    of them, and the replace made none."""
    _put(fake, P1, [])
    done = _replace(daemon, "")
    assert done["ok"] is True, done

    answer = daemon.revert(done["write_id"])

    assert answer["ok"] is True and set(answer) == ANSWER, answer
    assert (answer["written"], answer["trashed"], answer["left"]) == (0, 0, [])
    assert _row(daemon, done["write_id"])["reverted_by"] == answer["write_id"]


def test_every_answer_of_the_revert_of_a_replace_has_the_same_fields(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _stood, _new, _before = _stopped_before_the_trash(daemon, fake, old=2, new=5)
    priced(monkeypatch, 6)  # the reads before (3) and three trashes
    in_place = _to_the_end(daemon, write_id)
    priced(monkeypatch, 100)
    written_back = _replaced(daemon, fake, old=2, new=3)[0]
    priced(monkeypatch, 6)  # the reads (3), an append, the read after (2): no trash

    answers = [*in_place, *_to_the_end(daemon, written_back)]

    assert [(a["written"], a["trashed"]) for a in answers] == [(0, 3), (0, 2), (2, 0), (0, 3)]
    assert all(set(a) == ANSWER for a in answers), answers


# -- broken off while the body before is written ---------------------------------------


def test_a_revert_refused_among_its_appends_says_to_revert_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(102)])
    done = _replace(daemon, "new\n")
    assert done["ok"] is True, done
    fake.fail(APPENDS, 403, 1, method="PATCH", after=1)

    stopped = daemon.revert(done["write_id"])

    assert stopped["code"] == "partial_write", stopped
    assert "100 of 102 blocks were written: " + AGAIN.format(done["write_id"]) \
        in stopped["error"], stopped
    assert "read the body before writing it again" not in stopped["error"], stopped
    assert "append_body" not in stopped["error"], stopped
    # The step it names is taken: a revert again brings the body before back.
    assert _to_the_end(daemon, done["write_id"])[-1]["left"] == []


def _in_words(message: str) -> bytes:
    return json.dumps({"object": "error", "status": 400, "code": "validation_error",
                       "message": message}).encode()


@pytest.mark.parametrize("words", [
    "body failed validation: body.children[0].paragraph.rich_text.length should be \u2264 `100`.",
    "Nested block depth exceeded.",
    "Content creation Failed. Fix the following: \nInvalid URL for link.",
    "Content creation Failed. Fix the following: \nInvalid image url.",
    ("Content creation Failed. Fix the following: \nNumber of cells in table row must match the "
     "table width of the parent table"),
])
@pytest.mark.parametrize("landed", [0, 1])
def test_a_body_before_notion_does_not_take_is_left_to_the_page_history(
    daemon: Daemon, fake: FakeNotion, landed: int, words: str
) -> None:
    """Its answer is the same however often it is asked."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(102)])
    done = _replace(daemon, "new\n")
    assert done["ok"] is True, done
    fake.fail(APPENDS, 400, 2, method="PATCH", after=landed, raw=_in_words(words))

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == ("partial_write" if landed else "notion_error"), answer
    assert "HTTP 400" in answer["error"], answer
    assert f"{100 * landed} of 102 blocks were written: Notion does not take the body before, " \
        "and a revert again would be refused so too; put the body back by hand from the page " \
        "history in Notion" in answer["error"], answer
    assert "revert write" not in answer["error"], answer


def test_a_body_before_too_large_for_notion_is_left_to_the_page_history(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, _before, _after = _replaced(daemon, fake, old=3, new=2)
    fake.fail(APPENDS, 413, 1, method="PATCH", raw=json.dumps({
        "object": "error", "status": 413, "code": 413,
        "message": "Request body too large."}).encode())

    answer = daemon.revert(write_id)

    assert "HTTP 413" in answer["error"], answer
    assert "Notion does not take the body before, and a revert again would be refused so too" \
        in answer["error"], answer
    assert "revert write" not in answer["error"], answer


def test_a_page_whose_database_is_back_by_the_read_after_the_refusal_is_told_to_go_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The refusal is of the trash above, not of the body before: a revert again goes through,
    and no way by hand is told beside it."""
    _put(fake, P1, [block("paragraph", "old")])
    done = _replace(daemon, "new\n")
    base = fake.database(database_of(DS_MAIN))

    def trash() -> None:
        base.update(in_trash=True)
        fake.slow("GET", lambda: base.update(in_trash=False))

    fake.slow("PATCH", trash)
    stopped = daemon.revert(done["write_id"])
    fake.slow("PATCH", lambda: None)

    assert "with an archived ancestor" in stopped["error"], stopped
    assert f"revert write {done['write_id']} again" in stopped["error"], stopped
    assert "if Notion refuses it so again" not in stopped["error"], stopped
    assert _to_the_end(daemon, done["write_id"])[-1]["left"] == []


def test_a_part_written_that_notion_keeps_in_another_form_is_gone_on_from_as_it_was_read(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The trash stopped the revert past its first append, and the page is back by the read after
    it: the body is known by that read, not reckoned from what was sent."""
    was = [block("paragraph", f"old {n}") for n in range(102)]
    was[0]["paragraph"]["rich_text"][0]["text"]["link"] = {"url": "https://example.com"}
    _put(fake, P1, was)
    done = _replace(daemon, "new\n")
    base = fake.database(database_of(DS_MAIN))
    sent = []

    def trash() -> None:
        sent.append(1)
        if len(sent) == 2:
            (first,) = (one for one in fake._children[P1]
                        if one["paragraph"]["rich_text"][0]["plain_text"] == "old 0")
            (words,) = first["paragraph"]["rich_text"]
            words["text"]["link"] = {"url": "https://example.com/"}
            words["href"] = "https://example.com/"
            base.update(in_trash=True)
            fake.slow("GET", lambda: base.update(in_trash=False))

    fake.slow("PATCH", trash)
    stopped = daemon.revert(done["write_id"])
    fake.slow("PATCH", lambda: None)

    assert "with an archived ancestor" in stopped["error"], stopped
    assert "100 of 102 blocks were written" in stopped["error"], stopped
    assert f"revert write {done['write_id']} again" in stopped["error"], stopped
    assert _to_the_end(daemon, done["write_id"])[-1]["left"] == []
    assert daemon.read_ok()["markdown"].startswith("[old 0](https://example.com")


@pytest.mark.parametrize("above", [False, True], ids=["the page", "its database"])
@pytest.mark.parametrize("landed", [0, 1])
def test_a_page_that_goes_to_the_trash_as_its_body_before_is_written_is_told_the_way_on(
    daemon: Daemon, fake: FakeNotion, landed: int, above: bool
) -> None:
    """Notion refuses the edit of the page, not what the body before holds: with nothing
    written the revert goes again once the page is back. So it does with a part written: Notion
    does not list the body of a page in the trash, and what it holds is reckoned from that part."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(102)])
    done = _replace(daemon, "new\n")
    sent = []

    def trashed(gone: bool) -> None:
        if above:
            fake.database(database_of(DS_MAIN)).update(in_trash=gone)
        elif gone:
            fake.trash(P1)
        else:
            fake.restore(P1)

    def trash() -> None:
        sent.append(1)
        if len(sent) == landed + 1:
            trashed(True)

    fake.slow("PATCH", trash)
    stopped = daemon.revert(done["write_id"])
    fake.slow("PATCH", lambda: None)

    assert ("with an archived ancestor" if above else "Can't edit block that is archived") \
        in stopped["error"], stopped
    assert f"{100 * landed} of 102 blocks were written" in stopped["error"], stopped
    assert "would be refused so too" not in stopped["error"], stopped
    trashed(False)
    assert f"revert write {done['write_id']} again" in stopped["error"], stopped
    assert "page history" not in stopped["error"], stopped
    assert _to_the_end(daemon, done["write_id"])[-1]["left"] == []
    assert daemon.read_ok()["markdown"] == "\n\n".join(f"old {n}" for n in range(102)) + "\n"


@pytest.mark.parametrize("at", ["the start", "the end"])
@pytest.mark.parametrize("when", ["before the trash", "once it is back"])
def test_an_edit_made_round_the_trash_that_stopped_a_revert_is_not_erased(
    daemon: Daemon, fake: FakeNotion, when: str, at: str
) -> None:
    """The version of the body is reckoned from the part written: a body with a person's block
    in it is at another, and the revert goes on over neither."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(102)])
    done = _replace(daemon, "new\n")
    sent = []

    def edit() -> None:
        theirs, held = [block("paragraph", "theirs")], fake._children[P1]
        fake.put_children(P1, [*theirs, *held] if at == "the start" else [*held, *theirs])

    def trash() -> None:
        sent.append(1)
        if len(sent) == 2:
            if when == "before the trash":
                edit()
            fake.database(database_of(DS_MAIN)).update(in_trash=True)

    fake.slow("PATCH", trash)
    stopped = daemon.revert(done["write_id"])
    fake.slow("PATCH", lambda: None)
    assert "100 of 102 blocks were written" in stopped["error"], stopped
    fake.database(database_of(DS_MAIN)).update(in_trash=False)
    if when == "once it is back":
        edit()
    stood, mark = daemon.read_ok()["markdown"], len(fake.requests)
    assert "theirs" in stood

    again = daemon.revert(done["write_id"])

    assert again["code"] == "version_conflict", again
    assert [r for r in fake.requests[mark:] if r[0] != "GET"] == []
    assert daemon.read_ok()["markdown"] == stood


def test_a_refusal_that_does_not_name_what_the_body_holds_says_to_revert_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, _before, _after = _replaced(daemon, fake, old=3, new=2)
    fake.fail(APPENDS, 400, 2, method="PATCH", raw=_in_words("Something of the page."))

    for _again in range(2):
        stopped = daemon.revert(write_id)

        assert AGAIN.format(write_id) in stopped["error"], stopped
        assert "; if Notion refuses it so again, the body before is in 'before' of write " \
            in stopped["error"], stopped
        _the_way_by_hand(stopped["error"], write_id)


def test_an_append_of_the_body_before_lost_and_not_landed_says_to_revert_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, before, _after = _replaced(daemon, fake, old=3, new=2)
    fake.fail(APPENDS, 502, 1, method="PATCH")

    lost = daemon.revert(write_id)

    assert lost["code"] == "outcome_unknown", lost
    assert AGAIN.format(write_id) in lost["error"], lost
    assert "append_body" not in lost["error"], lost
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == before


def test_an_append_of_the_body_before_lost_and_landed_says_the_way_by_hand(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The body it left is not known: a revert again is refused, and the call
    broken off says at once what that refusal will."""
    write_id, _before, _after = _replaced(daemon, fake, old=3, new=2)
    fake.fail(APPENDS, 502, 1, method="PATCH", applied=True)

    lost = daemon.revert(write_id)

    assert lost["code"] == "outcome_unknown", lost
    _the_way_by_hand(lost["error"], write_id)
    assert "revert write" not in lost["error"], lost
    assert "read the body before writing it again" not in lost["error"], lost
    again = daemon.revert(write_id)
    assert again["code"] == "invalid_value", again
    _the_way_by_hand(again["error"], write_id)


def test_a_bug_of_ours_at_the_first_append_of_the_body_before_says_the_way_by_hand(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Sent and not counted: whether it landed the daemon does not know, as with
    an answer lost, and it says at once what the refusal of a revert again will."""
    write_id, _before, _after = _replaced(daemon, fake, old=3, new=2)
    _broken_append(daemon, on=1, landed=True)

    broken = daemon.revert(write_id)

    assert broken["code"] == "outcome_unknown", broken
    assert "internal error: RuntimeError; a request was sent, whether it landed is not " \
        "known: the body before is in 'before'" in broken["error"], broken
    _the_way_by_hand(broken["error"], write_id)
    assert "read the body before writing it again" not in broken["error"], broken
    again = daemon.revert(write_id)
    assert again["code"] == "invalid_value", again
    _the_way_by_hand(again["error"], write_id)


def test_an_edit_before_anything_of_the_body_before_was_written_says_the_way_that_keeps_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Nothing of it landed and its row holds back no revert: the next one would find the edit
    before it writes, and this says at once what that will."""
    from test_write_place_repeat import _wait_out

    write_id, _before, _after = _replaced(daemon, fake, old=3, new=2)
    new = fake.block_ids(P1)
    _wait_out(fake, "PATCH", lambda: _edited(fake, new[1]))

    changed = daemon.revert(write_id)

    assert changed["code"] == "version_conflict", changed
    assert "read the body before writing it again" not in changed["error"], changed
    assert (f"0 of 3 blocks were written: read_body, then replace_body with 'before' of write "
            f"{write_id} (tool list_writes)") in changed["error"], changed


def _by_hand_with_the_edit(daemon: Daemon, fake: FakeNotion, write_id: int, holds: int,
                           code: str) -> None:
    """The refused revert of `write_id` names `holds` as the write whose `before` has the body
    to put back, and what it says, done word for word, gives that body with the edit."""
    fake.put_children(P1, [*fake._children[P1], block("paragraph", "theirs")])
    mark = len(fake.requests)

    answer = daemon.revert(write_id)

    assert answer["code"] == code, answer
    assert (f"read_body, then replace_body with 'before' of write {holds} (tool list_writes), any "
            "edit of the body carried over into it; where replace_body refuses that, append_body "
            "'before' at the end") in answer["error"], answer
    assert [r for r in fake.requests[mark:] if r[0] != "GET"] == []
    before = json.loads(_row(daemon, holds)["before_json"])
    put = _replace(daemon, f"{before}\ntheirs\n")
    assert put["ok"] is True, put
    assert daemon.read_ok()["markdown"] == f"{before}\ntheirs\n"


@pytest.mark.parametrize("how", ["done", "stopped before its trashes", "stopped among them"])
def test_a_revert_of_a_replace_whose_body_was_edited_says_how_to_put_it_back_by_hand(
    daemon: Daemon, fake: FakeNotion, how: str
) -> None:
    if how == "done":
        write_id, before, _after = _replaced(daemon, fake, old=3, new=2)
    elif how == "stopped before its trashes":
        write_id, _stood, _new, before = _stopped_before_the_trash(daemon, fake, old=3, new=2)
    else:
        _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
        before = daemon.read_ok()["markdown"]
        fake.fail(f"/v1/blocks/{fake.block_ids(P1)[1]}$", 400, 1, method="DELETE")
        failed = _replace(daemon, "new\n")
        assert failed["code"] == "partial_write", failed
        write_id = failed["write_id"]
    assert json.loads(_row(daemon, write_id)["before_json"]) == before

    _by_hand_with_the_edit(daemon, fake, write_id, write_id, "version_conflict")


# -- the revert of a revert: the row that holds the body before ------------------------


def _reverted_in_two_calls(daemon: Daemon, fake: FakeNotion,
                           monkeypatch: pytest.MonkeyPatch) -> tuple[int, int]:
    """A replace reverted in two calls: the ids of the rows of the two."""
    write_id, _before, _after = _replaced(daemon, fake, old=2, new=5)
    priced(monkeypatch, 9)  # the reads (3), an append, the read after (2), three trashes
    first, last = (a["write_id"] for a in _to_the_end(daemon, write_id))
    return first, last


def test_a_revert_of_a_revert_too_large_names_the_row_of_the_first_of_its_calls(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body before the revert is in the row of the first of its calls: the
    last read a body the first had moved already."""
    first, last = _reverted_in_two_calls(daemon, fake, monkeypatch)
    priced(monkeypatch, 100, patch=97)  # the reads (3), the append, the read after (2)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(last)

    assert answer["code"] == "body_too_large", answer
    _the_way_by_hand(answer["error"], first)
    assert {method for method, _path in daemon.sent(writes_only=False)} == {"GET"}


def test_a_revert_of_a_revert_too_large_names_no_row_of_a_revert_journaled_without_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A revert of the replace by a daemon before this one failed part way and
    kept no `left`, the body since put by hand as the replace left it: the revert
    made in two calls after it did not go on from that row, and the body before
    it is in the row of the first of the two."""
    write_id, _before, after = _replaced(daemon, fake, old=2, new=5)
    left_by_replace = _row(daemon, write_id)["version_after"]
    journaled_revert(daemon, write_id, "failed", reason="notion_error",
                     before_json=json.dumps(after), version_before=left_by_replace,
                     after_json=json.dumps({"written": 2, "of": 2, "trashed": 1, "of_old": 5}),
                     version_after="unknown")
    priced(monkeypatch, 9)  # the reads (3), an append, the read after (2), three trashes
    first, last = (a["write_id"] for a in _to_the_end(daemon, write_id))
    priced(monkeypatch, 100, patch=97)  # the reads (3), the append, the read after (2)

    answer = daemon.revert(last)

    assert answer["code"] == "body_too_large", answer
    _the_way_by_hand(answer["error"], first)


def test_a_revert_of_a_revert_of_an_append_to_too_many_blocks_puts_back_only_its_own(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An append to a body of more blocks than a call writes, reverted in two
    calls: the body before that revert is too many blocks for one call to write,
    but its revert writes only the blocks the two calls took out."""
    priced(monkeypatch, 100, get=0.77, patch=2.5, delete=0.85)
    _put(fake, P1, [block("bulleted_list_item", f"old {n}", children=[
        block("bulleted_list_item", f"old {n}.{m}") for m in range(100)]) for n in range(11)])
    done = _append(daemon, "a\n\nb\n\nc\n\nd\n\ne\n")
    assert done["ok"] is True, done
    priced(monkeypatch, 17)  # the reads before (14) and three trashes
    _first, last = (a["write_id"] for a in _to_the_end(daemon, done["write_id"]))
    priced(monkeypatch, 100, get=0.77, patch=2.5, delete=0.85)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(last)

    assert answer["ok"] is True and answer["written"] == 5, answer
    assert answer["body_version"] == done["body_version"]
    assert [method for method, _path in daemon.sent(writes_only=False) if method != "GET"] == ["PATCH"]


def test_a_revert_of_a_revert_broken_off_names_the_row_of_the_first_of_its_calls(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, last = _reverted_in_two_calls(daemon, fake, monkeypatch)
    priced(monkeypatch, 100)
    fake.fail(APPENDS, 502, 1, method="PATCH", applied=True)

    lost = daemon.revert(last)

    assert lost["code"] == "outcome_unknown", lost
    _the_way_by_hand(lost["error"], first)
    again = daemon.revert(last)
    assert again["code"] == "invalid_value", again
    _the_way_by_hand(again["error"], first)


def test_a_revert_of_a_revert_that_left_the_body_before_then_an_edit_names_the_first_row(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revert of a revert made in two calls wrote the body before back and
    failed to read it; then someone edits the body. The refusal names the call
    broken off and the one it reverts, and the body before in the row of the
    first of the two calls."""
    first, last = _reverted_in_two_calls(daemon, fake, monkeypatch)
    priced(monkeypatch, 100)
    fake.fail(APPENDS, 400, 1, method="GET", after=1)  # the read back
    stopped = daemon.revert(last)
    assert stopped["code"] == "partial_write", stopped
    _edited(fake, fake.block_ids(P1)[0])

    answer = daemon.revert(last)

    assert answer["code"] == "version_conflict", answer
    assert (f"write {stopped['write_id']}, a revert of write {last} broken off, left all "
            "of the body before at the end of the page") in answer["error"], answer
    _the_way_by_hand(answer["error"], first)


def test_a_revert_of_a_revert_whose_body_was_edited_names_the_row_of_the_first_of_its_calls(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, last = _reverted_in_two_calls(daemon, fake, monkeypatch)
    priced(monkeypatch, 100)

    _by_hand_with_the_edit(daemon, fake, last, first, "version_conflict")


def test_a_revert_of_a_revert_whose_body_is_not_known_names_the_row_of_the_first_of_its_calls(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, last = _reverted_in_two_calls(daemon, fake, monkeypatch)
    priced(monkeypatch, 100)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET version_after = 'unknown' WHERE id = ?", (last,))

    _by_hand_with_the_edit(daemon, fake, last, first, "version_conflict")


def test_a_revert_of_a_revert_stopped_in_its_second_call_names_the_row_of_the_first(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Each of its two calls wrote a part of the body before; at the second someone took a
    block away too, so the body it left is not known. Its own row holds the body with the part
    of the first call in it, which is not the one to put back."""
    assert _append(daemon, DEEP)["ok"] is True
    done = _replace(daemon, "new\n")
    calls = []
    for then in (lambda: None, lambda: fake.put_children(P1, fake._children[P1][:-1])):
        fake.fail("/children$", 400, 1, method="PATCH", after=1, code="validation_error", then=then)
        calls.append(daemon.revert(done["write_id"]))
        assert calls[-1]["code"] == "partial_write", calls[-1]
    first, second = (_row(daemon, one["write_id"]) for one in calls)
    assert json.loads(first["before_json"]) == "new\n" != json.loads(second["before_json"])
    assert second["version_after"] == "unknown", second

    _by_hand_with_the_edit(daemon, fake, second["id"], first["id"], "invalid_value")


# -- an append reverted by the body before it ------------------------------------------


def test_an_append_whose_blocks_were_kept_is_not_said_to_be_journaled_without_them(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A part of its revert reverted, the append goes back by the body before it,
    as one journaled before its blocks were kept by id does. Refused there for the
    body it would erase, it is not told to be such a row: its row keeps them.

    The row of the append is set to the version of a body with a colour in it: the
    revert of the part wrote the body from markdown, and no call leaves one that
    markdown does not carry at the version the append left."""
    _put(fake, P1, [block("paragraph", "kept")])
    done = _append(daemon, "a\n\nb\n\nc\n\nd\n\ne\n")
    priced(monkeypatch, 6)  # the reads before (3) and three trashes
    part = daemon.revert(done["write_id"])
    assert part["ok"] is True and len(part["left"]) == 2, part
    priced(monkeypatch, 100)
    _to_the_end(daemon, part["write_id"])
    fake._children[P1][0]["paragraph"]["color"] = "red"
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET version_after = ? WHERE id = ?",
                            (daemon.read_ok()["body_version"], done["write_id"]))
    daemon.mark = len(fake.requests)

    answer = daemon.revert(done["write_id"])

    assert answer["code"] == "invalid_value", answer
    _the_way_by_hand(answer["error"], done["write_id"])
    assert "journaled before" not in answer["error"], answer
    assert {method for method, _path in daemon.sent(writes_only=False)} == {"GET"}


# -- a block gone once the body before stood written -----------------------------------


def test_a_block_moved_away_while_the_body_before_is_written_is_said_of_the_body_as_read(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The body read then is the blocks that stood and the body before after
    them, not one the write left as it was."""
    write_id, _before, _after = _replaced(daemon, fake, old=3, new=2)
    new = fake.block_ids(P1)
    fake.slow("PATCH", lambda: _moved_away(fake, new[1]))

    answer = daemon.revert(write_id)

    assert answer["code"] == "partial_write", answer
    assert (f"block {new[1]} is no longer in the body, though the body reads as the blocks "
            "that stood in it with the body before written after them: the block was moved "
            "or trashed, and one like it may stand in its place; 3 of 3 blocks were written"
            ) in answer["error"], answer
    assert "as it was left" not in answer["error"], answer
    _the_way_by_hand(answer["error"], write_id)


def test_the_first_block_moved_away_while_the_body_before_is_written_is_not_trashed(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Nor is the first of the blocks passed over: by its id a DELETE would reach
    it on the page it was moved to."""
    write_id, _before, _after = _replaced(daemon, fake, old=3, new=2)
    new = fake.block_ids(P1)
    trashed = fake.deletes()
    fake.slow("PATCH", lambda: _moved_away(fake, new[0]))

    answer = daemon.revert(write_id)

    assert answer["code"] == "partial_write", answer
    assert f"block {new[0]} is no longer in the body" in answer["error"], answer
    assert fake.deletes() == trashed


def test_a_block_left_gone_before_a_revert_again_is_said_of_the_body_as_it_was_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_id, _stood, new, _before = _stopped_before_the_trash(daemon, fake, old=2, new=5)
    priced(monkeypatch, 6)
    assert daemon.revert(write_id)["left"] == new[3:]
    _moved_away(fake, new[4])

    answer = daemon.revert(write_id)

    assert answer["code"] == "version_conflict", answer
    assert (f"block {new[4]} is no longer in the body, though the body reads as it was left: "
            "the block was moved or trashed, and one like it may stand in its place; nothing "
            "was written") in answer["error"], answer
