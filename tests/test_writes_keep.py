"""How long the journal of writes keeps what a write overwrote ([sync]
writes_keep_days): unset, the journal is kept whole; set, a full pass takes the
bodies (`before_json`, `after_json`) out of the closed rows older than that and
leaves their metadata, a mark saying so, and no revert. Every id and value is
invented."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from daemon import P1, Daemon
from db_fixtures import host_settings
from fake_notion import FakeNotion
from interrupting import Interrupting
from support import client_for

from trove import db
from trove.catalog import Catalog
from trove.settings import Settings, Source, SyncSettings
from trove.sync import write_journal
from trove.sync.runner import Runner
from trove.sync.write_journal import PAST_KEEP, Journal
from trove.version import canonical_json

DS = "00000000-0000-4000-8000-0000000000d1"
SOURCE = Source(name="loans", data_source_id=DS)
NOW = "2026-10-17T07:00:00.000Z"
OLD = "2026-09-01T07:00:00.000Z"  # 46 days before NOW
YOUNG = "2026-10-10T07:00:00.000Z"  # 7 days before NOW
TARGET = "00000000-0000-4000-8000-000000000001"
BEFORE = canonical_json({"properties": {"Name": {"type": "title", "title": "old" * 200}}})
AFTER = canonical_json({"properties": {"Name": {"type": "title", "title": "new" * 200}}})


def settings_for(path: Path, keep: int | None) -> Settings:
    return host_settings(
        SOURCE,
        sync=SyncSettings(writes_keep_days=keep),
        path=path,
    )


@pytest.fixture
def loans():
    with FakeNotion() as fake:
        fake.add_source(DS, {"title": [], "properties": {}})
        yield fake


def journal_row(conn: sqlite3.Connection, created: str, state: str = "done", *,
                before: str | None = BEFORE, after: str | None = AFTER, **more) -> int:
    fields = {"created_at": created, "finished_at": None if state == "pending" else created,
              "profile": "editor", "profiles_sha": "s", "caller": "c", "op": "update_page",
              "target_kind": "page", "target_id": TARGET, "collection": "loans",
              "state": state, "before_json": before, "after_json": after,
              "version_before": "v1", "version_after": "v2", "peer_uid": 501, **more}
    with db.transaction(conn):
        cur = conn.execute(f"INSERT INTO writes({', '.join(fields)}) "
                           f"VALUES ({', '.join('?' * len(fields))})", tuple(fields.values()))
    return cur.lastrowid  # type: ignore[return-value]


def rows(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM writes ORDER BY id")]


def full_tick(conn, client, settings: Settings, now: str) -> None:
    """The daemon's ticks up to one that reads the collections whole."""
    runner = Runner(conn, client, settings, clock=lambda: datetime.fromisoformat(now),
                    sleep=lambda s: None)
    while runner.tick() != "full":
        pass


def full(conn, notion: FakeNotion, path: Path, keep: int | None, now: str = NOW) -> None:
    full_tick(conn, client_for(notion), settings_for(path, keep), now)


def test_without_the_key_a_full_pass_changes_no_row_of_the_journal(
    loans, conn, tmp_path: Path
) -> None:
    for state in ("done", "refused", "failed", "dry_run", "pending", "unknown"):
        journal_row(conn, "2001-01-01T00:00:00.000Z", state)
    held = rows(conn)

    full(conn, loans, tmp_path / "trove.db", None)

    assert rows(conn) == held


