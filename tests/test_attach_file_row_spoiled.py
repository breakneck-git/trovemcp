"""A file sent again where the journal row of the write that put it there, or may have, is spoiled
inside: what it holds is an object still, but a value in it is of no form a write keeps.

The call is answered by the number of that row and the key in it: no second file is put there, and
what stood in the row is not said nor sent to Notion. A row of another write, spoiled, stops no
call that it does not bear on. The calls go by the socket of the daemon, Notion is the fake on
127.0.0.1. Every id, name and value is invented.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from daemon import Daemon
from fake_notion import FakeNotion
from test_attach_file import folder, sender  # noqa: F401 - fixtures
from test_spoiled_journal import PLACE, PLACES, Place

GONE = "<gone>"
# What no write keeps anywhere, and no answer is to say.
WORDS = "spoiled-words"
NUMBER = 987654
NO_TEXT = [NUMBER, [WORDS], {"a": WORDS}, None]


def _spoil(daemon: Daemon, write_id: int, key: str, value: Any) -> dict[str, Any]:
    """The row of the write once `key` in it is `value`."""
    (row,) = (r for r in daemon.writes() if r["id"] == write_id)
    kept = {**json.loads(row["after_json"]), key: value}
    if value == GONE:
        del kept[key]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (json.dumps(kept), write_id))
    return next(r for r in daemon.writes() if r["id"] == write_id)


def _cases(cases: list[tuple[str, str, list[Any]]]) -> pytest.MarkDecorator:
    return pytest.mark.parametrize(("place", "key", "value"), [
        pytest.param(PLACES[name], key, value, id=f"{name}-{key}-{json.dumps(value)}")
        for name, key, values in cases for value in values])


def _not_said(daemon: Daemon, answer: dict[str, Any]) -> bool:
    asked = [path for _, path in daemon.since_mark()]
    return WORDS not in f"{answer}{asked}" and str(NUMBER) not in f"{answer}{asked}"


@_cases([("body", "block_id", [*NO_TEXT, GONE]), ("body", "path_hash", NO_TEXT),
         ("body", "upload_id", NO_TEXT), ("property", "path_hash", NO_TEXT)])
@pytest.mark.parametrize("dry_run", [False, True], ids=["call", "dry run"])
def test_a_file_whose_row_is_spoiled_is_not_put_there_again(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place, key: str,  # noqa: F811
    value: Any, dry_run: bool
) -> None:
    made, _ = place.put(daemon, sender)
    before = _spoil(daemon, made["write_id"], key, value)
    held = place.held(fake)

    answer, asked = place.put(daemon, sender, dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    said = answer["error"]
    assert repr(key) in said and f"write {made['write_id']}" in said, said
    assert "nothing was written" in said and "under another name" in said, said
    assert _not_said(daemon, answer) and not asked and place.held(fake) == held
    assert daemon.writes()[0] == before


@_cases([*((name, "upload_id", NO_TEXT) for name in PLACES),
         ("property", "namesakes", [NUMBER, WORDS, [NUMBER], [[WORDS]], None, GONE])])
@pytest.mark.parametrize("dry_run", [False, True], ids=["call", "dry run"])
def test_a_file_that_may_be_there_by_a_spoiled_row_is_not_put_there(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place, key: str,  # noqa: F811
    value: Any, dry_run: bool
) -> None:
    row = place.lost(daemon, fake, sender, landed=True)
    before = _spoil(daemon, row["id"], key, value)
    held = place.held(fake)

    answer, asked = place.put(daemon, sender, dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "outcome_unknown", answer
    said = answer["error"]
    assert repr(key) in said and f"write {row['id']}" in said, said
    assert "under another name" in said and "internal error" not in said, said
    assert _not_said(daemon, answer) and not asked and place.held(fake) == held
    left = daemon.writes()[0]
    assert (left["state"], left["after_json"]) == ("unknown", before["after_json"])


@PLACE
@pytest.mark.parametrize("key", ["block_id", "path_hash", "property", "upload_id", "namesakes"])
@pytest.mark.parametrize("value", [NUMBER, [WORDS]], ids=json.dumps)
def test_the_spoiled_row_of_another_file_stops_no_call(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place, key: str,  # noqa: F811
    value: Any
) -> None:
    others = [place.put(daemon, sender, name="other.txt")[0]["write_id"],
              place.lost(daemon, fake, sender, landed=False, name="third.txt")["id"]]
    for write_id in others:
        _spoil(daemon, write_id, key, value)
    ours = place.lost(daemon, fake, sender, landed=True)
    held = place.held(fake)

    answer, asked = place.put(daemon, sender)

    assert answer["ok"] is True and answer["write_id"] == ours["id"], answer
    assert not asked and place.held(fake) == held


@pytest.mark.parametrize("value", [NUMBER, WORDS, [NUMBER], [[WORDS]], GONE], ids=json.dumps)
def test_a_file_may_be_that_of_another_write_that_does_not_tell_what_was_there_before(
    daemon: Daemon, fake: FakeNotion, sender: Any, value: Any  # noqa: F811
) -> None:
    """Both of one name, both answers lost: the one there may be of either."""
    place = PLACES["property"]
    other = place.lost(daemon, fake, sender, landed=False, data=b"%PDF-1.7 another\n")
    _spoil(daemon, other["id"], "namesakes", value)
    ours = place.lost(daemon, fake, sender, landed=True)

    answer, asked = place.put(daemon, sender)

    assert answer["ok"] is False and answer["code"] == "outcome_unknown", answer
    assert f"or the one of write {other['id']}, left without an outcome" in answer["error"], answer
    assert answer["write_id"] == ours["id"] and not asked and _not_said(daemon, answer)
