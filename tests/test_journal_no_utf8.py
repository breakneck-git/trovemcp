"""A row of the journal of writes with a text whose bytes are no UTF-8, in each of its columns:
SQLite gives such a text to no reader, and fails the statement that asks for it.

Whatever reads the journal goes on: the row is listed, a call with its key and a revert of it
are answered or refused in words, a start and a trim pass it by. The calls go by the socket of
the daemon, Notion is the fake on 127.0.0.1. Every id, name and value is invented.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import test_attach_file_property_repeat as in_property_repeat
import test_attach_file_repeat as in_body
from daemon import DS_MAIN, MAIN, P1, PROFILES, Daemon
from fake_notion import FakeNotion
from test_attach_file import folder, sender  # noqa: F401 - fixtures
from test_body import block
from test_read_body import _put
from test_revert_by_hand_walked import NEW, _edit
from test_revert_edited_by_hand import _write

from trove import db
from trove.catalog import Catalog
from trove.sync import rewrite, write, write_journal

WHOLE = PROFILES + '\n[profiles.whole]\nadmin = ["*"]\n'
KEY = "asked-once"
TIMES = ("created_at", "finished_at")
COLUMNS = (*TIMES, "profile", "profiles_sha", "caller", "op", "target_kind", "target_id",
           "collection", "request_hash", "reason", "before_json", "after_json",
           "version_before", "version_after", "notion_request_id")
EACH_COLUMN = pytest.mark.parametrize("column", COLUMNS)


@pytest.fixture
def daemons(short_dir: Path, fake: FakeNotion) -> Iterator[list[Daemon]]:
    """The daemons started on one database, the last one live."""
    started = [_daemon(short_dir, fake)]
    yield started
    started[-1].close()


@pytest.fixture
def daemon(daemons: list[Daemon]) -> Daemon:
    return daemons[0]


def _daemon(root: Path, fake: FakeNotion) -> Daemon:
    d = Daemon(root, fake)
    d.profiles_path.write_text(WHOLE)
    return d


def _spoil(d: Daemon, write_id: int, column: str) -> None:
    """The text of the column ends in a byte that is no UTF-8: JSON in it is JSON yet, by SQLite."""
    with d.conn:
        assert d.conn.execute(
            f"UPDATE writes SET {column} = CAST(CASE WHEN json_valid({column}) AND "
            f"{column} LIKE '{{%' THEN CAST(substr({column}, 1, length({column}) - 1) AS BLOB) "
            f"|| CAST(',\"url\":\"' AS BLOB) || x'ff' || CAST('\"}}' AS BLOB) "
            f"ELSE CAST(ifnull({column}, '') AS BLOB) || x'ff' END AS TEXT) WHERE id = ?",
            (write_id,)).rowcount == 1
        with pytest.raises(sqlite3.OperationalError, match="UTF-8"):
            d.conn.execute(f"SELECT {column} FROM writes WHERE id = ?", (write_id,)).fetchone()


def _updated(d: Daemon) -> int:
    answer = d.call(op="update_page", profile="whole", page_id=P1, properties={"Amount": 7},
                    expected_version=d.version(P1))
    assert answer["ok"] is True, answer
    return int(answer["write_id"])


def _create(d: Daemon, name: str = "New", **more: object) -> dict:
    return d.call(op="create_page", profile="whole", parent={"collection": MAIN.name},
                  properties={"Name": name}, **{"idempotency_key": KEY, **more})


def _comment(d: Daemon, said: str = "seen", **more: object) -> dict:
    return d.call(op="add_comment", profile="whole", page_id=P1, text=said,
                  **{"idempotency_key": KEY, **more})


def _sent(fake: FakeNotion) -> int:
    """How many requests to make a page or a comment Notion got."""
    return sum(method == "POST" and path in ("/v1/pages", "/v1/comments")
               for method, path, _, _ in fake.requests)


def _in_words(answer: dict) -> None:
    """Answered, or refused by a rule: nothing broke in the daemon."""
    assert answer["ok"] or answer["code"] not in ("internal_error", "sync_down"), answer


@EACH_COLUMN
def test_the_row_is_listed_with_the_others(daemon: Daemon, column: str) -> None:
    first, second = _updated(daemon), _updated(daemon)
    _spoil(daemon, second, column)

    rows = Catalog(daemon.settings, now=lambda: datetime.now(UTC)).answer().writes(
        None, None, None, 10)

    assert [row["id"] for row in rows] == [second, first]
    json.dumps(rows)
    shown = rows[0].get(column.removesuffix("_json"))
    if column.endswith("_json"):
        assert shown is None
    else:
        assert str(shown).endswith("\ufffd")


@EACH_COLUMN
def test_a_revert_of_the_row_is_answered_or_refused_in_words(
    daemon: Daemon, fake: FakeNotion, column: str
) -> None:
    write_id = _updated(daemon)
    _spoil(daemon, write_id, column)

    answer = daemon.revert(write_id, "whole")

    _in_words(answer)
    if not answer["ok"]:
        assert f"write {write_id}" in answer["error"]
        assert "\\x" not in answer["error"]


@EACH_COLUMN
@pytest.mark.parametrize("made", [_create, _comment])
def test_the_key_of_a_row_that_is_done_makes_no_second(
    daemon: Daemon, fake: FakeNotion, made: Callable[..., dict], column: str
) -> None:
    first = made(daemon)
    assert first["ok"] is True, first
    _spoil(daemon, first["write_id"], column)
    posts = _sent(fake)

    for more in ({"dry_run": True}, {}):
        _in_words(made(daemon, **more))
        _in_words(made(daemon, "Another", **more))

    assert _sent(fake) == posts


def _lost(d: Daemon, fake: FakeNotion, made: Callable[..., dict]) -> int:
    """The write lost its answer though it landed, and nothing told what became of it."""
    fake.fail("^/v1/(pages|comments)$", 503, times=1, method="POST", applied=True)
    fake.fail(f"^/v1/(data_sources/{DS_MAIN}/query|comments.*)$", 500, times=9)
    answer = made(d)
    fake.clear_failures()
    assert answer["code"] == "outcome_unknown", answer
    return int(answer["write_id"])


@EACH_COLUMN
@pytest.mark.parametrize("said", [(), ("Another",)], ids=["the same", "another"])
@pytest.mark.parametrize("made", [_create, _comment])
def test_the_key_of_a_row_left_without_an_outcome_makes_no_second(
    daemon: Daemon, fake: FakeNotion, made: Callable[..., dict], said: tuple[str, ...], column: str
) -> None:
    write_id = _lost(daemon, fake, made)
    _spoil(daemon, write_id, column)
    posts = _sent(fake)

    dry = made(daemon, *said, dry_run=True)
    answer = made(daemon, *said)

    _in_words(dry)
    _in_words(answer)
    assert _sent(fake) == posts
    if column in TIMES:
        assert dry["code"] == answer["code"] == "invalid_value", (dry, answer)
        assert answer["error"].count("cannot be read") == 1 and KEY not in answer["error"]
        assert "new idempotency_key" in answer["error"]
        assert daemon.conn.execute("SELECT state FROM writes WHERE id = ?",
                                   (write_id,)).fetchone()[0] == "unknown"


@pytest.mark.parametrize("refused", [400, 429])
def test_a_row_given_back_to_the_call_it_was_of_keeps_its_texts(
    daemon: Daemon, fake: FakeNotion, refused: int
) -> None:
    """The bytes of each are those they were, and a text yet: none is made a BLOB."""
    whose = ("caller", "profile", "profiles_sha")
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=False)
    write_id = _create(daemon)["write_id"]
    long_ago = db.stamp(db.now_utc() - timedelta(hours=1))
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET created_at = ?, finished_at = ?",
                            (long_ago, long_ago))
    for column in whose:
        _spoil(daemon, write_id, column)
    held = ("SELECT state, " + ", ".join(f"typeof({c}), hex({c})" for c in whose)
            + " FROM writes WHERE id = ?")
    before = daemon.conn.execute(held, (write_id,)).fetchone()
    sent = _sent(fake)
    fake.fail("^/v1/pages$", refused, times=9, method="POST")

    answer = _create(daemon)

    assert answer["code"] == "notion_error" and _sent(fake) > sent, answer
    after = daemon.conn.execute(held, (write_id,)).fetchone()
    assert after[0] == "failed" and tuple(after)[1:] == tuple(before)[1:]


def test_a_reason_that_cannot_be_read_says_what_can_be_of_it(daemon: Daemon) -> None:
    """That the daemon broke once the request was sent, as the journal is searched for it."""
    for reason in (write_journal.LANDED_THEN_FAILED, "notion_error"):
        write_id = _updated(daemon)
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET state = 'failed', reason = ? WHERE id = ?",
                                (f"{reason}: OSError", write_id))
        _spoil(daemon, write_id, "reason")

    rows = db.rows_read(daemon.conn, f"SELECT reason, {write_journal.WITHOUT_OUTCOME} AS lost "
                        "FROM writes ORDER BY id")

    assert [write_journal.broke_once_sent(row) for row in rows] == [True, False]
    assert [bool(row["lost"]) for row in rows] == [True, False]


@pytest.mark.parametrize("column", TIMES)
def test_a_file_that_may_be_of_a_row_whose_time_cannot_be_read_is_not_taken_for_another(
    daemon: Daemon, fake: FakeNotion, sender: Any, column: str  # noqa: F811
) -> None:
    """Two files of one name were sent to a property and lost their answers, the second landed;
    when it was sent cannot be read, so the first may have landed since."""
    put = in_property_repeat
    first = put._lost(daemon, fake, sender, landed=False)
    ours = put._lost(daemon, fake, sender, landed=True, data=put.OTHER)
    _spoil(daemon, ours["id"], column)

    answer, _ = put._put(daemon, sender, data=put.OTHER)

    assert answer["code"] == "outcome_unknown", answer
    assert f"the one of write {first['id']}," in answer["error"], answer


@pytest.mark.parametrize("column", TIMES)
def test_a_row_whose_time_cannot_be_read_may_have_made_what_another_lost(
    daemon: Daemon, fake: FakeNotion, column: str
) -> None:
    """Two creates of the collection lost their answers, one landed: whose page it is cannot
    be told."""
    lost = _lost(daemon, fake, _create)
    with daemon.conn:
        daemon.conn.execute(
            "INSERT INTO writes(created_at, finished_at, op, state, collection, target_kind) "
            "SELECT created_at, finished_at, op, state, collection, target_kind FROM writes "
            "WHERE id = ?", (lost,))
    _spoil(daemon, lost + 1, column)

    assert _create(daemon)["code"] == "ambiguous_retry"


DAY = timedelta(days=1)


def _aged(d: Daemon, write_id: int, ago: timedelta) -> None:
    at = db.stamp(db.now_utc() - ago)
    with d.conn:
        d.conn.execute("UPDATE writes SET created_at = ?, finished_at = ? WHERE id = ?",
                       (at, at, write_id))


@pytest.mark.parametrize(("keyed", "state", "ago", "spoiled", "stands_in"), [
    (False, "unknown", 30 * DAY, ("finished_at",), False),
    (False, "unknown", 30 * DAY, ("created_at",), False),
    (False, "unknown", 30 * DAY, TIMES, True),
    # The longest of a call that waits out a 429 for each request it makes is hours.
    (False, "unknown", 0.9 * DAY, ("finished_at",), True),
    # Sent again with its key, and nobody knows when.
    (True, "unknown", 30 * DAY, ("finished_at",), True),
    # Not ended, as far as the journal knows.
    (False, "pending", 30 * DAY, ("finished_at",), True),
])
@pytest.mark.parametrize("made", [_create, _comment])
def test_a_row_whose_end_cannot_be_read_is_in_the_way_no_longer_than_a_call_lasts(
    daemon: Daemon, fake: FakeNotion, made: Callable[..., dict], keyed: bool, state: str,
    ago: timedelta, spoiled: tuple[str, ...], stands_in: bool
) -> None:
    """Of a write sent once, with no key: it ended within a call of its opening."""
    fake.fail("^/v1/(pages|comments)$", 503, times=1, method="POST", applied=False)
    old = made(daemon) if keyed else made(daemon, idempotency_key=None)
    assert old["code"] == "outcome_unknown", old
    _aged(daemon, old["write_id"], ago)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = ?", (state,))
    for column in spoiled:
        _spoil(daemon, old["write_id"], column)

    # As `create_page` looks for a page it lost by itself, and a comment only by its key.
    fake.fail("^/v1/(pages|comments)$", 503, times=1, method="POST", applied=True)
    answer = made(daemon, idempotency_key="another")
    if made is _comment:
        assert answer["code"] == "outcome_unknown", answer
        answer = made(daemon, idempotency_key="another")

    if stands_in:
        assert answer["code"] == "ambiguous_retry", answer
        assert f"another write {old['write_id']} left without" in answer["error"], answer
    else:
        assert answer["ok"] is True, answer


def test_a_file_may_be_sent_again_long_after_its_row_was_opened(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """With no key: an `attach_file` finds its row by the file. When it was last sent cannot be
    read, so the block may be of it."""
    old = in_body._lost(daemon, fake, sender, landed=False)
    in_body._lost(daemon, fake, sender, landed=True, name="q4.pdf")
    _aged(daemon, old["id"], 30 * DAY)
    _spoil(daemon, old["id"], "finished_at")

    answer, _ = in_body._again(daemon, sender, name="q4.pdf")

    assert answer["code"] == "outcome_unknown", answer
    assert f"write {old['id']}" in answer["error"], answer


@EACH_COLUMN
@pytest.mark.parametrize("put", [in_body, in_property_repeat], ids=["body", "property"])
def test_the_file_of_the_row_sent_again_is_answered_or_refused_in_words(
    daemon: Daemon, fake: FakeNotion, sender: Any, put: Any, column: str  # noqa: F811
) -> None:
    """As the row of the file itself, and as another left without an outcome beside it."""
    row = put._lost(daemon, fake, sender, landed=True)
    _spoil(daemon, row["id"], column)

    again = put._again if put is in_body else put._put
    _in_words(again(daemon, sender)[0])
    _in_words(again(daemon, sender)[0])


@EACH_COLUMN
def test_a_daemon_starts_on_the_row_and_trims_it(
    daemons: list[Daemon], fake: FakeNotion, column: str
) -> None:
    d = daemons[0]
    first, second = _updated(d), _updated(d)
    with d.conn:
        d.conn.execute("UPDATE writes SET state = 'pending' WHERE id = ?", (second,))
    for write_id in (first, second):
        _spoil(d, write_id, column)
    d.close()

    daemons.append(_daemon(d.root, fake))
    d = daemons[-1]
    write_journal.scrub_signed_links(d.conn)
    done = _updated(d)

    now = db.stamp(db.now_utc() + timedelta(days=1))
    assert d.conn.execute("SELECT state FROM writes ORDER BY id").fetchall()[1][0] == "unknown"
    assert write_journal.trim_past_keep(d.conn, now, now) == 2
    assert write_journal.trim_past_keep(d.conn, now, now) == 0
    assert [r[0] for r in d.conn.execute(
        "SELECT id FROM writes WHERE before_json IS NULL ORDER BY id")] == [first, done]


def test_a_trim_goes_on_past_a_batch_that_ends_on_the_row(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [_updated(daemon) for _ in range(3)]
    _spoil(daemon, ids[0], "created_at")
    with daemon.conn:  # first by its time, as its bytes sort
        daemon.conn.execute("UPDATE writes SET created_at = CAST(x'30ff' AS TEXT) WHERE id = ?",
                            (ids[0],))
    _spoil(daemon, ids[1], "after_json")
    monkeypatch.setattr(write_journal, "TRIM_BATCH", 1)

    now = db.stamp(db.now_utc() + timedelta(days=1))
    assert write_journal.trim_past_keep(daemon.conn, now, now) == 3


@pytest.mark.parametrize("ends", [(-60, -5), (-60, 3600), ()])
def test_a_sweep_is_asked_for_by_a_write_whose_end_can_be_read(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch, ends: tuple[int, ...]
) -> None:
    """One whose end cannot be read puts no other out of sight; the last counts, one after now
    as ended now."""
    now = db.now_utc()
    asked: list[str] = []
    monkeypatch.setattr(write, "note_sweep", lambda _conn, at: asked.append(at))
    with daemon.conn:
        for at in ("zzz", *(db.stamp(now + timedelta(seconds=s)) for s in ends)):
            daemon.conn.execute(
                "INSERT INTO writes(created_at, finished_at, op, state, target_kind, target_id) "
                "VALUES (?, ?, 'trash_page', 'done', 'page', ?)", (db.stamp(now), at, P1))
    _spoil(daemon, 1, "finished_at")

    write_journal.sweep_after_start(daemon.conn, db.stamp(now - timedelta(days=1)))

    assert len(asked) == bool(ends)
    if ends:
        last = db.stamp(now + timedelta(seconds=min(ends[-1], 0)))
        assert last <= asked[0] <= (last if ends[-1] < 0 else db.utc_now())


def test_the_writers_other_thread_is_given_no_bytes(tmp_path: Path) -> None:
    """The lock of the connection is held from before its texts come as bytes till after."""
    held: list[bool] = []

    class Watched(db.WriterConnection):
        def __setattr__(self, name: str, value: Any) -> None:
            if name == "text_factory":
                held.append(self.lock._is_owned())  # type: ignore[attr-defined]
            super().__setattr__(name, value)

    conn = sqlite3.connect(tmp_path / "t.db", factory=Watched)

    (row,) = db.rows_read(conn, "SELECT CAST(x'ff' AS TEXT), 'read'")

    assert row == (b"\xff", "read") and held == [True, True]
    assert conn.text_factory is str
    conn.close()


def test_a_text_that_cannot_be_read_stays_a_text_where_another_of_its_row_is_rewritten(
    daemon: Daemon
) -> None:
    write_id = _updated(daemon)
    _spoil(daemon, write_id, "before_json")

    assert rewrite.rewrite(daemon.conn, "writes", ("before_json", "after_json"), "1",
                           lambda _held: {"kept": 1}, lambda _rows, _through: None) == 1

    held = daemon.conn.execute("SELECT typeof(before_json), hex(before_json), after_json "
                               "FROM writes").fetchone()
    assert held[0] == "text" and "FF" in held[1] and held[2] == '{"kept":1}'


@pytest.mark.parametrize("column", TIMES)
def test_a_time_that_cannot_be_read_stops_no_retry_that_goes_without_it(
    daemon: Daemon, fake: FakeNotion, column: str
) -> None:
    """The row knows the page it made, or says that no request of it went."""
    made = _create(daemon)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'unknown'")
    _spoil(daemon, made["write_id"], column)
    assert _create(daemon, dry_run=True)["ok"] is True
    again = _create(daemon)
    assert again["ok"] is True and again["page"]["id"] == made["page"]["id"], again

    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET state = 'failed', target_id = NULL, after_json = ? WHERE id = ?",
            (json.dumps({write_journal.UNSENT: True}), made["write_id"]))
    _spoil(daemon, made["write_id"], column)
    sent = _create(daemon)
    assert sent["ok"] is True and sent["page"]["id"] != made["page"]["id"], sent


# -- the reverts of a write of a body ----------------------------------------------------

BLOCK = "^/v1/blocks/[^/]+$"


def _body_reverted(d: Daemon, fake: FakeNotion, op: str, chain: str) -> int:
    """A write of a body and its reverts, ended as `chain` says, and someone's block added
    after them: the row to revert next."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    write_id = int(_write(d, op, markdown=NEW)["write_id"])

    def broken(row: int) -> int:
        fake.fail(BLOCK, 400, 1, method="DELETE", after=1, code="validation_error")
        return int(d.revert(row)["write_id"])

    asked = write_id
    if chain == "reverted in turn":
        broken(broken(write_id))
    elif chain == "in two calls":
        broken(write_id)
        asked = int(d.revert(write_id)["write_id"])
    elif chain == "its daemon stopped":
        broken(write_id)
        stopped = broken(write_id)
        with d.conn:
            d.conn.execute("UPDATE writes SET state = 'pending', finished_at = NULL, after_json = "
                           "NULL, version_after = NULL WHERE id = ?", (stopped,))
    elif chain == "its outcome unknown":
        fake.fail(BLOCK, 502, 1, method="DELETE", after=1, applied=True,
                  then=lambda: fake.fail("/children$", 500, 9, method="GET"))
        d.revert(write_id)
        fake.clear_failures()
    else:
        assert chain == "put back, its outcome unknown"
        asked = int(d.revert(write_id)["write_id"])
        fake.fail("/children$", 502, 1, method="PATCH", applied=True,
                  then=lambda: fake.fail("/children$", 500, 9, method="GET"))
        d.revert(asked)
        fake.clear_failures()
    _edit(fake, "added")
    return asked


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize("column", ["reason", "after_json", "version_before", "version_after"])
@pytest.mark.parametrize(("chain", "when"), [
    ("reverted in turn", "before the call"), ("reverted in turn", "among its requests"),
    ("in two calls", "before the call"), ("in two calls", "among its requests"),
    ("its daemon stopped", "before the call"), ("its outcome unknown", "before the call"),
    ("put back, its outcome unknown", "before the call")])
