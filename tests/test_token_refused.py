"""A token Notion does not accept, revoked or replaced while the sync runs: wherever its 401
comes to a person or a model, the words after it say what to do.

The fake answers `API token is invalid.` with 401, as Notion does. Every name, id and value
is invented.
"""

from __future__ import annotations

import json
import signal
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from daemon import MAIN, P1, PEOPLE, PROFILES, TOKEN, Daemon
from fake_notion import FakeNotion
from support import FakeClock, client_for
from test_read_body import behind
from test_sync_discover import T0, settings_for, tools_over
from test_sync_runner import process_env, trove_sync, wait_for_runs

from trove import db
from trove.catalog import Catalog
from trove.errors import CollectionUnavailable, NothingRegistered
from trove.notion import NotionClient, Stopped, token_refused
from trove.server import Tools
from trove.settings import BodySettings, Settings
from trove.sync import write
from trove.sync.runner import Runner

VARIABLE = "EXAMPLE_SYNC_TOKEN"
ADVICE = token_refused(VARIABLE)
INVALID = json.dumps({"object": "error", "status": 401, "code": "unauthorized",
                      "message": "API token is invalid."}).encode()
# How a refused call puts it: Notion's words, and what to do.
REFUSED = f"HTTP 401 unauthorized: API token is invalid; {ADVICE}"
# How the sync puts it, which keeps the short form of a refusal.
ANSWERED = "Notion answered 401 (unauthorized)"


def revoke(fake: FakeNotion, path: str = "", method: str | None = None) -> None:
    fake.fail(path, 401, 10_000, method=method, raw=INVALID)


def test_the_advice_names_the_variable_and_the_restart() -> None:
    for words in ("Notion did not accept the integration token", "check it", VARIABLE,
                  "environment of trove-sync", "restart trove-sync"):
        assert words in ADVICE
    # Where the name is not known, the key that gives it.
    assert "`token_env`" in token_refused(None) and "None" not in token_refused(None)


# -- the answers from the copy, and the log of the sync ------------------------------


def named(settings: Settings) -> Settings:
    return replace(settings, host=replace(settings.host, token_env=VARIABLE))


@pytest.fixture(name="settings")
def two_databases(tmp_path: Path) -> Settings:
    return named(settings_for(MAIN, PEOPLE, db_path=tmp_path / "trove.db"))


@pytest.fixture(name="conn")
def own_conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    conn = db.open_writer(tmp_path / "trove.db")
    yield conn
    conn.close()


class Sync:
    """A trove-sync started `hours` before the time of the answers, `T0`."""

    def __init__(self, conn: sqlite3.Connection, fake: FakeNotion, settings: Settings,
                 hours: float = 1) -> None:
        self.settings = settings
        self.clock = FakeClock(T0 - timedelta(hours=hours))
        self.runner = Runner(conn, client_for(fake, token_env=settings.host.token_env), settings,
                             clock=self.clock, sleep=self.clock.sleep)
        self.runner.start()

    def full_pass(self) -> None:
        """The next full pass of every database: the first tick only catches up on the
        edits where there was a sync before."""
        self.clock.advance(self.settings.sync.full_interval_s)
        assert "full" in {self.runner.tick(), self.runner.tick()}


