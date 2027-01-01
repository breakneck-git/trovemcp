"""A `revert` refused for an edit says which blocks of the body Trove wrote by their ids, which
the rows of the journal keep: someone may have added a block that reads the same. A row that
does not name all of them is never said to. Notion is the fake on 127.0.0.1; every id and text
is invented.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from daemon import P1, Daemon
from db_fixtures import NOW_DT, settings_for
from fake_notion import FakeNotion
from test_append_body import _append
from test_body import block
from test_read_body import _put
from test_revert_append_put_back import _past_keep
from test_revert_by_hand_walked import NEW, _broken_revert, _walk
from test_revert_edited_by_hand import _before, _refused, _write
from test_revert_lands_after_asked import _stopped_on_the_way
from test_revert_replace_broken_off import APPENDS
from test_revert_replace_in_place import _replace, _row, _to_the_end
from test_write_killed_body import _killed
from test_write_stopped import started  # noqa: F401 - a fixture

from trove import write_protocol
from trove.catalog import Catalog
from trove.notion import WriteUncertain
from trove.server import Tools
from trove.sync import body_write
from trove.sync.write_journal import Journal, close_stopped

NAMES = re.compile(r"'(made|written_ids)' in 'after' of (write \d+(?: and of write \d+)*) names "
                   r"them \(list_writes id=\d+(?:, id=\d+)*\)")
SAME_TEXT = "only the page history in Notion tells one from a block someone added with the same text"
NOT_HELD = "the journal does not hold their text"
UNANSWERED = "those of a request whose answer its row does not hold"
LONG = "".join(f"new {n}\n\n" for n in range(102))


def _after(daemon: Daemon, write_id: int) -> dict[str, Any]:
    held = json.loads(_row(daemon, write_id)["after_json"])
    assert isinstance(held, dict)
    return held


def _listed(daemon: Daemon, **asked: Any) -> dict[str, Any]:
    """A row of the journal as `list_writes` answers it."""
    catalog = Catalog(settings_for(daemon.root / "t.db"), now=lambda: NOW_DT)
    row = Tools(catalog).list_writes(**asked)["writes"][0]
    assert isinstance(row, dict)
    return row


def _named(daemon: Daemon, said: str) -> dict[int, list[str]]:
    """The blocks the way `said` names by id, by the write that wrote them."""
    return {int(row): _listed(daemon, id=int(row))["after"][key]
            for key, rows in NAMES.findall(said) for row in re.findall(r"\d+", rows)}


def _same_text_added(fake: FakeNotion, text: str) -> str:
    """Someone adds a block that reads as one Trove wrote, right after that one: its id."""
    now = list(fake._children[P1])
    at = next(n for n, b in enumerate(now)
              if b["paragraph"]["rich_text"][0]["plain_text"] == text)
    fake.put_children(P1, [*now[:at + 1], block("paragraph", text), *now[at + 1:]])
    return fake.block_ids(P1)[at + 1]


def _not_named(daemon: Daemon, fake: FakeNotion) -> set[str]:
    """The blocks of the page no row of the journal names: those of before the first write."""
    wrote = {block_id for row in daemon.writes() for key in ("made", "written_ids")
             for block_id in json.loads(row["after_json"] or "{}").get(key, [])}
    return {block_id for block_id in fake.block_ids(P1) if block_id not in wrote}


def _done(answer: dict) -> int:
    assert answer["ok"] is True and answer.get("left", []) == [], answer
    return int(answer["write_id"])


@pytest.mark.parametrize("wrote", [
    "the replace", "its revert", "the revert of its revert", "the revert of that of an append",
    "the reverts that put an append back"])
def test_the_blocks_trove_wrote_are_told_by_their_ids_from_one_added_with_the_same_text(
    daemon: Daemon, fake: FakeNotion, wrote: str
) -> None:
    """The way the refusal names, walked: the block someone added stays, whatever it reads."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    text = "new 1"
    if wrote in ("the replace", "its revert"):
        asked = _done(_replace(daemon, NEW))
        writers = [asked]
        if wrote == "its revert":
            asked, text = _done(daemon.revert(asked)), "old 1"
            writers = [writers[0], asked]
    elif wrote == "the reverts that put an append back":
        # The first puts the blocks back by one append, and its revert is broken off.
        write_id = _done(_append(daemon, NEW))
        asked = _done(daemon.revert(_done(daemon.revert(write_id))))
        fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", after=2, code="validation_error")
        broken = daemon.revert(asked)
        assert broken["code"] == "partial_write", broken
        writers = [write_id, asked, _done(daemon.revert(broken["write_id"]))]
    else:
        # Broken off among its trashes: that of a replace had written the body before by then.
        op = "append_body" if wrote.endswith("an append") else "replace_body"
        asked, by, _ = _broken_revert(daemon, fake, op, "trashes", old=3)
        writers = [asked, *([by] if op == "replace_body" else []), _done(daemon.revert(by))]
    was, old = fake.block_ids(P1), _not_named(daemon, fake)
    theirs = _same_text_added(fake, text)

    said = _refused(daemon, fake, asked)

    named = _named(daemon, said)
    of_the_first = {writers[0]: _after(daemon, writers[0])["made"]} \
        if "'made' in 'after' of it names them" in said else {}
    assert sorted({**of_the_first, **named}) == writers, said
    assert SAME_TEXT not in said and NOT_HELD not in said, said
    ours = {b for ids in (*of_the_first.values(), *named.values()) for b in ids}
    assert set(was) == (set(was) & ours) | old and not ours & old and theirs not in ours, said
    back = re.search(r"'before' of write (\d+) \(tool list_writes\)", said)
    assert back is not None, said
    gone = [b for b in fake.block_ids(P1) if b in ours | old]
    body = _before(daemon, int(back[1]))
    _write(daemon, "append_body", markdown=body)
    _write(daemon, "delete_blocks", block_ids=gone)
    assert fake.block_ids(P1)[0] == theirs
    assert daemon.read_ok()["markdown"] == f"{text}\n\n{body}"