def test_a_revert_beside_the_row_of_another_of_its_chain_is_refused_with_a_way(
    daemon: Daemon, fake: FakeNotion, chain: str, when: str, column: str, op: str
) -> None:
    """The text of every other row of the chain cannot be read."""
    asked = _body_reverted(daemon, fake, op, chain)
    others = [row["id"] for row in daemon.writes() if row["id"] != asked]
    stood = fake.block_ids(P1)
    spoiled: list[int] = []

    def spoil() -> None:
        while others:
            spoiled.append(others.pop())
            _spoil(daemon, spoiled[-1], column)

    if when == "before the call":
        spoil()
    else:
        fake.slow("GET", spoil)
    answer = daemon.revert(asked)

    assert spoiled and not others
    _in_words(answer)
    assert answer["ok"] is False and "internal error" not in answer["error"], answer
    assert re.search("read_body|by hand|page history in Notion", answer["error"]), answer
    assert "b'" not in answer["error"] and "\\x" not in answer["error"], answer
    assert set(stood) <= set(fake.block_ids(P1)), answer


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize("last", ["its revert", "the revert of the revert of that"])
def test_a_body_whose_version_cannot_be_read_is_not_said_to_be_edited(
    daemon: Daemon, fake: FakeNotion, last: str, op: str
) -> None:
    """Nobody edited it: at which version the last revert left it is what is not known."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    write_id = row = int(_write(daemon, op, markdown=NEW)["write_id"])

    def broken(row: int) -> int:
        fake.fail(BLOCK, 400, 1, method="DELETE", after=1, code="validation_error")
        return int(daemon.revert(row)["write_id"])

    if last != "its revert":
        row = daemon.revert(broken(write_id))["write_id"]
    _spoil(daemon, broken(row), "version_after")

    answer = daemon.revert(write_id)

    assert answer["code"] == "invalid_value", answer
    assert "is not known" in answer["error"] or "revert write" in answer["error"], answer
    assert "the body has changed" not in answer["error"], answer