@pytest.fixture(name="revoked")
def synced_then_revoked(
    conn: sqlite3.Connection, fake: FakeNotion, settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> Settings:
    """Both databases were read; since then every request got a 401."""
    Sync(conn, fake, settings, hours=2).full_pass()
    revoke(fake)
    caplog.clear()
    Sync(conn, fake, settings).full_pass()
    return settings


def test_freshness_says_once_what_to_do(revoked: Settings) -> None:
    with tools_over(revoked) as tools:
        one = tools.query("example_db")
        both = tools.inspect_sync()

    assert one["items"], "the rows are answered all the same"
    for told in (one["freshness"], both["freshness"]):
        assert told["stale"] is True
        assert ANSWERED in told["warning"] and told["warning"].endswith(f"; {ADVICE}")
        assert told["warning"].count("did not accept the integration token") == 1
        # What failed stays as it was: the advice stands in `warning` alone.
        assert told["attempt_error"].endswith(ANSWERED)


def test_the_problem_of_the_search_says_what_to_do(revoked: Settings) -> None:
    with tools_over(revoked) as tools:
        (line,) = [p for p in tools.inspect_sync()["problems"] if "search for databases" in p]

    assert f"{ANSWERED}; {ADVICE}; a new database is not synced" in line


def test_a_refusal_with_nothing_synced_says_what_to_do(
    conn: sqlite3.Connection, fake: FakeNotion, tmp_path: Path
) -> None:
    """The token is refused from the first start."""
    nothing = named(settings_for(exclude=(db.PAGES,), db_path=tmp_path / "trove.db"))
    revoke(fake)
    Sync(conn, fake, nothing)

    with tools_over(nothing) as tools, pytest.raises(CollectionUnavailable) as none_known:
        tools.describe()
    since = replace(nothing, sources=(MAIN,))
    with tools_over(since) as tools, pytest.raises(NothingRegistered) as unregistered:
        tools.inspect_sync()

    assert str(none_known.value).endswith(f"{ANSWERED}; {ADVICE}")
    assert f"{ANSWERED}; {ADVICE}; put that right" in str(unregistered.value)


@pytest.mark.usefixtures("revoked")
def test_every_line_of_the_log_about_it_says_what_to_do(
    caplog: pytest.LogCaptureFixture
) -> None:
    lines = [r.getMessage() for r in caplog.get_records("setup") if "401" in r.getMessage()]

    for said in ("schema not read at start", "pass failed", "discovery of data sources"):
        assert any(said in line for line in lines), (said, lines)
    for line in lines:
        assert line.endswith(ADVICE), line


def test_the_line_of_a_body_not_read_says_what_to_do(
    conn: sqlite3.Connection, fake: FakeNotion, settings: Settings,
    caplog: pytest.LogCaptureFixture
) -> None:
    sync = Sync(conn, fake, replace(settings, bodies=BodySettings(enabled=True, rpm=600)))
    sync.full_pass()
    revoke(fake, "^/v1/blocks/")
    sync.clock.stop_after = len(sync.clock.sleeps) + 3
    sync.runner.run(sync.clock.stop)

    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("body of ")]
    assert lines and all(REFUSED in line for line in lines), lines
    # What the sync keeps is the short form, as in every other column.
    kept = {row[0] for row in conn.execute(
        "SELECT last_error FROM body_queue WHERE last_error IS NOT NULL")}
    assert kept == {"HTTP 401 unauthorized: API token is invalid."}


# -- once Notion has accepted a token since ----------------------------------------


SINCE = "Notion has accepted the integration token since"


def told_of(settings: Settings, now: Callable[[], datetime] = lambda: T0) -> list[str]:
    """The warnings of the pages outside databases and of a database, and the problems."""
    catalog = Catalog(settings, now=now)
    try:
        tools = Tools(catalog)
        warnings = [tools.query(name)["freshness"]["warning"] or ""
                    for name in (db.PAGES, "example_db")]
        return [*warnings, *tools.inspect_sync()["problems"]]
    finally:
        catalog.close()


@pytest.mark.parametrize("synced_before", [False, True], ids=["from the start", "revoked later"])
def test_with_a_new_token_no_answer_says_to_change_it_again(
    conn: sqlite3.Connection, fake: FakeNotion, settings: Settings,
    caplog: pytest.LogCaptureFixture, synced_before: bool
) -> None:
    """The process with the token refused ended without a word, and the next has a good
    one. The pages outside databases quote the 401 until their next sweep, hours later."""
    if synced_before:
        Sync(conn, fake, settings, hours=9).full_pass()
    revoke(fake)
    Sync(conn, fake, settings, hours=6).full_pass()
    fake.clear_failures()
    caplog.clear()

    sync = Sync(conn, fake, settings, hours=5.7)  # three minutes later
    quoted = 0
    for _ in range(60):
        pages, database, *problems = told_of(settings, lambda: sync.clock.now)
        for said in (pages, database, *problems):
            assert ADVICE not in said, (sync.clock.now, said)
        for said in (pages, database):
            quoted += ANSWERED in said
            assert said.count(SINCE) == (ANSWERED in said), said
        for said in problems:  # told as past too
            assert ANSWERED not in said or SINCE in said or "the last failed: " in said, said
        sync.clock.advance(300)
        sync.runner.tick()

    assert quoted, "no answer quoted the old refusal: the test shows nothing"
    assert ("no sweep has passed yet" in caplog.text) is not synced_before
    # A run that went well had an answer of Notion: the token was accepted in it.
    assert conn.execute("SELECT count(*) FROM sync_runs WHERE ok AND kind != 'bodies' "
                        "AND requests = 0").fetchone()[0] == 0
    assert ADVICE not in caplog.text