def test_a_row_that_names_the_blocks_it_wrote_lists_those_of_the_top_level_in_their_order(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    write_id = _done(_replace(daemon, "- one\n    - under one\n- two\n"))

    assert _after(daemon, write_id) == {"written": 3, "of": 3, "trashed": 1, "of_old": 1,
                                        "written_ids": fake.block_ids(P1)}
    by = _done(daemon.revert(write_id))
    assert _after(daemon, by)["written_ids"] == fake.block_ids(P1)
    assert "written_whole" not in _after(daemon, by)


def test_a_write_that_wrote_no_block_keeps_no_list_of_them(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "old")])

    emptied = _after(daemon, _done(_replace(daemon, "")))
    _put(fake, P1, [block("paragraph", "old")])
    taken_out = _after(daemon, _done(daemon.revert(_done(_append(daemon, NEW)))))

    assert not {"written_ids", "written_whole"} & (emptied.keys() | taken_out.keys())


def test_an_append_keeps_the_blocks_it_made_as_ever(daemon: Daemon, fake: FakeNotion) -> None:
    _put(fake, P1, [block("paragraph", "old")])

    kept = _after(daemon, _done(_append(daemon, NEW)))

    assert kept == {"written": 4, "of": 4, "made": fake.block_ids(P1)[1:], "made_whole": True}


# -- a list that does not name all -------------------------------------------------------


@pytest.mark.parametrize("nth", [0, 1], ids=["the first request", "the second"])
@pytest.mark.parametrize("how", ["its answer lost", "one id short", "an answer not read"])
@pytest.mark.parametrize("by", ["the replace", "its revert"])
def test_a_list_short_of_a_block_is_never_said_to_name_them_all(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, by: str, how: str, nth: int
) -> None:
    """The blocks of one request are on the page, and the row does not know their ids."""
    old = 102 if by == "its revert" else 1
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(old)])
    asked = 0
    if by == "its revert":
        asked = _done(_replace(daemon, NEW))
    real, sent = daemon.client.append_block_children, list[int]()

    def put(block_id: str, body: dict) -> dict:
        answer = real(block_id, body)
        sent.append(1)
        if len(sent) != nth + 1 or how == "its answer lost":
            return answer
        listed = answer["results"]
        return {**answer, "results": listed[:-1] if how == "one id short" else [{}, *listed]}

    if how == "its answer lost":
        fake.fail(APPENDS, 502, 1, method="PATCH", after=nth, applied=True)
    with monkeypatch.context() as short:
        short.setattr(daemon.client, "append_block_children", put)
        answer = daemon.revert(asked) if asked else _replace(daemon, LONG)

    assert answer["ok"] is False and answer["code"] != "internal_error", answer
    kept = _after(daemon, answer["write_id"])
    assert kept["written_whole"] is False, kept
    there = fake.block_ids(P1)
    assert set(kept.get("written_ids", [])) < set(there[-102:] if nth else there), kept
    assert len(kept.get("written_ids", [])) == 100 * nth, kept
    _same_text_added(fake, "old 0")
    said = str(daemon.revert(asked or answer["write_id"])["error"])
    assert answer["write_id"] not in _named(daemon, said), said
    assert SAME_TEXT in said or NOT_HELD in said or not asked, said