def test_closed_rows_past_the_keep_lose_their_bodies_and_keep_the_rest(
    loans, conn, tmp_path: Path
) -> None:
    old = {state: journal_row(conn, OLD, state) for state in ("done", "refused", "failed",
                                                              "dry_run")}
    reverted = journal_row(conn, OLD)
    revert = journal_row(conn, OLD, op="revert", reverts=reverted)
    conn.execute("UPDATE writes SET reverted_by = ? WHERE id = ?", (revert, reverted))
    young = journal_row(conn, YOUNG)
    held = {r["id"]: r for r in rows(conn)}

    full(conn, loans, tmp_path / "trove.db", 30)

    after = {r["id"]: r for r in rows(conn)}
    for rid in [*old.values(), reverted, revert]:
        row, was = after[rid], held[rid]
        assert row["before_json"] is None
        assert json.loads(row["after_json"]) == {PAST_KEEP: NOW}
        # Everything but the bodies stands: ids, the call, its outcome, the reverts.
        same = {k: v for k, v in row.items() if k not in ("before_json", "after_json")}
        assert same == {k: v for k, v in was.items() if k not in ("before_json", "after_json")}
    assert after[reverted]["reverted_by"] == revert and after[revert]["reverts"] == reverted
    assert after[young] == held[young]


def test_the_days_of_a_row_go_on_from_the_end_of_its_write(
    loans, conn, tmp_path: Path
) -> None:
    """A write begun long ago that a later call ended (`Journal.take`)."""
    late, old = (journal_row(conn, OLD, finished_at=ended) for ended in (YOUNG, OLD))
    held = {r["id"]: r for r in rows(conn)}

    full(conn, loans, tmp_path / "trove.db", 30)

    after = {r["id"]: r for r in rows(conn)}
    assert after[late] == held[late]
    assert after[old]["before_json"] is None


def test_rows_left_open_are_not_touched_at_any_age(loans, conn, tmp_path: Path) -> None:
    for state in ("pending", "unknown"):
        journal_row(conn, "2001-01-01T00:00:00.000Z", state)
    held = rows(conn)

    full(conn, loans, tmp_path / "trove.db", 1)

    assert rows(conn) == held


def test_a_name_stays_in_the_row_of_a_file_and_of_no_other_write(
    loans, conn, tmp_path: Path
) -> None:
    # Of a file it is what a call with the same one is told by; of a view, what was written.
    kept = {"name": "q3.pdf", "upload_id": "u1", "block_id": TARGET}
    file, view = (journal_row(conn, OLD, op=op, before=None,
                              after=canonical_json({**kept, "size": 7}))
                  for op in ("attach_file", "create_view"))

    full(conn, loans, tmp_path / "trove.db", 30)

    after = {r["id"]: json.loads(r["after_json"]) for r in rows(conn)}
    assert after == {file: {**kept, PAST_KEEP: NOW}, view: {"block_id": TARGET, PAST_KEEP: NOW}}


def test_the_ids_a_retry_with_a_key_answers_stay(loans, conn, tmp_path: Path) -> None:
    # A done add_comment answers a call with its key again from the row: its ids
    # and what it held not as asked stay; its text goes.
    kept = {"comment_id": "c1", "discussion_id": "d1", "block_id": TARGET,
            "not_as_asked": ["text"]}
    rid = journal_row(conn, OLD, op="add_comment", idempotency_key="k1", before=None,
                      after=canonical_json({**kept, "text": "hello " * 100}))

    full(conn, loans, tmp_path / "trove.db", 30)

    (row,) = [r for r in rows(conn) if r["id"] == rid]
    assert json.loads(row["after_json"]) == {**kept, PAST_KEEP: NOW}
    assert row["idempotency_key"] == "k1"


def test_a_row_with_a_key_that_is_not_done_is_left_whole(loans, conn, tmp_path: Path) -> None:
    # A call with its key takes it up again (`retry_keyed`): it keeps what it asked.
    for state in ("failed", "refused", "dry_run"):
        journal_row(conn, OLD, state, op="create_page", idempotency_key=f"k-{state}")
    held = rows(conn)

    full(conn, loans, tmp_path / "trove.db", 30)

    assert rows(conn) == held


