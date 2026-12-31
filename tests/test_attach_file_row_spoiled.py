"""A file sent again where the journal row of the write that put it there, or may have, is spoiled
inside: what it holds is an object still, but a value in it is of no form a write keeps.

The call is answered by the number of that row and the key in it: no second file is put there, and
what stood in the row is not said nor sent to Notion. A row of another write, spoiled, stops no
call that it does not bear on. The calls go by the socket of the daemon, Notion is the fake on
127.0.0.1. Every id, name and value is invented.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_attach_file import PDF, folder, sender  # noqa: F401 - fixtures
from test_revert_attach_file import SPELLED, _spelled
from test_spoiled_journal import PLACE, PLACES, Place

from trove import db, write_protocol
from trove.sync.write_journal import landed_then_failed, trim_past_keep

GONE = "<gone>"
# What no write keeps anywhere, and no answer is to say.
WORDS = "spoiled-words"
NUMBER = 987654
NO_TEXT = [NUMBER, [WORDS], {"a": WORDS}, None]
NO_ID = [*NO_TEXT, WORDS, ""]
CORRECTED = PDF + b"corrected\n"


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


@_cases([("body", "block_id", [*NO_ID, GONE]), ("body", "path_hash", NO_TEXT),
         ("body", "upload_id", NO_ID), ("property", "path_hash", NO_TEXT)])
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


@SPELLED
def test_a_file_whose_row_spells_the_id_of_its_block_otherwise_is_found_there(
    daemon: Daemon, fake: FakeNotion, sender: Any, other: Callable[[str], str]  # noqa: F811
) -> None:
    place = PLACES["body"]
    made, _ = place.put(daemon, sender)
    _spelled(daemon, made["write_id"], "block_id", other)
    held = place.held(fake)

    answer, asked = place.put(daemon, sender)

    assert answer["ok"] is True and answer["created"] is False, answer
    assert answer["write_id"] == made["write_id"] and not asked and place.held(fake) == held
    assert answer["block_id"] == made["block_id"]


@SPELLED
@PLACE
@pytest.mark.parametrize("landed", [True, False])
def test_a_file_whose_row_spells_the_id_of_its_upload_otherwise_is_there_once(
    daemon: Daemon, fake: FakeNotion, sender: Any, place: Place, landed: bool,  # noqa: F811
    other: Callable[[str], str]
) -> None:
    row = place.lost(daemon, fake, sender, landed=landed)
    kept = json.loads(row["after_json"])
    _spelled(daemon, row["id"], "upload_id", other)

    answer, asked = place.put(daemon, sender)

    assert (answer["ok"], answer.get("created")) == (True, not landed), answer
    assert answer["write_id"] == row["id"] and not asked and len(place.held(fake)) == 1
    assert json.loads(daemon.writes()[0]["after_json"])["upload_id"] == kept["upload_id"]


@SPELLED
@pytest.mark.parametrize("stands", [True, False], ids=["ours is there", "ours was taken out"])
def test_the_block_of_another_file_is_not_ours_however_its_row_spells_its_id(
    daemon: Daemon, fake: FakeNotion, sender: Any, stands: bool,  # noqa: F811
    other: Callable[[str], str]
) -> None:
    """Other bytes under the same name, put there within the minute Notion's times are cut to."""
    place = PLACES["body"]
    first = sender(size=len(CORRECTED), sha256=hashlib.sha256(CORRECTED).hexdigest())
    assert first.heard() == write_protocol.GO
    first.send(CORRECTED)
    theirs = first.heard()
    assert theirs["ok"] is True, theirs
    _spelled(daemon, theirs["write_id"], "block_id", other)
    row = place.lost(daemon, fake, sender, landed=True)
    ours = place.held(fake)[1]
    if not stands:
        fake.put_children(P1, [b for b in fake._children[P1] if b["id"] != ours])
    held = place.held(fake)

    answer, asked = place.put(daemon, sender)

    if stands:
        assert (answer["ok"], answer.get("block_id")) == (True, ours), answer
    else:
        assert (answer["ok"], answer["code"]) == (False, "outcome_unknown"), answer
        assert "it may have been moved or deleted" in answer["error"], answer
    assert answer["write_id"] == row["id"] and not asked and place.held(fake) == held


@_cases([*((name, "upload_id", [*NO_ID, GONE]) for name in PLACES),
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


@pytest.fixture
def _not_sent(daemon: Daemon, sender: Any,  # noqa: F811
              monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The row of a file whose daemon was interrupted once it was uploaded, before the request
    that puts it on the page."""
    with monkeypatch.context() as patch:
        patch.setattr(daemon.client.body_turn, "acquire", lambda *_a, **_k: False)
        assert PLACES["body"].put(daemon, sender)[0]["code"] == "busy"
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'failed', reason = ?",
                            (landed_then_failed(KeyboardInterrupt()),))
    (row,) = daemon.writes()
    kept = json.loads(row["after_json"])
    assert kept["unsent"] is True and "upload_id" not in kept
    return row


@pytest.mark.parametrize("by_0_4_0", [False, True])
def test_a_file_never_sent_is_put_there_past_the_keep_of_the_journal_too(
    daemon: Daemon, fake: FakeNotion, sender: Any, _not_sent: dict[str, Any],  # noqa: F811
    by_0_4_0: bool
) -> None:
    """0.4.0 took the flag out with the rest that is past the keep."""
    assert trim_past_keep(daemon.conn, "2100-01-01T00:00:00.000Z", db.utc_now()) == 1
    assert json.loads(daemon.writes()[0]["after_json"])["unsent"] is True
    if by_0_4_0:
        _spoil(daemon, _not_sent["id"], "unsent", GONE)

    answer, asked = PLACES["body"].put(daemon, sender)

    assert answer["ok"] is True and answer["created"] is True and asked, answer
    assert len(PLACES["body"].held(fake)) == 1


@pytest.mark.parametrize("value", [NUMBER, WORDS, 1, False, None, GONE], ids=json.dumps)
def test_a_file_whose_row_does_not_say_whether_it_was_sent_is_not_put_there(
    daemon: Daemon, fake: FakeNotion, sender: Any, _not_sent: dict[str, Any],  # noqa: F811
    value: Any
) -> None:
    _spoil(daemon, _not_sent["id"], "unsent", value)

    answer, asked = PLACES["body"].put(daemon, sender)
    undone = daemon.revert(_not_sent["id"], "editor")

    assert answer["ok"] is False and answer["code"] == "outcome_unknown", answer
    assert "under another name" in answer["error"] and _not_said(daemon, answer)
    assert not asked and not PLACES["body"].held(fake)
    # Nor is it said to have put nothing there.
    assert undone["code"] == "invalid_value" and "may or may not have landed" in undone["error"]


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