@pytest.mark.parametrize("bodies", [False, True])
def test_a_token_refused_still_is_told_of_after_a_restart(
    conn: sqlite3.Connection, fake: FakeNotion, settings: Settings, bodies: bool
) -> None:
    """A round of the bodies leaves its row in the journal though Notion refused them."""
    settings = replace(settings, bodies=BodySettings(enabled=bodies, rpm=600))
    Sync(conn, fake, settings, hours=3).full_pass()
    revoke(fake)
    Sync(conn, fake, settings, hours=2).full_pass()

    sync, last = Sync(conn, fake, settings), set()
    for _ in range(6):
        sync.clock.stop.clear()
        sync.clock.stop_after = len(sync.clock.sleeps) + 1
        sync.runner.run(sync.clock.stop)
        last.add(conn.execute("SELECT kind FROM sync_runs ORDER BY id DESC").fetchone()[0])
        for said in told_of(settings)[:2]:
            assert said.count(ADVICE) == 1 and SINCE not in said, said
    assert ("bodies" in last) is bodies


def test_a_token_refused_for_longer_than_the_journal_is_kept_is_told_of(
    conn: sqlite3.Connection, fake: FakeNotion, settings: Settings
) -> None:
    """Only a full pass that went well drops old rows, so none of a token refused since."""
    assert settings.sync.runs_keep_days < 20
    Sync(conn, fake, settings, hours=24 * 30).full_pass()
    revoke(fake)
    Sync(conn, fake, settings, hours=24 * 29).full_pass()
    assert told_of(settings)[1].count(ADVICE) == 1  # the sync is down since

    Sync(conn, fake, settings).full_pass()

    assert told_of(settings)[1].count(ADVICE) == 1
    since = conn.execute("SELECT min(started_at) FROM sync_runs WHERE instr(error, ?)",
                         (ANSWERED,)).fetchone()[0]
    assert since < db.stamp(T0 - timedelta(days=28))


def test_a_refusal_the_journal_has_dropped_is_over(
    conn: sqlite3.Connection, fake: FakeNotion, settings: Settings
) -> None:
    revoke(fake)
    Sync(conn, fake, settings, hours=1).full_pass()
    fake.clear_failures()
    Sync(conn, fake, settings, hours=0.7).runner.tick()
    assert write.prune_runs(conn, db.stamp(T0)) > 0  # as that pass does, days later
    assert conn.execute("SELECT count(*) FROM sync_runs WHERE instr(error, ?)",
                        (ANSWERED,)).fetchone()[0] == 0

    pages = told_of(settings)[0]
    assert ANSWERED in pages and SINCE in pages and ADVICE not in pages

    revoke(fake)
    Sync(conn, fake, settings, hours=0.5).full_pass()
    assert told_of(settings)[1].count(ADVICE) == 1


def test_a_run_cut_short_by_a_stop_does_not_say_the_token_is_accepted(
    conn: sqlite3.Connection, fake: FakeNotion, settings: Settings,
    monkeypatch: pytest.MonkeyPatch
) -> None:
    def stopped(*_args: object, **_more: object) -> dict:
        raise Stopped

    Sync(conn, fake, settings, hours=3).full_pass()
    revoke(fake)
    Sync(conn, fake, settings, hours=2).full_pass()
    monkeypatch.setattr(NotionClient, "_send", stopped)
    before = conn.execute("SELECT max(id) FROM sync_runs").fetchone()[0]
    Sync(conn, fake, settings).full_pass()

    ended = conn.execute("SELECT DISTINCT kind, ok FROM sync_runs WHERE id > ?", (before,))
    assert {tuple(row) for row in ended} == {("discover", 0), ("incremental", 0), ("full", 0)}
    assert told_of(settings)[1].count(ADVICE) == 1


def test_a_token_revoked_again_is_told_of_again(
    conn: sqlite3.Connection, fake: FakeNotion, settings: Settings
) -> None:
    for hours in (8, 4):
        fake.clear_failures()
        Sync(conn, fake, settings, hours=hours).full_pass()
        assert not any(ADVICE in said for said in told_of(settings))
        revoke(fake)
        Sync(conn, fake, settings, hours=hours - 2).full_pass()
        assert ADVICE in told_of(settings)[1]