@pytest.mark.parametrize(("nth", "named"), [(2, False), (3, True)],
                         ids=["as it writes", "once it wrote all"])
def test_what_a_revert_wrote_whose_daemon_stopped_is_told_by_id_only_where_its_row_has_all(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, nth: int, named: bool
) -> None:
    """Two requests write the body before back, and the third is the first trash: from there the
    next call goes on."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(102)])
    write_id = _done(_replace(daemon, NEW))
    _stopped_on_the_way(daemon, fake, monkeypatch, write_id, nth)
    stopped = daemon.writes()[-1]["id"]
    asked = _to_the_end(daemon, write_id)[-1]["write_id"] if named else write_id
    _same_text_added(fake, "old 0")

    said = str(daemon.revert(asked)["error"])

    assert sorted(_named(daemon, said)) == [write_id, *([stopped] if named else [])], said
    assert (SAME_TEXT in said) is not named, said


def _walked(daemon: Daemon, fake: FakeNotion, said: str, wrote: str) -> None:
    """The way `said` names, done by what it says alone: the body before stands, and no more."""
    back = re.search(r"'before' of write (\d+) \(tool list_writes\)", said)
    assert back is not None, said
    _walk(daemon, fake, said, int(back[1]), wrote)
    assert daemon.read_ok()["markdown"] == _before(daemon, int(back[1]))


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
@pytest.mark.parametrize("lands", [True, False], ids=["it lands", "someone adds a block"])
@pytest.mark.parametrize("how", ["lost", "stopped"])
def test_blocks_made_by_a_request_with_no_answer_are_never_said_to_be_named(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str, lands: bool
) -> None:
    """The revert that puts an append back keeps in `made` what was answered, none here. The
    chain goes on past it, and its request lands then: a second copy, which no row names."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    undone = _done(daemon.revert(_done(_append(daemon, NEW))))
    late = list[tuple[str, dict]]()

    def put(block_id: str, body: dict) -> dict:
        late.append((block_id, body))
        if how == "lost":
            raise WriteUncertain("no answer")
        raise KeyboardInterrupt

    with monkeypatch.context() as away:
        away.setattr(daemon.client, "append_block_children", put)
        if how == "lost":
            daemon.revert(undone)
        else:
            with pytest.raises(json.JSONDecodeError):  # no answer at all
                daemon.revert(undone)
    unsure = daemon.writes()[-1]
    assert unsure["state"] == ("unknown" if how == "lost" else "failed")
    assert _after(daemon, unsure["id"])["made"] == []
    again = _done(daemon.revert(undone))
    fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", after=2, code="validation_error")
    broken = daemon.revert(again)
    assert broken["code"] == "partial_write", broken
    last = _done(daemon.revert(broken["write_id"]))
    if lands:
        daemon.client.append_block_children(*late[0])
    else:
        _same_text_added(fake, "old 1")

    for asked in (again, last):
        said = _refused(daemon, fake, asked)
        assert sorted(_named(daemon, said)) == [again, last], said
        assert f"but for those of write {unsure['id']}; their text is in 'before' of" in said, said
        assert SAME_TEXT in said, said
    if lands:
        _walked(daemon, fake, said, NEW)