def test_a_second_pass_changes_nothing(loans, conn, tmp_path: Path) -> None:
    journal_row(conn, OLD)
    journal_row(conn, OLD, before=None)
    journal_row(conn, OLD, after=None)
    full(conn, loans, tmp_path / "trove.db", 30)
    held = rows(conn)

    later = "2026-10-17T08:00:00.000Z"
    full(conn, loans, tmp_path / "trove.db", 30, now=later)

    assert rows(conn) == held
    cutoff = "2026-09-17T08:00:00.000Z"
    assert write_journal.trim_past_keep(conn, cutoff, later) == 0


def test_a_row_with_no_body_is_left_as_it_is(loans, conn, tmp_path: Path) -> None:
    rid = journal_row(conn, OLD, "refused", before=None, after=None)

    full(conn, loans, tmp_path / "trove.db", 30)

    (row,) = [r for r in rows(conn) if r["id"] == rid]
    assert (row["before_json"], row["after_json"]) == (None, None)


def test_a_trim_stopped_between_batches_is_finished_by_the_next(
    loans, conn, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(write_journal, "TRIM_BATCH", 2)
    ids = [journal_row(conn, OLD) for _ in range(5)]
    cutoff = "2026-09-17T07:00:00.000Z"
    stopping = Interrupting(conn, "COMMIT", nth=1)

    with pytest.raises(KeyboardInterrupt):
        write_journal.trim_past_keep(stopping.connection, cutoff, NOW)

    trimmed = [r["id"] for r in rows(conn) if r["before_json"] is None]
    assert trimmed == ids[:2]
    assert write_journal.trim_past_keep(conn, cutoff, NOW) == 3
    assert all(json.loads(r["after_json"]) == {PAST_KEEP: NOW} for r in rows(conn))


def test_a_tick_trims_the_journal_once_however_many_collections_it_reads(
    loans, conn, tmp_path: Path
) -> None:
    other = "00000000-0000-4000-8000-0000000000d2"
    loans.add_source(other, {"title": [], "properties": {}})
    settings = replace(settings_for(tmp_path / "trove.db", 30),
                       sources=(SOURCE, Source(name="fines", data_source_id=other)))
    journal_row(conn, OLD)
    looked: list[str] = []
    conn.set_trace_callback(
        lambda sql: looked.append(sql) if sql.startswith(
            "SELECT id, created_at, after_json, op FROM writes") else None)

    full_tick(conn, client_for(loans), settings, NOW)

    assert len(looked) == 1
    assert [r["before_json"] for r in rows(conn)] == [None]


def test_the_wal_is_given_back_after_a_trim(loans, conn, tmp_path: Path) -> None:
    for _ in range(50):
        journal_row(conn, OLD)
    wal = tmp_path / "trove.db-wal"
    assert wal.stat().st_size > 0

    full(conn, loans, tmp_path / "trove.db", 30)

    assert wal.stat().st_size == 0


def test_writes_shows_a_row_past_the_keep_with_its_mark(loans, conn, tmp_path: Path) -> None:
    rid = journal_row(conn, OLD)
    path = tmp_path / "trove.db"
    full(conn, loans, path, 30)

    catalog = Catalog(settings_for(path, 30), now=lambda: datetime.fromisoformat(NOW))
    (row,) = [r for r in catalog.answer().writes(None, None, None, 50) if r["id"] == rid]

    assert row["before"] is None and row["after"] == {PAST_KEEP: NOW}
    assert (row["op"], row["state"], row["target_id"]) == ("update_page", "done", TARGET)


def test_a_revert_of_a_row_past_the_keep_is_refused(daemon: Daemon, fake: FakeNotion) -> None:
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties={"Done": True})
    assert done["ok"] is True, done
    daemon.conn.execute("UPDATE writes SET created_at = ?, finished_at = ? WHERE id = ?",
                        (OLD, OLD, done["write_id"]))
    settings = replace(daemon.settings, sync=SyncSettings(writes_keep_days=30))
    full_tick(daemon.conn, daemon.client, settings, NOW)
    requests = len(fake.requests)

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert answer["error"] == (
        f"invalid_value: journal row {done['write_id']} past writes_keep_days: what it overwrote is no "
        "longer kept")
    # Refused from the journal alone: nothing was read or sent.
    assert len(fake.requests) == requests