def test_an_outage_after_the_token_is_accepted_brings_no_advice_back(
    conn: sqlite3.Connection, fake: FakeNotion, settings: Settings
) -> None:
    """The last pass failed, though not by the token: the pages outside databases, not swept
    since, quote the 401 still."""
    revoke(fake)
    Sync(conn, fake, settings, hours=6).full_pass()
    fake.clear_failures()
    sync = Sync(conn, fake, settings, hours=5.7)
    sync.runner.tick()
    fake.fail(".*", 503, times=10_000)
    sync.clock.advance(120)
    sync.runner.tick()

    last = conn.execute("SELECT ok, error FROM sync_runs ORDER BY id DESC").fetchone()
    assert not last["ok"] and "503" in last["error"]
    pages = told_of(settings)[0]
    assert ANSWERED in pages and SINCE in pages and ADVICE not in pages, pages


def test_a_pass_with_no_edits_after_it_says_the_token_is_accepted(
    conn: sqlite3.Connection, fake: FakeNotion, settings: Settings
) -> None:
    """Its row is that of the hour, begun before the refusal."""
    settings = replace(settings, sync=replace(settings.sync, full_interval_s=600))
    sync = Sync(conn, fake, settings)
    kinds = [sync.runner.tick()]
    sync.clock.advance(60)
    kinds.append(sync.runner.tick())
    sync.clock.advance(600)
    revoke(fake)
    kinds.append(sync.runner.tick())
    fake.clear_failures()
    before = conn.execute("SELECT max(id) FROM sync_runs").fetchone()[0]
    assert any(ANSWERED in said and ADVICE in said for said in told_of(settings))
    sync.clock.advance(60)
    kinds.append(sync.runner.tick())

    assert kinds == ["full", "incremental", "full", "incremental"]
    assert conn.execute("SELECT max(id) FROM sync_runs").fetchone()[0] == before
    said = [line for line in told_of(settings) if ANSWERED in line]
    assert said and all(SINCE in line and ADVICE not in line for line in said), said


def test_the_line_of_pages_that_wait_for_their_first_sweep_says_what_to_do(
    conn: sqlite3.Connection, fake: FakeNotion, settings: Settings,
    caplog: pytest.LogCaptureFixture
) -> None:
    revoke(fake)
    sync = Sync(conn, fake, settings)
    sync.runner.tick()
    sync.clock.advance(60)
    sync.runner.tick()

    (line,) = [r.getMessage() for r in caplog.records if "no sweep has passed" in r.getMessage()]
    assert ANSWERED in line and line.endswith(f"; {ADVICE}")


@pytest.mark.parametrize("status", [403, 500])
def test_another_failure_of_the_sync_gets_no_advice_about_the_token(
    conn: sqlite3.Connection, fake: FakeNotion, settings: Settings,
    caplog: pytest.LogCaptureFixture, status: int,
) -> None:
    Sync(conn, fake, settings, hours=2).full_pass()
    fake.fail("", status, 10_000, code="restricted_resource")
    Sync(conn, fake, settings).full_pass()

    with tools_over(settings) as tools:
        told = json.dumps(tools.inspect_sync())

    assert str(status) in told and str(status) in caplog.text
    assert "integration token" not in told and "token" not in caplog.text


# -- the calls carried out in Notion ------------------------------------------------


@pytest.fixture(name="daemon")
def named_daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    d = Daemon(short_dir, fake, token_env=VARIABLE)
    d.profiles_path.write_text(PROFILES + '\n[profiles.owner]\nadmin = ["example_db"]\n')
    yield d
    d.close()


CALLS: dict[str, Callable[[Daemon], dict[str, Any]]] = {
    "update_page": lambda d: {"profile": "editor", "page_id": P1,
                              "expected_version": d.version(P1), "properties": {"Done": True}},
    "create_page": lambda _d: {"profile": "editor", "parent": {"collection": "example_db"},
                               "properties": {"Name": "Item"}},
    "add_comment": lambda _d: {"profile": "editor", "page_id": P1, "text": "hello"},
    "update_database": lambda _d: {"profile": "owner", "collection": "example_db",
                                   "title": "Renamed"},
    "read_body": lambda _d: {"page_id": P1},
    "list_comments": lambda _d: {"page_id": P1},
    "list_templates": lambda _d: {"collection": "example_db"},
    "list_views": lambda _d: {"profile": "owner", "collection": "example_db"},
}