@pytest.mark.parametrize("asked", [1, 3])
@pytest.mark.parametrize("how", ["lost", "stopped"])
def test_an_append_that_lost_an_answer_names_all_but_what_that_request_wrote(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str, asked: int
) -> None:
    """Its second request lands after the reverts that closed its row by the first."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(2)])
    real, late = daemon.client.append_block_children, list[tuple[str, dict]]()
    kept = list[str]()

    def put(block_id: str, body: dict) -> dict:
        late.append((block_id, body))
        if len(late) == 2:
            kept.append(daemon.writes()[0]["after_json"])
            raise WriteUncertain("no answer")
        return real(block_id, body)

    with monkeypatch.context() as away:
        away.setattr(daemon.client, "append_block_children", put)
        assert _append(daemon, LONG)["code"] == "outcome_unknown"
    if how == "stopped":  # the row as it stood when the request went
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET state = 'pending', reason = NULL, "
                                "version_after = NULL, after_json = ?", (kept[0],))
        close_stopped(daemon.conn)
    with monkeypatch.context() as in_parts:
        in_parts.setattr(write_protocol, "trashes_max", lambda: 20)
        for row in (1, 2):
            part = daemon.revert(row)
            assert part["ok"] is True and part["left"], part
    was = fake.block_ids(P1)
    real(*late[1])
    came = set(fake.block_ids(P1)) - set(was)
    assert len(came) == 2 and not came & set(_after(daemon, 1)["made"])

    said = _refused(daemon, fake, asked)

    assert ("'made' in 'after' of it names them, their text is in 'before' of write 2, but for "
            f"{UNANSWERED}: the journal does not hold the text of these, only the page history in "
            "Notion tells") in said and NOT_HELD not in said, said
    _walked(daemon, fake, said, LONG)


@pytest.mark.parametrize("op", ["an append", "the revert of its revert"])
def test_by_hand_the_blocks_of_a_request_whose_answer_was_lost_are_told_from_those_named(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    if op != "an append":
        undone = _done(daemon.revert(_done(_append(daemon, LONG))))
    real, sent = daemon.client.append_block_children, list[int]()

    def put(block_id: str, body: dict) -> dict:
        answer = real(block_id, body)
        sent.append(1)
        if len(sent) == 2:
            raise RuntimeError("broke")
        return answer

    with monkeypatch.context() as away:
        away.setattr(daemon.client, "append_block_children", put)
        broken = _append(daemon, LONG) if op == "an append" else daemon.revert(undone)
    assert broken["code"] == "partial_write", broken
    assert len(_after(daemon, broken["write_id"])["made"]) == 100
    assert len(fake.block_ids(P1)) == 1 + 102

    said = _refused(daemon, fake, broken["write_id"], code="invalid_value")

    assert said.endswith(f'the blocks "made" in the row\'s `after` names, and {UNANSWERED}, which '
                         "only the page history in Notion tells"), said


def _broke_after_its_last_answer(daemon: Daemon, fake: FakeNotion,
                                 monkeypatch: pytest.MonkeyPatch, op: str) -> int:
    """A write of 102 blocks that failed once Notion had answered each request of it."""
    _put(fake, P1, [block("paragraph", "old")])
    if op != "an append":
        undone = _done(daemon.revert(_done(_append(daemon, LONG))))

    def broke(*_given: Any, **_fields: Any) -> dict:
        raise RuntimeError("broke")

    with monkeypatch.context() as away:
        away.setattr(body_write, "finished", broke)
        broken = _append(daemon, LONG) if op == "an append" else daemon.revert(undone)
    assert broken["code"] == "partial_write", broken
    kept = _after(daemon, broken["write_id"])
    assert (kept["written"], kept["of"]) == (102, 102), kept
    return int(broken["write_id"])


@pytest.mark.parametrize("op", ["an append", "the revert of its revert"])
def test_a_write_that_failed_once_all_of_it_was_answered_names_all_it_made(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    write_id = _broke_after_its_last_answer(daemon, fake, monkeypatch, op)
    made = _after(daemon, write_id)["made"]

    said = _refused(daemon, fake, write_id, code="invalid_value")

    assert said.endswith('the blocks "made" in the row\'s `after` names'), said
    for at in range(0, len(made), 60):
        _write(daemon, "delete_blocks", block_ids=made[at:at + 60])
    assert daemon.read_ok()["markdown"] == "old\n"


@pytest.mark.parametrize("kept", [
    {"of": None}, {"of": None, "written": None}, {"of": "x"}, {"written": "x"},
    {"of": "x", "written": "x"}, {"of": [1]}, {"written": True}],
    ids=["no of", "neither", "of a text", "written a text", "both a text", "of a list",
         "written a flag"])
def test_a_row_whose_counts_are_gone_or_spoiled_is_not_said_to_name_all(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, kept: dict[str, Any]
) -> None:
    write_id = _broke_after_its_last_answer(daemon, fake, monkeypatch, "an append")
    held = {key: value for key, value in {**_after(daemon, write_id), **kept}.items()
            if value is not None}
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(held), write_id))

    said = _refused(daemon, fake, write_id, code="invalid_value")

    spoiled = [key for key in kept if kept[key] is not None]
    assert ("cannot be reverted" if spoiled else UNANSWERED) in said, said
    assert not said.endswith("names"), said


# -- a revert whose daemon was killed, closed by the next as one that moved nothing -------

CHILDREN = rf"^/v1/blocks/{P1}/children$"
TRASHES = "^/v1/blocks/[^/]+$"


def _broken_off_and_undone(daemon: Daemon, fake: FakeNotion, write_id: int) -> int:
    """The revert of `write_id`, which put an append back, broken off, and the revert of that."""
    fake.fail(TRASHES, 400, 1, method="DELETE", after=2, code="validation_error")
    broken = daemon.revert(write_id)
    assert broken["code"] == "partial_write", broken
    return _done(daemon.revert(broken["write_id"]))


@pytest.mark.parametrize("op", ["a replace", "an append"])
def test_a_revert_killed_as_it_wrote_is_told_of_once_its_request_lands(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    """The next revert found the body as it was and closed the row with nothing in it; the blocks
    come after, and no row names them."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    write_id = _done((_replace if op == "a replace" else _append)(started[-1], NEW))
    undone = write_id if op == "a replace" else _done(started[-1].revert(write_id))
    daemon, killed = _killed(started, short_dir, fake, "PATCH", CHILDREN, 1, False,
                             op="revert", write_id=undone)
    late = next(r for r in reversed(fake.requests) if r[0] == "PATCH")
    last = _done(daemon.revert(undone))
    row = _row(daemon, killed)
    assert (row["state"], row["reason"], row["after_json"]) == ("failed", "not_landed", "{}")
    named = [write_id, last]
    if op == "an append":
        named.append(last := _broken_off_and_undone(daemon, fake, last))
    was = set(fake.block_ids(P1))
    daemon.client.append_block_children(P1, late[2])
    came = set(fake.block_ids(P1)) - was
    assert came and came <= _not_named(daemon, fake)

    said = _refused(daemon, fake, last)

    assert sorted({write_id, *_named(daemon, said)}) == named, said
    assert f"but for those of write {killed}; their text is in 'before' of" in said, said
    assert SAME_TEXT in said, said
    _walked(daemon, fake, said, NEW)