class _Read(list):
    def fetchall(self) -> list:
        return list(self)


class _Reopening:
    """The writer's connection, on which another call takes up a failed row
    (`Journal.again_unsent`) right after the trim has read it closed."""

    def __init__(self, conn: sqlite3.Connection, row: int) -> None:
        self._conn, self._row = conn, row

    def execute(self, sql: str, *args):
        cursor = self._conn.execute(sql, *args)
        if sql == write_journal._TRIMMABLE:
            found = cursor.fetchall()
            self._conn.execute("UPDATE writes SET state = 'pending' WHERE id = ?", (self._row,))
            return _Read(found)
        return cursor

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


def test_a_row_open_again_since_it_was_read_is_left(loans, conn, tmp_path: Path) -> None:
    taken = journal_row(conn, OLD, "failed")
    other = journal_row(conn, OLD, "failed")
    held = rows(conn)[0]

    trimmed = write_journal.trim_past_keep(
        _Reopening(conn, taken), "2026-09-17T07:00:00.000Z", NOW)  # type: ignore[arg-type]

    assert trimmed == 1
    (row,) = [r for r in rows(conn) if r["id"] == taken]
    assert row == {**held, "state": "pending"}
    assert [r["before_json"] for r in rows(conn) if r["id"] == other] == [None]


@pytest.mark.parametrize("after", ["{cut", '["name"]', '"name"'])
def test_a_row_whose_after_is_no_object_is_trimmed_as_the_others(
    loans, conn, tmp_path: Path, after: str
) -> None:
    broken, whole = (journal_row(conn, OLD, op="attach_file", after=text)
                     for text in (after, canonical_json({"name": "q3.pdf"})))

    full(conn, loans, tmp_path / "trove.db", 30)

    held = {r["id"]: r for r in rows(conn)}
    assert json.loads(held[broken]["after_json"]) == {PAST_KEEP: NOW}
    assert held[broken]["before_json"] is None
    assert json.loads(held[whole]["after_json"]) == {"name": "q3.pdf", PAST_KEEP: NOW}


def test_what_a_request_learnt_is_put_in_no_row_whose_after_is_no_object(conn) -> None:
    journal = Journal(conn, op="attach_file", target_kind="page", target_id=TARGET)
    journal.open("pending", after_json='["a"]')

    journal.sending(upload_id="u1")

    assert [json.loads(r["after_json"]) for r in rows(conn)] == [["a"]]


@pytest.mark.parametrize("ends_with", [None, "new.pdf"])
def test_the_files_beside_ours_go_from_a_row_that_failed(conn, ends_with: str | None) -> None:
    """Whether what the row keeps is as it was opened, or is written with its end."""
    def held(name: str) -> str:
        return canonical_json({"name": name, "namesakes": ["n"]})

    journal = Journal(conn, op="attach_file", target_kind="page", target_id=TARGET)
    journal.sends_list = True
    journal.open("pending", after_json=held("q3.pdf"))

    journal.close("failed", reason="x",
                  **({"after_json": held(ends_with)} if ends_with else {}))

    assert [json.loads(r["after_json"]) for r in rows(conn)] == [{"name": ends_with or "q3.pdf"}]


def test_the_files_beside_ours_stay_in_a_row_that_broke_once_its_list_went(conn) -> None:
    """The list may have landed: they tell its file from those of its name."""
    held = {"name": "q3.pdf", "namesakes": ["n"]}
    journal = Journal(conn, op="attach_file", target_kind="page", target_id=TARGET)
    journal.sends_list = True
    journal.open("pending", after_json=canonical_json(held))

    journal.close("failed", reason=f"{write_journal.LANDED_THEN_FAILED}: x")

    assert [json.loads(r["after_json"]) for r in rows(conn)] == [held]