def refused_by_the_token(daemon: Daemon, answer: dict[str, Any]) -> None:
    assert (answer["ok"], answer["code"]) == (False, "notion_error"), answer
    assert REFUSED in answer["error"]
    assert answer["error"].count("did not accept the integration token") == 1
    assert TOKEN not in json.dumps(answer) + json.dumps(daemon.writes())


@pytest.mark.parametrize("op", CALLS)
def test_a_call_says_what_to_do(daemon: Daemon, fake: FakeNotion, op: str) -> None:
    request = CALLS[op](daemon)
    revoke(fake)

    refused_by_the_token(daemon, daemon.call(op=op, **request))


def test_the_copy_of_a_body_given_in_place_of_a_live_read_says_what_to_do(
    daemon: Daemon, fake: FakeNotion
) -> None:
    tools = behind(daemon, fake)
    revoke(fake)

    answer = tools.read_body(P1)

    assert (answer["source"], answer["body_stale"]) == ("db", True), answer
    assert REFUSED in answer["warning"], answer
    assert TOKEN not in json.dumps(answer)


def test_a_write_that_looks_for_a_person_by_name_says_what_to_do(
    daemon: Daemon, fake: FakeNotion
) -> None:
    revoke(fake, "^/v1/users")

    refused_by_the_token(daemon, daemon.call(
        profile="editor", page_id=P1, expected_version=daemon.version(P1),
        properties={"Who": ["Ada Corran"]}))


@pytest.mark.parametrize(("lost", "look", "request_"), [
    ("^/v1/pages$", ("^/v1/data_sources/.*/query$", "POST"),
     {"op": "create_page", "parent": {"collection": "example_db"},
      "properties": {"Name": "Item"}}),
    ("^/v1/comments$", ("^/v1/comments", "GET"),
     {"op": "add_comment", "page_id": P1, "text": "hello"}),
], ids=["create_page", "add_comment"])
def test_a_write_that_cannot_look_whether_it_landed_says_what_to_do(
    daemon: Daemon, fake: FakeNotion, lost: str, look: tuple[str, str],
    request_: dict[str, Any]
) -> None:
    fake.fail(lost, 503, 1, method="POST", applied=True)
    revoke(fake, *look)
    daemon.call(profile="editor", idempotency_key="k-1", **request_)

    again = daemon.call(profile="editor", idempotency_key="k-1", **request_)

    assert again["code"] == "outcome_unknown", again
    assert "401" in again["error"] and ADVICE in again["error"], again


def test_the_line_of_a_page_written_and_not_read_back_says_what_to_do(
    daemon: Daemon, fake: FakeNotion, caplog: pytest.LogCaptureFixture
) -> None:
    fake.fail(f"/v1/pages/{P1}$", 401, 5, method="GET", after=1, raw=INVALID)

    answer = daemon.call(op="update_page", **CALLS["update_page"](daemon))

    assert answer["ok"] is True, answer
    (line,) = [r.getMessage() for r in caplog.records if "not read back" in r.getMessage()]
    assert line.endswith(f"{ANSWERED}; {ADVICE}")


def test_a_call_refused_for_another_reason_gets_no_advice_about_the_token(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("", 403, 10, code="restricted_resource")

    answer = daemon.call(op="list_templates", collection="example_db")

    assert "HTTP 403" in answer["error"] and "token" not in answer["error"], answer


# -- the process ---------------------------------------------------------------------


def test_trove_sync_names_the_variable_its_config_gives(tmp_path: Path, fake: FakeNotion) -> None:
    revoke(fake)
    env = process_env(tmp_path, fake.base_url,
                      f'[sync]\ndb_path = "t.db"\ntoken_env = "{VARIABLE}"\n')
    env[VARIABLE] = env.pop("TROVE_NOTION_TOKEN")
    with subprocess.Popen([trove_sync()], env=env, stderr=subprocess.PIPE, text=True) as proc:
        try:
            seen = wait_for_runs(tmp_path / "t.db", {"discover"})
            proc.send_signal(signal.SIGTERM)
            _out, err = proc.communicate(timeout=30)
        finally:
            proc.kill()

    assert seen, err
    assert f"{ANSWERED}; {ADVICE}" in err
    assert env[VARIABLE] not in err