def test_a_revert_with_blocks_to_trash_alone_is_told_of_with_care_and_takes_no_one_elses(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    """The blocks before the replace all stood, so its revert was to write none; killed at its
    first trash, its row does not say so."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    fake.fail(TRASHES, 400, 1, method="DELETE", code="validation_error")
    part = _replace(started[-1], NEW)
    assert part["code"] == "partial_write", part
    write_id = part["write_id"]
    daemon, killed = _killed(started, short_dir, fake, "DELETE", TRASHES, 1, False,
                             op="revert", write_id=write_id)
    last = _done(daemon.revert(write_id))
    assert _row(daemon, killed)["after_json"] == "{}"
    assert _after(daemon, last)["written"] == 0
    theirs = block("paragraph", "theirs")
    fake.put_children(P1, [*fake._children[P1], theirs])

    said = _refused(daemon, fake, last)

    assert "any that a revert wrote among them (their text is in 'before' of write " \
        f"{write_id}; {SAME_TEXT})" in said, said
    back = re.search(r"'before' of write (\d+) \(tool list_writes\)", said)
    assert back is not None, said
    _walk(daemon, fake, said, int(back[1]), NEW)
    assert fake.block_ids(P1)[0] == theirs["id"]
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{_before(daemon, int(back[1]))}"


@pytest.mark.parametrize(("op", "at"), [
    ("an append", "its first trash"), ("an append", "its read"), ("a replace", "its read")])
def test_a_revert_killed_that_wrote_no_block_is_not_said_to_have(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, op: str, at: str  # noqa: F811
) -> None:
    """Its row says that it had blocks to trash alone (`left`), or that no request of it went."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    write_id = _done((_replace if op == "a replace" else _append)(started[-1], NEW))
    method, path = ("DELETE", TRASHES) if at == "its first trash" else ("GET", CHILDREN)
    daemon, killed = _killed(started, short_dir, fake, method, path, 1, False,
                             op="revert", write_id=write_id)
    last = _done(daemon.revert(write_id))
    row = _row(daemon, killed)
    assert (row["state"], row["reason"]) == ("failed", "not_landed"), dict(row)
    assert {"left", "unsent"} & _after(daemon, killed).keys(), dict(row)
    if op == "an append":
        last = _broken_off_and_undone(daemon, fake, _done(daemon.revert(last)))
    _same_text_added(fake, "old 1")

    said = _refused(daemon, fake, last)

    assert SAME_TEXT not in said and f"of write {killed}" not in said, said


def test_an_append_notion_refused_part_way_names_all_it_made(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Every request of it was answered."""
    _put(fake, P1, [block("paragraph", "old")])
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error")
    part = _append(daemon, LONG)
    assert part["code"] == "partial_write", part
    fake.clear_failures()
    undone = _done(daemon.revert(part["write_id"]))
    back = _done(daemon.revert(undone))
    fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="DELETE", after=2, code="validation_error")
    broken = daemon.revert(back)
    last = _done(daemon.revert(broken["write_id"]))
    _same_text_added(fake, "new 1")

    said = _refused(daemon, fake, last)

    assert "itself wrote among them ('made' in 'after' of it names them)" in said, said


def test_a_revert_that_lost_the_answer_to_a_trash_names_all_it_wrote(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each request that writes was answered by then."""
    _put(fake, P1, [block("paragraph", "old 0"), block("paragraph", "old 1")])
    write_id = _done(_replace(daemon, NEW))
    with monkeypatch.context() as away:
        away.setattr(daemon.client, "delete_block", _no_answer)
        lost = daemon.revert(write_id)
    assert lost["code"] == "outcome_unknown" and "versions" in _after(daemon, lost["write_id"])
    last = _done(daemon.revert(write_id))
    _same_text_added(fake, "old 1")

    said = _refused(daemon, fake, last)

    assert sorted(_named(daemon, said)) == [write_id, lost["write_id"]], said
    assert SAME_TEXT not in said, said


def _no_answer(block_id: str) -> dict:
    raise WriteUncertain("no answer")


def test_a_request_notion_refused_leaves_the_list_whole(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Nothing of that one landed: the blocks of those before it are all there are."""
    _put(fake, P1, [block("paragraph", "old")])
    fake.fail(APPENDS, 400, 1, method="PATCH", after=1, code="validation_error")

    part = _replace(daemon, LONG)

    assert part["code"] == "partial_write", part
    kept = _after(daemon, part["write_id"])
    assert kept["written_ids"] == fake.block_ids(P1)[1:] and len(kept["written_ids"]) == 100, kept
    assert "written_whole" not in kept, kept


def test_a_block_under_one_it_wrote_whose_answer_was_lost_leaves_the_list_whole(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The list is of the top level, and what is under a block goes with it."""
    _put(fake, P1, [block("paragraph", "old")])
    deep = "- a\n    - b\n        - c\n            - d\n"
    fake.fail("/children$", 502, 1, method="PATCH", after=1, applied=True)

    lost = _replace(daemon, deep)

    assert lost["code"] in ("outcome_unknown", "partial_write"), lost
    kept = _after(daemon, lost["write_id"])
    assert kept["written_ids"] == fake.block_ids(P1)[1:], kept
    assert "written_whole" not in kept, kept


# -- a row without the list, or with one not to go by ------------------------------------

SPOILED: dict[str, dict[str, Any]] = {
    "no list": {"written_ids": None}, "a text": {"written_ids": "x"}, "numbers": {"written_ids": [1]},
    "no ids": {"written_ids": ["x"]}, "none of them": {"written_ids": []},
    "one twice": {"written_ids": [P1, P1]}, "an object": {"written_ids": {P1: 1}},
    "not whole": {"written_whole": False}, "a word for whole": {"written_whole": "no"},
    "null for whole": {"written_whole": ...}}


def _spoil(daemon: Daemon, write_id: int, how: str) -> None:
    kept = {**_after(daemon, write_id), **SPOILED[how]}
    kept = {key: None if held is ... else held for key, held in kept.items() if held is not None}
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(kept), write_id))


@pytest.mark.parametrize("how", SPOILED)
def test_a_row_whose_list_is_not_to_go_by_has_the_words_of_one_without_it(
    daemon: Daemon, fake: FakeNotion, how: str
) -> None:
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    write_id = _done(_replace(daemon, NEW))
    _spoil(daemon, write_id, how)
    by = _done(daemon.revert(write_id))  # it goes by none of it
    assert daemon.read_ok()["markdown"] == "old 0\n\nold 1\n\nold 2\n"
    _spoil(daemon, by, how)
    _same_text_added(fake, "old 1")

    said = _refused(daemon, fake, by)

    assert _named(daemon, said) == {}, said
    assert (f"any that write {write_id} itself wrote among them (their text is in 'before' of "
            f"write {by}; {SAME_TEXT}), any that a revert wrote among them (their text is in "
            f"'before' of write {write_id}; {SAME_TEXT}), but none") in said, said


def test_of_two_reverts_one_of_which_names_its_blocks_the_other_is_told_by_text(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    write_id = _done(_replace(daemon, NEW))
    first = _done(daemon.revert(write_id))
    second = _done(daemon.revert(first))
    _spoil(daemon, first, "no list")
    _same_text_added(fake, "new 1")

    said = _refused(daemon, fake, second)

    assert sorted(_named(daemon, said)) == [write_id, second], said
    assert (f"names them (list_writes id={write_id}); their text is in 'before' of write {first}), "
            "any that a revert wrote") in said, said
    assert (f"names them (list_writes id={second}), but for those of write {first}; their text "
            f"is in 'before' of write {write_id} and of write {first}; {SAME_TEXT})") in said, said


def test_past_the_keep_the_ids_are_gone_with_the_text(daemon: Daemon, fake: FakeNotion) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    write_id = _done(_replace(daemon, NEW))

    _past_keep(daemon, write_id)

    assert "written_ids" not in (_row(daemon, write_id)["after_json"] or "")


def test_the_list_is_kept_by_no_write_to_the_journal_of_its_own(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As before there was a list: each keeps the body it read, and the revert that it sent a
    request and that the body before stands."""
    _put(fake, P1, [block("paragraph", "old")])
    done = list[str]()

    def told(name: str) -> None:
        real = getattr(Journal, name)

        def call(*given: Any, **fields: Any) -> Any:
            done.append(name)
            return real(*given, **fields)

        monkeypatch.setattr(Journal, name, call)

    for name in ("open", "sending", "update", "close"):
        told(name)

    write_id = _done(_replace(daemon, LONG))
    of_the_replace = [*done]
    done.clear()
    _done(daemon.revert(write_id))

    assert of_the_replace == ["open", "update", "close"]
    assert done == ["open", "update", "sending", "update", "close"]


# -- list_writes -------------------------------------------------------------------------


@pytest.mark.parametrize("count", [10, 300])
def test_the_list_of_writes_leaves_the_ids_out_and_the_row_by_its_id_has_them(
    daemon: Daemon, fake: FakeNotion, count: int
) -> None:
    _put(fake, P1, [block("paragraph", "old")])
    write_id = _done(_replace(daemon, "".join(f"new {n}\n\n" for n in range(count))))

    row = _listed(daemon)
    whole = _listed(daemon, id=write_id)

    counts = {"written": count, "of": count, "trashed": 1, "of_old": 1}
    assert row["id"] == write_id and row["after"] == {**counts, "written_ids_cut": True}, row
    assert "after_cut" not in row and "after_chars" not in row, row
    assert whole["after"] == {**counts, "written_ids": fake.block_ids(P1)}, whole


def test_a_property_named_as_the_list_is_shown_as_any(daemon: Daemon, fake: FakeNotion) -> None:
    """The rows of other writes hold the names people gave."""
    _put(fake, P1, [block("paragraph", "old")])
    write_id = _done(_replace(daemon, NEW))
    held = {"written_ids": {"type": "number", "number": 1}}
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(held), write_id))

    assert _listed(daemon)["after"] == held
