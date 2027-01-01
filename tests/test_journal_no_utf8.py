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
from daemon import DS_MAIN, MAIN, P1, P2, PROFILES, Daemon, text
from fake_notion import FakeNotion
from test_append_body import journaled_revert
from test_attach_file import _sent as _sent_file
from test_attach_file import folder, sender  # noqa: F401 - fixtures
from test_body import block
from test_read_body import _put
from test_revert_append_put_back import _past_keep
from test_revert_attach_file import _unknown as _unknown_revert
from test_revert_by_hand_walked import BUT_THEIRS, NEW, _edit, _told_by, _walk
from test_revert_edited_by_hand import _refused, _write
from test_revert_of_a_reverted_revert import _reverted
from test_revert_replace_in_place import _row

from trove import db, write_protocol
from trove.catalog import Catalog
from trove.sync import rewrite, write, write_journal
from trove.sync.body_revert import NOT_KNOWN
from trove.sync.write_journal import UNSENT, landed_then_failed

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
        d.conn.execute("PRAGMA ignore_check_constraints = ON")  # that of the state
        assert d.conn.execute(
            f"UPDATE writes SET {column} = CAST(CASE WHEN json_valid({column}) AND "
            f"{column} LIKE '{{%' THEN CAST(substr({column}, 1, length({column}) - 1) AS BLOB) "
            f"|| CAST(',\"url\":\"' AS BLOB) || x'ff' || CAST('\"}}' AS BLOB) "
            f"ELSE CAST(ifnull({column}, '') AS BLOB) || x'ff' END AS TEXT) WHERE id = ?",
            (write_id,)).rowcount == 1
        d.conn.execute("PRAGMA ignore_check_constraints = OFF")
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


@pytest.mark.parametrize("column", ["state", "after_json"])
def test_a_delete_whose_row_cannot_be_read_hides_whether_the_file_is_ours(
    daemon: Daemon, fake: FakeNotion, sender: Any, column: str  # noqa: F811
) -> None:
    beside = block("paragraph", "beside")
    _put(fake, P1, [beside, block("paragraph", "left")])
    in_body._spelled_anew(fake, _sent_file(sender)["block_id"])
    assert in_body._on_the_page(daemon, "delete_blocks", beside["id"])["ok"] is True
    _spoil(daemon, daemon.writes()[-1]["id"], column)

    answer, asked = in_body._again(daemon, sender)

    assert (answer["code"], asked) == ("version_conflict", False), answer
    assert "or a later delete_blocks on the page hides whether it was" in answer["error"]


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
    """Nobody edited it: at which version the last revert left it is what is not known. One that
    ended at a trash keeps the versions it can have left, and the body as read tells which."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    write_id = row = int(_write(daemon, op, markdown=NEW)["write_id"])

    def broken(row: int) -> int:
        fake.fail(BLOCK, 400, 1, method="DELETE", after=1, code="validation_error")
        return int(daemon.revert(row)["write_id"])

    if last != "its revert":
        row = daemon.revert(broken(write_id))["write_id"]
    _spoil(daemon, broken(row), "version_after")

    answer = daemon.revert(write_id)

    if last == "its revert":
        assert answer["ok"] is True and answer["left"] == [], answer
        assert daemon.read_ok()["markdown"] == "old 0\n\nold 1\n\nold 2\n"
        return
    assert answer["code"] == "invalid_value", answer
    assert "is not known" in answer["error"] or "revert write" in answer["error"], answer
    assert "the body has changed" not in answer["error"], answer


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_after_a_revert_that_left_blocks_at_a_version_that_cannot_be_read_the_way_is_by_hand(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Nobody edited the body, and the row keeps no version it can have left."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    write_id = int(_write(daemon, op, markdown=NEW)["write_id"])
    with monkeypatch.context() as one_call:
        one_call.setattr(write_protocol, "trashes_max", lambda: 2)
        part = daemon.revert(write_id)
    assert part["ok"] is True and part["left"], part
    _spoil(daemon, int(part["write_id"]), "version_after")
    stood, sent = fake.block_ids(P1), _sent(fake)

    answer = daemon.revert(write_id)

    assert answer["code"] == "invalid_value", answer
    assert "is not known" in answer["error"] and "has changed" not in answer["error"], answer
    assert ", ".join(part["left"]) in answer["error"], answer
    assert (fake.block_ids(P1), _sent(fake)) == (stood, sent)


def test_a_body_not_read_after_a_revert_is_told_by_what_its_row_keeps_its_version_spoiled(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The body before stood written back whole: the next call has only to trash."""
    _put(fake, P1, [block("paragraph", "old")])
    before = daemon.read_ok()["markdown"]
    write_id = int(_write(daemon, "replace_body", markdown=NEW)["write_id"])
    fake.fail("/children$", 401, 99, method="GET", after=1)
    broke = daemon.revert(write_id)
    fake.clear_failures()
    assert broke["code"] == "partial_write", broke
    _spoil(daemon, int(broke["write_id"]), "version_after")

    answer = daemon.revert(write_id)

    assert answer["ok"] is True and answer["left"] == [], answer
    assert daemon.read_ok()["markdown"] == before


def _says_nothing(d: Daemon, write_id: int, how: str) -> None:
    """The row says no more what its write did: its `after_json` is no UTF-8, or what a start
    left of such a one, or gone."""
    if how == "no UTF-8":
        _spoil(d, write_id, "after_json")
    else:
        with d.conn:
            d.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                           ("null" if how == "null" else None, write_id))


def _broken(d: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str,
            reverts: tuple[tuple[int, str], ...]) -> str:
    """Write 1, of a body, and `reverts`: the row each reverts and how it ended. The body before."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(3)])
    before = str(d.read_ok()["markdown"])
    assert _write(d, op, markdown=NEW)["write_id"] == 1
    for row, ended in reverts:
        _reverted(d, fake, monkeypatch, row, ended)
    return before


SAYS_NOTHING = pytest.mark.parametrize("how", ["no UTF-8", "null", "gone"])


@SAYS_NOTHING
@pytest.mark.parametrize(("reverts", "spoiled", "asked"), [
    (((1, "broken"),), 2, 1), (((1, "done"),), 2, 2),
    (((1, "broken"), (1, "broken")), 2, 1), (((1, "broken"), (1, "broken")), 3, 1),
    (((1, "broken"), (2, "broken")), 2, 1), (((1, "broken"), (2, "broken")), 3, 1)])
def test_what_a_revert_whose_row_says_nothing_may_have_written_is_told_by_its_text(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    reverts: tuple[tuple[int, str], ...], spoiled: int, asked: int, how: str
) -> None:
    """The way by hand, taken to the letter, leaves the body before once, and someone's block."""
    _broken(daemon, fake, monkeypatch, "replace_body", reverts)
    _says_nothing(daemon, spoiled, how)
    _edit(fake, "added")

    said = str(daemon.revert(asked)["error"])

    assert set(_told_by(said)) >= {row for row, _ended in reverts}, said
    before = json.loads(daemon.conn.execute(
        "SELECT before_json FROM writes WHERE id = ?", (asked,)).fetchone()[0])
    _walk(daemon, fake, said, asked, NEW)
    assert daemon.read_ok()["markdown"].strip() == f"theirs\n\n{before}".strip()


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize("column", ["op", "state", "reason", "version_before", "version_after",
                                    "after_json", "null", "gone"])
@pytest.mark.parametrize("reverts", [
    ((1, "broken"),), ((1, "broken"), (1, "broken")), ((1, "broken"), (2, "broken")),
    ((1, "left"), (2, "done"), (3, "broken"))])
def test_a_body_moved_by_a_revert_whose_row_cannot_be_read_is_not_said_to_be_edited(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    reverts: tuple[tuple[int, str], ...], column: str, op: str
) -> None:
    """Nobody edited it. The write is reverted all the same, or the row is named, with the way by
    hand to the body before."""
    before = _broken(daemon, fake, monkeypatch, op, reverts)
    last = 1 + len(reverts)
    if column in ("null", "gone"):
        _says_nothing(daemon, last, column)
    else:
        _spoil(daemon, last, column)

    answer = daemon.revert(1)

    assert "b'" not in str(answer) and "\\x" not in str(answer), answer
    if answer["ok"]:
        while answer["left"]:
            answer = daemon.revert(1)
        assert daemon.read_ok()["markdown"] == before
        return
    said = answer["error"]
    assert "has changed" not in said and "internal error" not in said, answer
    if "revert write" not in said and NOT_KNOWN not in said:
        assert answer["code"] == "invalid_value", answer
        assert f"the journal row of write {last} cannot be read" in said, said
        _walk(daemon, fake, said, 1, NEW)
        assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize("edit", ["none", "added"])
@pytest.mark.parametrize("reverts", [((1, "left"), (2, "left")), ((1, "left"), (2, "broken")),
                                     ((1, "left"), (2, "left"), (3, "left"))])
def test_the_way_by_hand_past_a_version_not_read_is_by_the_body_the_reverts_after_it_left(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    reverts: tuple[tuple[int, str], ...], edit: str, op: str
) -> None:
    """Those wrote blocks beside the ones that revert had left: to trash its own is not enough."""
    before = _broken(daemon, fake, monkeypatch, op, reverts)
    _spoil(daemon, 2, "version_after")
    _edit(fake, edit)

    said = _refused(daemon, fake, 1, "invalid_value")

    assert NOT_KNOWN in said, said
    _walk(daemon, fake, said, 1, NEW)
    theirs = "" if edit == "none" else "theirs\n\n"
    assert daemon.read_ok()["markdown"] == theirs + before


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_revert_that_moved_nothing_since_changes_nothing_of_the_way_by_hand(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    _broken(daemon, fake, monkeypatch, op, ((1, "left"),))
    fake.fail("/children$", 400, 1, method="PATCH")
    assert daemon.revert(2)["ok"] is False
    _spoil(daemon, 2, "version_after")

    said = _refused(daemon, fake, 1, "invalid_value")

    assert NOT_KNOWN in said and "not yet trashed" in said, said
    assert "moved the body on" not in said, said


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_list_counted_from_elsewhere_is_told_so_past_a_row_that_cannot_be_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Set back, the revert goes on: no way by hand is needed."""
    _put(fake, P1, [block("paragraph", "old")])
    before = daemon.read_ok()["markdown"]
    new = "new 0\n\nnew 1\n\n1. new 2\n\nnew 3\n"
    write_id = int(_write(daemon, op, markdown=new)["write_id"])
    by = _reverted(daemon, fake, monkeypatch, write_id, "left")
    listed = next(b for b in fake._children[P1] if b["type"] == "numbered_list_item")
    listed["numbered_list_item"]["list_start_index"] = 4
    _spoil(daemon, by, "reason")

    said = _refused(daemon, fake, write_id)

    assert "set the list to start at 1" in said and "cannot be read" not in said, said
    del listed["numbered_list_item"]["list_start_index"]
    assert daemon.revert(write_id)["ok"] is True
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_revert_that_left_no_version_moved_nothing_though_its_row_says_no_more(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Its daemon stopped before a request of it landed, and the next one closed it so."""
    before = _broken(daemon, fake, monkeypatch, op, ((1, "left"),))
    row = _row(daemon, 2)
    stopped = journaled_revert(
        daemon, 1, "failed", reason="not_landed", after_json=row["after_json"],
        version_before=row["version_after"])
    _says_nothing(daemon, stopped, "no UTF-8")

    answer = daemon.revert(1)

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == before


def test_a_done_revert_whose_row_holds_nothing_may_have_left_the_body_so(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither what it did nor the version it left is in its row: done, it kept both."""
    before = _broken(daemon, fake, monkeypatch, "replace_body", ((1, "left"),))
    _says_nothing(daemon, 2, "gone")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET version_after = NULL WHERE id = 2")
    _edit(fake, "added")

    said = _refused(daemon, fake, 1, "invalid_value")

    assert "the journal row of write 2 cannot be read" in said, said
    _walk(daemon, fake, said, 1, NEW)
    assert daemon.read_ok()["markdown"] == f"theirs\n\n{before}"


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize("since", ["nothing", "an edit"])
def test_the_body_a_revert_found_is_held_though_the_version_the_write_left_cannot_be_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, since: str
) -> None:
    before = _broken(daemon, fake, monkeypatch, op, ((1, "done"),))
    found = json.loads(daemon.conn.execute(
        "SELECT before_json FROM writes WHERE id = 2").fetchone()[0])
    _spoil(daemon, 1, "version_after")
    if since == "nothing":
        assert daemon.revert(2)["ok"] is True
        assert daemon.read_ok()["markdown"] == found
        return
    _edit(fake, "added")

    said = _refused(daemon, fake, 2)

    assert "'before' of write 2 " in said and "no journal row" not in said, (said, before)


def test_a_revert_of_a_row_whose_state_cannot_be_read_is_refused_in_words(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id = _write(daemon, "append_body", markdown=NEW)["write_id"]
    _spoil(daemon, write_id, "state")

    said = _refused(daemon, fake, write_id, "invalid_value")

    assert "the state of its journal row cannot be read" in said, said


@pytest.mark.parametrize("column", ["reason", "after_json", "caller"])
def test_the_blocks_a_revert_wrote_anew_are_found_beside_its_row(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, column: str
) -> None:
    """The blocks the append made are others since: they go by the body before it."""
    before = _broken(daemon, fake, monkeypatch, "append_body", ((1, "left"), (2, "done")))
    _spoil(daemon, 3, column)

    answer = daemon.revert(1)

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_stopped_revert_that_trashed_all_is_closed_so_with_a_text_of_its_row_spoiled(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    before = _broken(daemon, fake, monkeypatch, op, ((1, "stopped at its end"),))
    _spoil(daemon, 2, "caller")

    answer = daemon.revert(1)

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize("asked", [1, 2])
def test_a_row_gone_as_its_revert_is_under_way_is_told_in_words(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, asked: int
) -> None:
    _broken(daemon, fake, monkeypatch, op, ((1, "broken"),))
    daemon.conn.execute("PRAGMA foreign_keys = OFF")

    def gone() -> None:
        with daemon.conn:
            daemon.conn.execute("DELETE FROM writes WHERE id = ?", (asked,))

    fake.slow("GET", gone)

    said = _refused(daemon, fake, asked, "invalid_value")

    assert f"the journal holds no row of write {asked}" in said, said


@pytest.mark.parametrize("spoiled", [True, False], ids=["its row unread", "its row whole"])
@pytest.mark.parametrize("op", ["delete_blocks", "update_block", "update_page"])
def test_what_a_revert_whose_row_cannot_be_read_may_have_left_is_laid_to_no_edit(
    daemon: Daemon, fake: FakeNotion, op: str, spoiled: bool
) -> None:
    """The answer to the revert was lost, but it landed. With its row whole that is known of a
    delete_blocks, whose revert goes on. What another write changed is as it was before it, until
    someone edits that."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(4)])
    ids = fake.block_ids(P1)
    if op == "update_page":
        write_id, path = _updated(daemon), f"^/v1/pages/{P1}$"
    else:
        asked = {"block_ids": ids[2:]} if op == "delete_blocks" else {
            "block_id": ids[1], "markdown": "new"}
        write_id, path = _write(daemon, op, **asked)["write_id"], "^/v1/blocks/[^/]+$"
    fake.fail(path, 502, 1, method="PATCH", applied=True,
              then=lambda: fake.fail("^/v1/", 500, 40, method="GET"))
    lost = daemon.revert(write_id, profile="whole")
    fake.clear_failures()
    assert lost["code"] == "outcome_unknown", lost
    if spoiled:
        _spoil(daemon, lost["write_id"], "state")

    answer = daemon.revert(write_id, profile="whole")

    unread = (f"the journal row of write {lost['write_id']} cannot be read: whether that one left "
              "it so or someone edited it is not known")
    if op != "delete_blocks":
        assert answer["code"] == "invalid_value", answer
        assert answer["error"].endswith(
            f"nothing to revert: what write {write_id} changed is as it was before it, by write "
            f"{lost['write_id']}, whose "
            f"{'journal row cannot be read' if spoiled else 'outcome is not known'}, or by an "
            "edit"), answer
        if op == "update_page":
            fake.page(P1)["properties"]["Amount"]["number"] = 99
        else:
            fake._children[P1][1]["paragraph"]["rich_text"] = text("theirs")
        answer = daemon.revert(write_id, profile="whole")
    if not spoiled:
        assert answer["ok"] is (op == "delete_blocks") and "cannot be read" not in str(answer)
        return
    said = str(answer["error"])
    if op == "update_page":
        assert answer["code"] == "version_conflict" and said.endswith(
            f"; {unread}; what was there before write {write_id} is in 'before' of it (tool "
            "list_writes)"), answer
        return
    assert answer["code"] == "invalid_value" and "has changed" not in said, answer
    way = (f"see that none of them stands on another page now (brought back, it would be there "
           f"twice), then bring back from the page history in Notion what is left of the delete: "
           f"{', '.join(ids[2:])}" if op == "delete_blocks" else
           f"update_block block {ids[1]} with 'before' of write {write_id} ")
    assert f"and {unread}; nothing was written: read_body, then {way}" in said, said


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize("first", ["past the keep", "null"])
def test_a_later_revert_is_not_said_to_hold_the_body_before_the_first_found(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, first: str
) -> None:
    """The version the write left cannot be read, and no more can what the first revert did: the
    body the last one found may be one the first had moved."""
    _broken(daemon, fake, monkeypatch, op, ((1, "broken"), (1, "done")))
    _spoil(daemon, 1, "version_after")
    if first == "null":
        _says_nothing(daemon, 2, "null")
    else:
        _past_keep(daemon, 2)
    _edit(fake, "added")

    said = str(daemon.revert(3)["error"])

    assert "'before' of write 3 " not in said, said
    # The row of an append names its blocks: its first revert is known by them, whatever it says.
    held = first == "null" and op == "append_body"
    assert ("'before' of write 2 " if held else "page history in Notion") in said, said


def test_an_edit_the_row_of_the_write_itself_tells_of_is_told_beside_a_row_unread(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id = _write(daemon, "append_body", markdown=NEW)["write_id"]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET version_after = 'unknown' WHERE id = ?",
                            (write_id,))
    said = _refused(daemon, fake, write_id)
    assert f"the body write {write_id} left is not known" in said, said
    assert "then delete_blocks those nobody edited since" in said, said
    _spoil(daemon, write_id + 1, "state")

    assert _refused(daemon, fake, write_id) == said


def test_a_body_moved_after_a_revert_of_unknown_outcome_is_not_laid_to_an_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revert whose row cannot be read trashed more than that one can have."""
    _broken(daemon, fake, monkeypatch, "append_body", ())
    second = f"/v1/blocks/{fake.block_ids(P1)[4]}$"
    fake.fail(second, 502, 1, method="DELETE", applied=True)
    fake.fail(second, 500, 9, method="GET")
    assert daemon.revert(1)["code"] == "outcome_unknown"
    fake.clear_failures()
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET version_after = 'unknown' WHERE id = 2")
    assert _reverted(daemon, fake, monkeypatch, 1, "broken") == 3
    _spoil(daemon, 3, "state")

    said = _refused(daemon, fake, 1, "invalid_value")

    assert "the journal row of write 3 cannot be read" in said and "has changed" not in said, said


def test_a_body_a_revert_the_daemon_broke_in_may_have_moved_is_not_laid_to_an_edit(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only its reason told that a request of it went: its row counts no block, and names each
    of them left, as the row of a call that broke at its first trash does."""
    _broken(daemon, fake, monkeypatch, "append_body", ((1, "broken"),))
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET reason = ?, version_after = 'unknown', after_json = json_set("
            "json_remove(after_json, '$.versions'), '$.trashed', 0, '$.left', "
            "json((SELECT json_extract(after_json, '$.made') FROM writes WHERE id = 1))) "
            "WHERE id = 2",
            (landed_then_failed(ValueError()),))
    assert NOT_KNOWN in _refused(daemon, fake, 1, "invalid_value")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET reason = CAST(x'ff' AS TEXT) WHERE id = 2")

    said = _refused(daemon, fake, 1, "invalid_value")

    assert "the journal row of write 2 cannot be read" in said and "has changed" not in said, said


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_the_first_revert_holds_the_body_before_though_the_version_it_found_cannot_be_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    _broken(daemon, fake, monkeypatch, op, ((1, "broken"), (1, "done")))
    _spoil(daemon, 2, "version_before")
    _edit(fake, "added")

    said = str(daemon.revert(3)["error"])

    assert "'before' of write 2 " in said and "no journal row" not in said, said


UNREAD_START = pytest.mark.parametrize("op", ["append_body", "replace_body"])


def _with_no_versions(d: Daemon, write_id: int) -> None:
    """The row of a revert tells no versions of the body at its last trash, as that of one whose
    daemon stopped there: what it found is not known by them to be the body before."""
    with d.conn:
        d.conn.execute("UPDATE writes SET after_json = json_remove(after_json, '$.versions') "
                       "WHERE id = ?", (write_id,))


@UNREAD_START
def test_the_first_revert_holds_the_body_before_though_its_state_cannot_be_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Nor can the version the write left: the row of the first says what it moved."""
    _broken(daemon, fake, monkeypatch, op, ((1, "broken"), (1, "done")))
    left = json.loads(daemon.conn.execute(
        "SELECT before_json FROM writes WHERE id = 2").fetchone()[0])
    _spoil(daemon, 1, "version_after")
    _spoil(daemon, 2, "state")

    answer = daemon.revert(3)

    assert answer["ok"] is True and not answer.get("left"), answer
    assert daemon.read_ok()["markdown"] == left


def test_the_first_revert_holds_the_body_before_though_its_only_trash_had_no_answer(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its row counts no block, but its state says that it may have moved one."""
    _broken(daemon, fake, monkeypatch, "append_body", ())
    left = daemon.read_ok()["markdown"]
    first = f"/v1/blocks/{fake.block_ids(P1)[3]}$"
    fake.fail(first, 502, 1, method="DELETE", applied=True)
    fake.fail(first, 500, 9, method="GET")
    assert daemon.revert(1)["code"] == "outcome_unknown"
    fake.clear_failures()
    assert _reverted(daemon, fake, monkeypatch, 1, "done") == 3
    _spoil(daemon, 1, "version_after")

    answer = daemon.revert(3)

    assert answer["ok"] is True and not answer.get("left"), answer
    assert daemon.read_ok()["markdown"] == left


@UNREAD_START
@pytest.mark.parametrize("past_keep", [False, True], ids=["kept", "past the keep"])
def test_a_later_revert_is_not_done_over_a_first_that_may_have_moved_the_body(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, past_keep: bool
) -> None:
    """Of the first neither its state nor what it moved is known."""
    _broken(daemon, fake, monkeypatch, op, ((1, "broken"), (1, "done")))
    _spoil(daemon, 1, "version_after")
    if past_keep:
        _past_keep(daemon, 2)
    _with_no_versions(daemon, 2)
    _spoil(daemon, 2, "state")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = json_remove(after_json, '$.trashed', "
                            "'$.written') WHERE id = 2")

    said = _refused(daemon, fake, 3, "invalid_value")

    assert ("the journal row of the first is past writes_keep_days" if past_keep else
            "no journal row of theirs holds the body write 1 left") in said, said
    assert "page history in Notion" in said, said


def _unanswered(d: Daemon, fake: FakeNotion) -> int:
    """The row of a revert of write 1 whose first trash landed, its answer lost: it names no
    block that it moved."""
    fake.fail(BLOCK, 502, 1, method="DELETE", applied=True,
              then=lambda: fake.fail(BLOCK, 500, 9, method="GET"))
    answer = d.revert(1)
    fake.clear_failures()
    assert answer["code"] == "outcome_unknown", answer
    return int(answer["write_id"])


@UNREAD_START
@pytest.mark.parametrize("last", ["broken", "done"])
@pytest.mark.parametrize("found", ["read", "no UTF-8"])
def test_a_revert_after_the_first_is_not_asked_what_it_moved(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, last: str,
    found: str
) -> None:
    """The first names the blocks it moved: it holds the body before, whatever moved it on."""
    _broken(daemon, fake, monkeypatch, op, ((1, "broken"),))
    left = json.loads(daemon.conn.execute(
        "SELECT before_json FROM writes WHERE id = 2").fetchone()[0])
    assert _unanswered(daemon, fake) == 3
    assert _reverted(daemon, fake, monkeypatch, 1, last) == 4
    _spoil(daemon, 1, "version_after")
    _spoil(daemon, 3, "state")
    if found != "read":
        _spoil(daemon, 2, "version_before")

    answer = daemon.revert(4)

    assert answer["ok"] is True and not answer.get("left"), answer
    assert daemon.read_ok()["markdown"] == left


@UNREAD_START
@pytest.mark.parametrize("last", ["broken", "done"])
@pytest.mark.parametrize("state", ["no UTF-8", "failed"])
@pytest.mark.parametrize("versions", [True, False], ids=["its versions told", "no versions"])
def test_a_first_revert_whose_trash_landed_once_its_row_was_closed_moved_the_body(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, last: str,
    state: str, versions: bool
) -> None:
    """The version its row says it left is the one it found: the next found another. It holds the
    body before where it tells the body with its trash and without; so does the revert of a
    replace, which names the blocks it wrote before its first trash."""
    _broken(daemon, fake, monkeypatch, op, ())
    left = daemon.read_ok()["markdown"]
    assert _unanswered(daemon, fake) == 2
    assert _reverted(daemon, fake, monkeypatch, 1, last) == 3
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET version_after = version_before, state = 'failed' "
                            "WHERE id = 2")
    if not versions:
        _with_no_versions(daemon, 2)
    if state != "failed":
        _spoil(daemon, 2, "state")
    _spoil(daemon, 1, "version_after")
    stood = fake.block_ids(P1)

    answer = daemon.revert(3)

    if versions or op == "replace_body":
        assert answer["ok"] is True and not answer.get("left"), answer
        assert daemon.read_ok()["markdown"] == left
        return
    assert answer["code"] == "invalid_value" and fake.block_ids(P1) == stood, answer
    assert "no journal row of theirs holds the body write 1 left" in answer["error"], answer
    assert "page history in Notion" in answer["error"], answer


@UNREAD_START
def test_a_first_revert_that_found_the_body_as_the_next_did_moved_nothing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Told by the two versions, whatever else of its row is lost; not with one of them."""
    _broken(daemon, fake, monkeypatch, op, ())
    left = daemon.read_ok()["markdown"]
    fake.fail(BLOCK if op == "append_body" else "/children$", 400, 1,
              method="DELETE" if op == "append_body" else "PATCH", code="validation_error")
    assert daemon.revert(1)["ok"] is False
    assert _reverted(daemon, fake, monkeypatch, 1, "done") == 3
    for write_id, column in ((1, "version_after"), (2, "state"), (2, "after_json")):
        _spoil(daemon, write_id, column)
    held = daemon.conn.execute("SELECT version_before FROM writes WHERE id = 2").fetchone()[0]
    _spoil(daemon, 2, "version_before")
    assert "no journal row of theirs" in _refused(daemon, fake, 3, "invalid_value")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET version_before = ? WHERE id = 2", (held,))

    answer = daemon.revert(3)

    assert answer["ok"] is True and not answer.get("left"), answer
    assert daemon.read_ok()["markdown"] == left


@UNREAD_START
@pytest.mark.parametrize(("spoiled", "done"), [
    (((2, "version_before"),), True),
    (((3, "version_before"),), True),
    (((2, "version_before"), (2, "state")), False),
    (((2, "version_before"), (3, "version_before"), (2, "state")), False),
    (((2, "version_before"), (2, "after_json")), False),
    (((2, "version_before"), (2, "past the keep")), False),
], ids=["its version", "the next one's", "and its state", "both and its state", "and what it did",
        "and past the keep"])
def test_a_first_revert_that_failed_is_told_by_its_row_where_a_version_cannot_be_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str,
    spoiled: tuple[tuple[int, str], ...], done: bool
) -> None:
    """It names no block it moved: that is so where its row says all it did."""
    _broken(daemon, fake, monkeypatch, op, ())
    left = daemon.read_ok()["markdown"]
    fake.fail(BLOCK if op == "append_body" else "/children$", 400, 1,
              method="DELETE" if op == "append_body" else "PATCH", code="validation_error")
    assert daemon.revert(1)["ok"] is False
    assert _reverted(daemon, fake, monkeypatch, 1, "broken") == 3
    assert _reverted(daemon, fake, monkeypatch, 1, "done") == 4
    _with_no_versions(daemon, 2)
    _spoil(daemon, 1, "version_after")
    for write_id, column in spoiled:
        if column == "past the keep":
            _past_keep(daemon, write_id)
            continue
        _spoil(daemon, write_id, column)
        if column == "after_json":  # nor does it tell which version it left
            with daemon.conn:
                daemon.conn.execute("UPDATE writes SET version_after = NULL WHERE id = ?",
                                    (write_id,))
    stood = fake.block_ids(P1)

    answer = daemon.revert(4)

    if done:
        assert answer["ok"] is True and daemon.read_ok()["markdown"] == left, answer
        return
    assert answer["code"] == "invalid_value" and fake.block_ids(P1) == stood, answer
    assert "page history in Notion" in answer["error"], answer


def test_a_later_call_past_the_keep_is_not_why_the_body_before_is_lost(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broken(daemon, fake, monkeypatch, "append_body", ())
    assert _unanswered(daemon, fake) == 2
    for last in ("broken", "broken", "done"):
        row = _reverted(daemon, fake, monkeypatch, 1, last)
    _with_no_versions(daemon, 2)
    _spoil(daemon, 1, "version_after")
    _spoil(daemon, 2, "state")
    _past_keep(daemon, 4)

    said = _refused(daemon, fake, row, "invalid_value")

    assert "no journal row of theirs holds the body write 1 left" in said, said


def _of_no_write(d: Daemon, write_id: int, **cells: object) -> None:
    """The row does not say any more which write it reverted; `cells`: others of it, as given."""
    d.conn.execute("PRAGMA foreign_keys = OFF")
    _spoil(d, write_id, "reverts")
    with d.conn:
        for column, held in cells.items():
            d.conn.execute(f"UPDATE writes SET {column} = ? WHERE id = ?", (held, write_id))
    d.conn.execute("PRAGMA foreign_keys = ON")


@UNREAD_START
@pytest.mark.parametrize(("then", "found"), [
    (("done",), "read"), (("broken",), "read"), (("broken", "done"), "read"),
    (("broken", "done"), "no UTF-8")],
    ids=["done", "broken", "broken, done", "the version the next one found too"])
def test_a_later_revert_is_not_done_over_one_that_does_not_say_which_write_it_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str,
    then: tuple[str, ...], found: str
) -> None:
    """It may be the first, and hold the body the write left: no choice by that write finds it."""
    _broken(daemon, fake, monkeypatch, op, tuple((1, ended) for ended in ("broken", *then)))
    last = 2 + len(then)
    _spoil(daemon, 1, "version_after")
    _of_no_write(daemon, 2)
    if found != "read":
        _spoil(daemon, 3, "version_before")

    said = _refused(daemon, fake, last, "invalid_value")

    assert (f"the journal row of write 2, made before write {last}, does not say which write it "
            "reverted: whether it took a part of write 1 out, and its 'before' is the body write "
            "1 left, is not known; ") in said, said
    assert "page history in Notion" in said and "'before' of write" not in said, said


@UNREAD_START
@pytest.mark.parametrize(("write_id", "column"), [
    (2, "op"), (2, "target_id"), (1, "target_id"), (2, "state"), (2, "version_before"),
    (2, "after_json"), (2, "reason")])
def test_a_cell_that_cannot_be_read_does_not_say_that_a_revert_of_no_write_left_the_body(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, write_id: int,
    column: str
) -> None:
    """It is not known by it to be no revert, of another page or one that moved nothing."""
    _broken(daemon, fake, monkeypatch, op, ((1, "broken"), (1, "done")))
    _spoil(daemon, 1, "version_after")
    _of_no_write(daemon, 2)
    _spoil(daemon, write_id, column)

    said = _refused(daemon, fake, 3, "invalid_value")

    assert "the journal row of write 2, made before write 3, does not say which" in said, said


@UNREAD_START
def test_two_versions_that_cannot_be_read_are_not_one(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """A damaged place may leave the same bytes in both."""
    _broken(daemon, fake, monkeypatch, op, ((1, "broken"), (1, "broken"), (1, "done")))
    _of_no_write(daemon, 2)
    with daemon.conn:
        assert daemon.conn.execute("UPDATE writes SET version_before = CAST(x'ff' AS TEXT) "
                                   "WHERE id IN (2, 3)").rowcount == 2

    said = _refused(daemon, fake, 4, "invalid_value")

    assert "the journal row of write 2, made before write 4, does not say which" in said, said


@UNREAD_START
def test_a_revert_of_no_write_from_before_the_write_is_no_matter(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    _broken(daemon, fake, monkeypatch, op, ((1, "broken"), (1, "done")))
    write_id = int(_write(daemon, op, markdown="a\n\nb\n\nc\n")["write_id"])
    left = daemon.read_ok()["markdown"]
    assert _reverted(daemon, fake, monkeypatch, write_id, "broken") == write_id + 1
    assert _reverted(daemon, fake, monkeypatch, write_id, "done") == write_id + 2
    _spoil(daemon, write_id, "version_after")
    _of_no_write(daemon, 2)

    answer = daemon.revert(write_id + 2)

    assert answer["ok"] is True and not answer.get("left"), answer
    assert daemon.read_ok()["markdown"] == left


@UNREAD_START
def test_a_revert_of_no_write_whose_trash_landed_once_its_row_was_closed_may_have_moved_the_body(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Its row says that it failed with nothing moved; the next found the body at another version."""
    _broken(daemon, fake, monkeypatch, op, ())
    assert _unanswered(daemon, fake) == 2
    assert _reverted(daemon, fake, monkeypatch, 1, "done") == 3
    _spoil(daemon, 1, "version_after")
    _of_no_write(daemon, 2, state="failed", after_json=json.dumps({"left": []}))

    said = _refused(daemon, fake, 3, "invalid_value")

    assert "the journal row of write 2, made before write 3, does not say which" in said, said


@UNREAD_START
def test_the_way_by_hand_after_reverts_in_turn_is_to_no_body_one_of_no_write_may_have_moved(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The words are looked for in rows set aside, which that one is not among."""
    _broken(daemon, fake, monkeypatch, op, (
        (1, "broken"), (1, "broken"), (3, "broken"), (4, "broken")))
    _spoil(daemon, 1, "version_after")
    _of_no_write(daemon, 2)
    _edit(fake, "added", 0)

    said = _refused(daemon, fake, 3)

    assert "were reverted in turn; nothing was written: put the body back by hand from the page " \
        "history in Notion" in said, said


@UNREAD_START
@pytest.mark.parametrize("unsaid", [2, 3], ids=["the one put back", "the one that put it back"])
def test_a_revert_of_no_write_from_before_the_write_stood_anew_is_no_matter(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, unsaid: int
) -> None:
    """The one put back found the body as the first since did; the other is told by its row."""
    _broken(daemon, fake, monkeypatch, op, ((1, "broken"), (2, "done"), (1, "broken")))
    left = json.loads(daemon.conn.execute(
        "SELECT before_json FROM writes WHERE id = 4").fetchone()[0])
    assert _reverted(daemon, fake, monkeypatch, 1, "done") == 5
    _spoil(daemon, 1, "version_after")
    _of_no_write(daemon, unsaid)

    answer = daemon.revert(5)

    assert answer["ok"] is True and not answer.get("left"), answer
    assert daemon.read_ok()["markdown"] == left


@UNREAD_START
@pytest.mark.parametrize("why", [
    "a later one", "of another page", "of no revert", "refused", "it sent nothing",
    "it found the same body"])
def test_a_row_that_does_not_say_what_it_reverted_keeps_no_body_from_a_revert_it_did_not_move(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, why: str
) -> None:
    """The row of the first revert holds the body: one that cannot have moved it is no matter."""
    later = why == "a later one"
    _broken(daemon, fake, monkeypatch, op, ((1, "broken"),) if later else ())
    left = daemon.read_ok()["markdown"]
    if later:
        left = json.loads(daemon.conn.execute(
            "SELECT before_json FROM writes WHERE id = 2").fetchone()[0])
        row = _reverted(daemon, fake, monkeypatch, 1, "broken")
    else:
        fake.fail(BLOCK if op == "append_body" else "/children$", 400, 1,
                  method="DELETE" if op == "append_body" else "PATCH", code="validation_error")
        row = int(daemon.revert(1)["write_id"])
    assert _reverted(daemon, fake, monkeypatch, 1, "done") == row + 1
    _spoil(daemon, 1, "version_after")
    other: dict[str, dict[str, object]] = {
        "of another page": {"target_id": P2}, "of no revert": {"op": "append_body"},
        "refused": {"state": "refused"},
        "it sent nothing": {"state": "pending", "after_json": json.dumps({UNSENT: True})}}
    if why in other:  # which alone says so
        other[why]["version_before"] = "another"
    _of_no_write(daemon, row, **other.get(why, {}))

    answer = daemon.revert(row + 1)

    assert answer["ok"] is True and not answer.get("left"), answer
    assert daemon.read_ok()["markdown"] == left


@UNREAD_START
@pytest.mark.parametrize("first", ["refused", "dry", "failed with no block moved"])
def test_a_first_revert_that_moved_nothing_is_in_no_way_though_its_state_cannot_be_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str, first: str
) -> None:
    _broken(daemon, fake, monkeypatch, op, ())
    left = daemon.read_ok()["markdown"]
    if first == "refused":
        stood = list(fake._children[P1])
        _edit(fake, "added")
        assert daemon.revert(1)["code"] == "version_conflict"
        fake._children[P1] = stood
    elif first == "dry":
        assert daemon.revert(1, dry_run=True)["ok"] is True
    else:
        where = BLOCK if op == "append_body" else "/children$"
        fake.fail(where, 400, 1, method="DELETE" if op == "append_body" else "PATCH",
                  code="validation_error")
        assert daemon.revert(1)["ok"] is False
    assert _reverted(daemon, fake, monkeypatch, 1, "broken") == 3
    _spoil(daemon, 1, "version_after")
    _spoil(daemon, 2, "state")

    answer = daemon.revert(3)

    assert answer["ok"] is True and not answer.get("left"), answer
    assert daemon.read_ok()["markdown"] == left


@UNREAD_START
@pytest.mark.parametrize("reverts", [
    ((1, "broken"), (1, "broken")), ((1, "broken"), (1, "broken"), (1, "done"))])
def test_no_refusal_sends_to_a_revert_whose_state_cannot_be_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    reverts: tuple[tuple[int, str], ...], op: str
) -> None:
    """Its own revert is refused: the way named would end there."""
    _broken(daemon, fake, monkeypatch, op, reverts)
    _spoil(daemon, len(reverts) + 1, "state")

    said = _refused(daemon, fake, 2, "invalid_value")

    assert f"revert write {len(reverts) + 1}" not in said, said
    assert f"the journal row of write {len(reverts) + 1} cannot be read" in said, said


@SAYS_NOTHING
def test_a_revert_refused_is_not_taken_for_one_that_may_have_moved_the_body(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Its state says that it did not, whatever else its row has lost: the edit is told as one."""
    _broken(daemon, fake, monkeypatch, "append_body", ((1, "broken"), (2, "broken")))
    _refused(daemon, fake, 1, "invalid_value")
    assert daemon.writes()[3]["state"] == "refused"
    _edit(fake, "added")
    said = _refused(daemon, fake, 1, "version_conflict")
    _says_nothing(daemon, 4, how)

    assert _refused(daemon, fake, 1, "version_conflict") == said


def test_a_body_not_as_a_revert_left_it_by_a_version_unread_is_not_laid_to_an_edit(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """There is an edit, but which body the revert left its row cannot say."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(4)])
    gone = fake.block_ids(P1)[1:]
    write_id = _write(daemon, "delete_blocks", block_ids=gone)["write_id"]
    fake.fail("^/v1/blocks/[^/]+$", 400, 1, method="PATCH", after=1)
    half = daemon.revert(write_id)
    assert half["code"] == "partial_write", half
    _spoil(daemon, half["write_id"], "version_after")
    _edit(fake, "added")

    said = _refused(daemon, fake, write_id, "invalid_value")

    assert f"the journal row of write {half['write_id']} cannot be read" in said, said
    assert "has changed" not in said and said.endswith(", ".join(gone)), said


def test_the_blocks_of_a_delete_are_not_said_to_be_of_an_append(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Of its revert it is not known which body it left, nor why it ended."""
    _put(fake, P1, [block("paragraph", f"old {n}") for n in range(4)])
    gone = fake.block_ids(P1)[1:]
    write_id = _write(daemon, "delete_blocks", block_ids=gone)["write_id"]
    fake.fail(BLOCK, 400, 1, method="PATCH", after=1)
    half = daemon.revert(write_id)
    assert half["code"] == "partial_write", half
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET state = 'unknown', version_after = NULL "
                            "WHERE id = ?", (half["write_id"],))
    _spoil(daemon, half["write_id"], "reason")

    said = _refused(daemon, fake, write_id, "invalid_value")

    assert said.endswith(
        f"was reverted in part by write {half['write_id']}, and {NOT_KNOWN}: read_body, then see "
        "that none of them stands on another page now (brought back, it would be there twice), then "
        f"bring back from the page history in Notion what is left of the delete: {', '.join(gone[1:])}"
    ), said


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize(("reverts", "spoiled", "asked"), [
    (((1, "broken"), (2, "broken")), 3, 1), (((1, "broken"), (2, "broken")), 2, 3)],
    ids=["below", "above"])
def test_the_way_by_hand_is_the_same_beside_a_revert_whose_op_cannot_be_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    reverts: tuple[tuple[int, str], ...], spoiled: int, asked: int, op: str
) -> None:
    """That it is a revert, and of which write, its row says by `reverts`."""
    _broken(daemon, fake, monkeypatch, op, reverts)
    _edit(fake, "added")
    said = str(daemon.revert(asked)["error"])
    assert BUT_THEIRS.format(1) in said, said
    _spoil(daemon, spoiled, "op")

    assert daemon.revert(asked)["error"] == said


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize("reverts", [((1, "broken"), (2, "done")), ((1, "stopped at its end"),)],
                         ids=["reverted in turn", "stopped"])
def test_a_write_is_reverted_past_a_revert_of_it_whose_op_cannot_be_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    reverts: tuple[tuple[int, str], ...], op: str
) -> None:
    before = _broken(daemon, fake, monkeypatch, op, reverts)
    _spoil(daemon, 2, "op")

    answer = daemon.revert(1)

    assert answer["ok"] is True and not answer.get("left"), answer
    assert daemon.read_ok()["markdown"] == before


def test_a_file_off_the_page_is_known_by_a_revert_whose_op_cannot_be_read(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """Its answer was lost, and it took the file off: the same call again settles it."""
    made = _sent_file(sender)
    lost = _unknown_revert(daemon, fake, made, landed=True)
    _spoil(daemon, lost, "op")

    answer = daemon.revert(made["write_id"])

    assert answer["ok"] is True and answer["write_id"] == lost, answer


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_revert_of_a_revert_whose_op_cannot_be_read_is_reverted(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    before = _broken(daemon, fake, monkeypatch, op, ((1, "done"),))
    assert daemon.revert(2)["write_id"] == 3
    _spoil(daemon, 2, "op")

    answer = daemon.revert(3)

    assert answer["ok"] is True and not answer.get("left"), answer
    assert daemon.read_ok()["markdown"] == before


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_a_call_whose_later_one_was_reverted_by_a_revert_whose_state_cannot_be_read_is_told_so(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """That the later one was reverted its own row says."""
    _broken(daemon, fake, monkeypatch, op, ((1, "broken"), (1, "done"), (3, "done")))
    _spoil(daemon, 4, "state")

    said = _refused(daemon, fake, 2, "invalid_value")

    assert "write 2 is already reverted by write 4, as write 3, " in said, said


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
def test_after_an_edit_the_body_a_revert_whose_state_cannot_be_read_found_is_the_one_named(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Nor can the version the write left: the later call found a body the first had moved."""
    _broken(daemon, fake, monkeypatch, op, ((1, "broken"), (1, "done")))
    _spoil(daemon, 1, "version_after")
    _spoil(daemon, 2, "state")
    _edit(fake, "added")

    said = _refused(daemon, fake, 3, "version_conflict")

    assert "'before' of write 2 " in said and "'before' of write 3 " not in said, said
