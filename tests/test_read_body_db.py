"""`read_body` from the database: a body the sync keeps answers without the daemon.

The server is a real process over stdio; the database is a synthetic file the
sync side fills (`db_fixtures.SyncDb`), its bodies read by the sync's own
worker from the fake Notion. In place of the daemon a stub socket answers
every live read with one body and counts the requests: a fresh copy reaches it
not at all. Every name, id and text is invented.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import sqlite3
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import NOW, SyncDb, page_id, settings_for, settings_toml, write_toml
from fake_notion import FakeNotion
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from support import (
    NOTION_VERSION,
    aged,
    empty_fake,  # noqa: F401 - fixture
)
from test_body import block
from test_server_write import Stub, _env, _payload, _refusal

from trove import body_held, db
from trove.body import render
from trove.notion import NotionClient
from trove.settings import BodySettings
from trove.sync import bodies
from trove.sync.write_journal import CutByTrash

LIVE = {"ok": True, "markdown": "live text\n", "body_version": "v-live", "lossless": True}
EDITED = "2026-10-17T10:00:00.000Z"
LOAN = page_id(11)
MEMBER = page_id(1)


class Setup:
    """The database, the stub daemon and the trove.toml of one test."""

    def __init__(self, root: Path, fake: FakeNotion) -> None:
        self.root = root
        self.fake = fake
        self.path = root / "t.db"
        self.sync = SyncDb(self.path)
        self.sync.register()
        self.sync.put("loans", 11, Name="Drill", edited=EDITED)
        self.sync.put("members", 1, Name="Greta", edited=EDITED)
        # The server's clock is the real one: the sync succeeded just now.
        self.sync.succeed_all(db.utc_now())
        self.socket = root / "d.sock"
        self.stub: Stub | None = None
        (root / "profiles.toml").write_text('[profiles.editor]\nwrite = ["loans"]\n')

    def keep(self, *pages: tuple[str, list[dict]]) -> None:
        """The sync reads these bodies as it does on the host, with [bodies] on."""
        for page, blocks in pages:
            self.fake.put_children(page, blocks)
        settings = dataclasses.replace(settings_for(self.path),
                                       bodies=BodySettings(enabled=True, rpm=600))
        client = NotionClient("synthetic-token-0000", version=NOTION_VERSION,
                              base_url=self.fake.base_url, sleep=lambda s: None)
        worker = aged(bodies.Worker(self.sync.conn, client, settings,
                                    lambda: datetime(2026, 10, 18, 8, 1, tzinfo=UTC)))
        worker.start()
        worker.drain(60, threading.Event())

    def daemon_up(self, reply: dict[str, Any] = LIVE) -> Stub:
        self.stub = Stub(self.socket, (json.dumps(reply) + "\n").encode())
        return self.stub

    def config(self, *, enabled: bool = True, loans_kept: bool = True,
               write: bool = True) -> Path:
        text = settings_toml(self.path)
        if not loans_kept:
            text = text.replace('name = "loans"\n', 'name = "loans"\nbodies = false\n')
        text += f"\n[bodies]\nenabled = {'true' if enabled else 'false'}\n"
        if write:
            text += write_toml(self.socket, self.root / "profiles.toml")
        path = self.root / "trove.toml"
        path.write_text(text)
        return path

    def read(self, page: str, args: dict[str, Any] | None = None,
             **config: Any) -> types.CallToolResult:
        """`read_body` of `page` (and `args`) by a client over stdio, the clock at NOW."""
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "trove.server"],
            env=_env(self.config(**config)), cwd=self.root)

        async def run() -> types.CallToolResult:
            async with stdio_client(params) as (read, write_), \
                    ClientSession(read, write_) as session:
                await session.initialize()
                return await session.call_tool("read_body", {"page_id": page, **(args or {})})

        return asyncio.run(run())

    def tools(self, **config: Any) -> dict[str, types.Tool]:
        """The tools a client over stdio is offered, by name."""
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "trove.server"],
            env=_env(self.config(**config)), cwd=self.root)

        async def run() -> dict[str, types.Tool]:
            async with stdio_client(params) as (read, write_), \
                    ClientSession(read, write_) as session:
                await session.initialize()
                return {t.name: t for t in (await session.list_tools()).tools}

        return asyncio.run(run())

    def requests(self) -> list[dict]:
        return [] if self.stub is None else [json.loads(r) for r in self.stub.requests]

    def close(self) -> None:
        if self.stub is not None:
            self.stub.close()
        self.sync.close()


@pytest.fixture
def setup(short_dir: Path, fake: FakeNotion) -> Iterator[Setup]:
    s = Setup(short_dir, fake)
    yield s
    s.close()


def _kept_row(setup: Setup, page: str) -> sqlite3.Row:
    row = setup.sync.conn.execute("SELECT * FROM bodies WHERE page_id = ?", (page,)).fetchone()
    assert row is not None and row["markdown"] is not None
    return row


# -- fresh: from the database --------------------------------------------------


def test_a_fresh_body_is_answered_from_the_database_without_the_daemon(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    kept = _kept_row(setup, LOAN)
    setup.daemon_up()

    answer = _payload(setup.read(LOAN))

    assert answer["ok"] is True
    assert answer["markdown"] == "Kept text\n"
    assert answer["body_version"] == kept["body_version"]
    assert answer["lossless"] is True
    assert answer["source"] == "db"
    assert answer["body_synced_at"] == kept["synced_at"]
    assert "body_stale" not in answer
    assert answer["freshness"]["stale"] is False
    assert setup.requests() == []


def test_a_page_outside_databases_is_answered_from_the_database_too(setup: Setup) -> None:
    loose = setup.sync.put_loose(51, "Loose page")
    setup.keep((loose, [block("paragraph", "Loose text")]))
    setup.daemon_up()

    answer = _payload(setup.read(loose))

    assert (answer["source"], answer["markdown"]) == ("db", "Loose text\n")
    assert setup.requests() == []


def test_an_id_without_dashes_finds_the_kept_body(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.daemon_up()

    answer = _payload(setup.read(LOAN.replace("-", "").upper()))

    assert (answer["source"], answer["markdown"]) == ("db", "Kept text\n")
    assert setup.requests() == []


@pytest.mark.parametrize("spelled", ["{%s}", "urn:uuid:%s"])
def test_a_wrapped_id_finds_the_kept_body(setup: Setup, spelled: str) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))

    answer = _payload(setup.read(spelled % LOAN, write=False))

    assert answer["markdown"] == "Kept text\n"


@pytest.mark.parametrize("spelled", ["{%s}", "urn:uuid:%s"])
def test_a_wrapped_id_with_the_daemon_up_finds_the_kept_body(setup: Setup, spelled: str) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.daemon_up()

    answer = _payload(setup.read(spelled % LOAN))

    assert (answer["source"], answer["markdown"]) == ("db", "Kept text\n")
    assert setup.requests() == []


@pytest.mark.parametrize("spelled", ["{%s}", "urn:uuid:%s"])
def test_a_wrapped_id_read_live_reaches_the_daemon_as_a_page_id(
        setup: Setup, spelled: str) -> None:
    # The daemon takes only an id it may put in a request's path (`is_id`).
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.put("loans", 11, Name="Drill", edited="2026-10-18T07:59:00.000Z")
    setup.daemon_up()

    answer = _payload(setup.read(spelled % LOAN))

    assert (answer["source"], answer["markdown"]) == ("live", "live text\n")
    assert setup.requests() == [{"op": "read_body", "page_id": LOAN}]


def test_a_fresh_body_too_large_is_refused_from_the_database(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.conn.execute(
        "UPDATE bodies SET markdown = NULL, body_version = NULL, lossless = NULL, "
        "too_large = ? WHERE page_id = ?", (json.dumps({"blocks": 1001, "gets": 11}), LOAN))
    setup.daemon_up()

    text = _refusal(setup.read(LOAN))

    assert text.startswith("body_too_large: "), text
    assert setup.requests() == []


# -- behind or not kept: live ----------------------------------------------------


def test_a_page_edited_since_its_body_was_read_is_read_live(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.put("loans", 11, Name="Drill", edited="2026-10-18T07:59:00.000Z")
    setup.daemon_up()

    answer = _payload(setup.read(LOAN))

    assert (answer["source"], answer["markdown"]) == ("live", "live text\n")
    assert setup.requests() == [{"op": "read_body", "page_id": LOAN}]


@pytest.mark.parametrize("reason", ["edited", "same_minute", "refresh"])
def test_a_page_queued_to_be_read_anew_is_read_live(setup: Setup, reason: str) -> None:
    # The page's `last_edited_time` is the one read: the queue alone says the
    # copy is behind (a write through MCP, an edit in the minute of the read).
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at) VALUES (?, ?, ?)",
        (LOAN, reason, NOW))
    setup.daemon_up()

    assert _payload(setup.read(LOAN))["source"] == "live"


def test_a_body_made_by_another_version_of_render_is_read_live(setup: Setup) -> None:
    """Its version is the hash an earlier render made: a write against it would
    meet a version_conflict until the sync reads the body anew."""
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.conn.execute("UPDATE bodies SET render_rev = render_rev - 1 WHERE page_id = ?",
                            (LOAN,))
    setup.daemon_up()

    answer = _payload(setup.read(LOAN))

    assert (answer["source"], answer["markdown"]) == ("live", "live text\n")
    assert setup.requests() == [{"op": "read_body", "page_id": LOAN}]


@pytest.mark.parametrize("reason", ["first", "sweep", "render"])
def test_a_page_queued_only_to_be_checked_is_answered_from_the_database(
    setup: Setup, reason: str
) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at) VALUES (?, ?, ?)",
        (LOAN, reason, NOW))
    setup.daemon_up()

    assert _payload(setup.read(LOAN))["source"] == "db"
    assert setup.requests() == []


@pytest.mark.parametrize("reason", ["edited", "sweep"])
def test_a_body_held_while_a_page_above_is_in_the_trash_answers_its_copy_as_stale(
    setup: Setup, reason: str
) -> None:
    """Notion gives such a body empty, and the sync keeps the one before
    (`body_held.held`): read live, it would be the empty one."""
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at, last_error) VALUES (?, ?, ?, ?)",
        (LOAN, reason, NOW, body_held.held(LOAN)))
    setup.daemon_up()

    answer = _payload(setup.read(LOAN))

    assert (answer["source"], answer["markdown"]) == ("db", "Kept text\n")
    assert answer["body_stale"] is True and "in the trash" in answer["warning"], answer
    assert setup.requests() == []


def _hold(setup: Setup, page: str) -> None:
    setup.sync.conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at, last_error) VALUES (?, ?, ?, ?)",
        (page, "edited", NOW, body_held.held(page)))


def _held_under(setup: Setup, markdown: str | None) -> None:
    """The body of LOAN held while MEMBER, above it, is in the trash."""
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    if markdown is None:
        setup.sync.conn.execute(
            "UPDATE bodies SET markdown = NULL, body_version = NULL, lossless = NULL, "
            "too_large = ? WHERE page_id = ?",
            (json.dumps({"blocks": 20001, "gets": 201}), LOAN))
    setup.sync.conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at, last_error) VALUES (?, ?, ?, ?)",
        (LOAN, "edited", NOW, body_held.held(MEMBER)))
    setup.daemon_up({**LIVE, "markdown": ""})


@pytest.mark.parametrize(("markdown", "args"), [
    ("Kept text", {}),               # the copy answers, stale
    ("Kept text", {"with_ids": True}),  # refused: the copy holds no ids
    (None, {}),                      # refused: the copy has no text
])
def test_a_held_body_says_how_to_read_it_again_as_the_daemon_does(
    setup: Setup, markdown: str | None, args: dict[str, Any]
) -> None:
    """Held or still refused live, the body under a page in the trash comes back
    the same way: the advice of the daemon's refusal, word for word."""
    _held_under(setup, markdown)
    advice = body_held.restore(MEMBER)
    assert advice in str(CutByTrash(MEMBER))

    result = setup.read(LOAN, args)
    text = (_payload(result)["warning"] if markdown is not None and not args
            else _refusal(result))

    assert advice in text, text
    assert setup.requests() == []


def test_a_held_body_is_refused_with_ids_rather_than_read_empty(setup: Setup) -> None:
    """The copy holds no ids, and the live read gives the body empty."""
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    _hold(setup, LOAN)
    setup.daemon_up({**LIVE, "markdown": ""})

    text = _refusal(setup.read(LOAN, {"with_ids": True}))

    assert text.startswith("body_not_kept: ") and "in the trash" in text, text
    assert "read without with_ids" in text, text
    assert setup.requests() == []


@pytest.mark.parametrize("args", [{}, {"with_ids": True}])
def test_a_held_body_too_large_to_have_a_copy_is_refused_rather_than_read_empty(
    setup: Setup, args: dict[str, Any]
) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.conn.execute(
        "UPDATE bodies SET markdown = NULL, body_version = NULL, lossless = NULL, "
        "too_large = ? WHERE page_id = ?", (json.dumps({"blocks": 20001, "gets": 201}), LOAN))
    _hold(setup, LOAN)
    setup.daemon_up({**LIVE, "markdown": ""})

    text = _refusal(setup.read(LOAN, args))

    assert text.startswith("body_not_kept: ") and "in the trash" in text, text
    assert "read without with_ids" not in text, text
    assert setup.requests() == []


def test_with_ids_reads_a_page_with_a_current_copy_live(setup: Setup) -> None:
    """The copy holds no block ids."""
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.daemon_up()

    answer = _payload(setup.read(LOAN, {"with_ids": True}))

    assert (answer["source"], answer["markdown"]) == ("live", LIVE["markdown"]), answer
    (request,) = setup.requests()
    assert (request["op"], request["page_id"], request["with_ids"]) == ("read_body", LOAN, True)


def test_a_page_whose_body_was_never_read_is_read_live(setup: Setup) -> None:
    setup.daemon_up()

    answer = _payload(setup.read(LOAN))

    assert answer["source"] == "live"
    assert len(setup.requests()) == 1


def test_a_page_not_in_the_database_is_read_live(setup: Setup) -> None:
    setup.daemon_up()

    answer = _payload(setup.read(page_id(99)))

    assert answer["source"] == "live"
    assert setup.requests() == [{"op": "read_body", "page_id": page_id(99)}]


def test_a_page_gone_from_the_sync_is_read_live(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.gone("loans", [LOAN])
    setup.daemon_up()

    assert _payload(setup.read(LOAN))["source"] == "live"


def test_a_page_gone_from_the_sync_under_the_trash_is_the_daemons_body_not_kept(
    setup: Setup,
) -> None:
    # Gone from the sync before its body was held: the daemon reads it live, and
    # an empty body under a page in the trash is refused there, not answered.
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.gone("loans", [LOAN])
    setup.daemon_up({"ok": False, "code": "body_not_kept", "error": body_held.trashed(MEMBER)})

    text = _refusal(setup.read(LOAN))

    assert text.startswith("body_not_kept: ") and MEMBER in text, text
    assert setup.requests() == [{"op": "read_body", "page_id": LOAN}]


# Between the trash of the page or one above it and the next round of bodies: the
# copy is not held yet, and read anew (queued `edited`), and the daemon refuses
# the empty body Notion gives there.
_REFUSED = CutByTrash(MEMBER)
_TRASHED = {"ok": False, "code": _REFUSED.code, "error": str(_REFUSED)}


def _queued_anew(setup: Setup, markdown: str = "Kept text") -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    if not markdown:
        # Kept empty as the sync keeps an empty body read out of the trash.
        setup.sync.conn.execute(
            "UPDATE bodies SET markdown = '', body_version = ? WHERE page_id = ?",
            (render([]).version, LOAN))
    setup.sync.conn.execute(
        "INSERT INTO body_queue(page_id, reason, queued_at) VALUES (?, 'edited', ?) "
        "ON CONFLICT(page_id) DO UPDATE SET reason = 'edited'", (LOAN, NOW))
    setup.daemon_up(_TRASHED)


@pytest.mark.parametrize(("kept", "markdown"), [
    ("Kept text", "Kept text\n"),
    ("", ""),  # an empty copy is no whole body either: it says it may be behind
])
def test_a_body_refused_live_under_the_trash_answers_its_copy_as_stale(
    setup: Setup, kept: str, markdown: str
) -> None:
    """As once the sync holds it (`kept.held`): the copy, marked behind."""
    _queued_anew(setup, kept)

    answer = _payload(setup.read(LOAN))

    assert (answer["source"], answer["markdown"]) == ("db", markdown), answer
    assert answer["body_stale"] is True, answer
    warning = answer["warning"]
    assert "in the trash" in warning and f"restore {MEMBER}" in warning, answer
    assert "keeps no copy" not in warning, answer  # it answers the copy it keeps
    assert setup.requests() == [{"op": "read_body", "page_id": LOAN}]


def test_the_daemon_refuses_a_body_not_kept_for_the_trash_alone() -> None:
    """The server answers the copy for the daemon's `body_not_kept` (`_whole_body`):
    the daemon says it of a body read empty or in part under the trash, in one place."""
    sync = Path(__file__).resolve().parents[1] / "src" / "trove" / "sync"
    found = [(path.name, line) for path in sorted(sync.glob("*.py"))
             for line in path.read_text(encoding="utf-8").splitlines()
             if '"body_not_kept"' in line]
    assert [name for name, _ in found] == ["write_journal.py"], found
    said = CutByTrash(MEMBER)
    assert said.code == "body_not_kept" and body_held.trashed(MEMBER) in said.message


def test_a_body_refused_live_under_the_trash_is_refused_with_ids(setup: Setup) -> None:
    """The copy holds no ids."""
    _queued_anew(setup)

    text = _refusal(setup.read(LOAN, {"with_ids": True}))

    assert text.startswith("body_not_kept: ") and MEMBER in text, text


def test_a_body_refused_live_under_the_trash_with_no_text_kept_is_refused(
    setup: Setup,
) -> None:
    """A copy kept too large holds no text to answer."""
    _queued_anew(setup)
    setup.sync.conn.execute(
        "UPDATE bodies SET markdown = NULL, body_version = NULL, lossless = NULL, "
        "too_large = ? WHERE page_id = ?", (json.dumps({"blocks": 20001, "gets": 201}), LOAN))

    text = _refusal(setup.read(LOAN))

    assert text.startswith("body_not_kept: ") and MEMBER in text, text


def test_with_bodies_off_on_this_host_the_copy_is_not_read(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.daemon_up()

    assert _payload(setup.read(LOAN, enabled=False))["source"] == "live"


def test_a_collection_that_keeps_no_bodies_is_read_live(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]), (MEMBER, [block("paragraph", "M")]))
    setup.daemon_up()

    assert _payload(setup.read(LOAN, loans_kept=False))["source"] == "live"
    assert _payload(setup.read(MEMBER, loans_kept=False))["source"] == "db"


def test_a_collection_the_sync_has_fallen_behind_on_is_read_live(setup: Setup) -> None:
    # The page's `last_edited_time` in the file is as old as the sync's last
    # success: an edit in Notion since may not be in it.
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.fail("loans", db.utc_now(), "HTTP 500")
    setup.daemon_up()

    answer = _payload(setup.read(LOAN))

    assert answer["source"] == "live"
    assert len(setup.requests()) == 1


# -- the daemon down -----------------------------------------------------------


def test_with_the_daemon_down_a_copy_behind_is_answered_as_stale(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.put("loans", 11, Name="Drill", edited="2026-10-18T07:59:00.000Z")

    answer = _payload(setup.read(LOAN))

    assert (answer["source"], answer["markdown"]) == ("db", "Kept text\n")
    assert answer["body_stale"] is True
    assert "sync_down" in answer["warning"]
    assert answer["body_synced_at"] == _kept_row(setup, LOAN)["synced_at"]


def test_with_the_daemon_at_its_most_calls_a_copy_behind_is_answered_as_stale(
    setup: Setup,
) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.put("loans", 11, Name="Drill", edited="2026-10-18T07:59:00.000Z")
    setup.daemon_up({"ok": False, "code": "busy", "error": "busy: as many are under way"})

    answer = _payload(setup.read(LOAN))

    assert (answer["source"], answer["markdown"]) == ("db", "Kept text\n")
    assert answer["body_stale"] is True and "busy" in answer["warning"], answer
    assert len(setup.requests()) == 1


def test_a_collection_behind_with_the_daemon_down_answers_its_current_copy_as_stale(
    setup: Setup,
) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.fail("loans", db.utc_now(), "HTTP 500")

    answer = _payload(setup.read(LOAN))

    assert (answer["source"], answer["markdown"]) == ("db", "Kept text\n")
    assert answer["body_stale"] is True
    assert answer["freshness"]["stale"] is True


def test_with_the_daemon_down_a_copy_too_large_and_behind_is_no_answer(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.conn.execute(
        "UPDATE bodies SET markdown = NULL, body_version = NULL, lossless = NULL, "
        "too_large = ? WHERE page_id = ?", (json.dumps({"blocks": 1001, "gets": 11}), LOAN))
    setup.sync.put("loans", 11, Name="Drill", edited="2026-10-18T07:59:00.000Z")

    text = _refusal(setup.read(LOAN))

    assert text.startswith("sync_down: "), text


def test_with_the_daemon_down_and_no_copy_the_read_is_refused(setup: Setup) -> None:
    text = _refusal(setup.read(LOAN))

    assert text.startswith("sync_down: ") and "nothing was read" in text, text


def test_a_refusal_of_the_daemon_other_than_sync_down_is_not_covered_by_the_copy(
    setup: Setup,
) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.put("loans", 11, Name="Drill", edited="2026-10-18T07:59:00.000Z")
    setup.stub = Stub(setup.socket, b'{"ok": false, "code": "forbidden", "error": "no"}\n')

    assert _refusal(setup.read(LOAN)).startswith("forbidden: ")


# -- no daemon at all: the copy alone ------------------------------------------
# trove.toml has [bodies] and no [write]: there is no live read on this host.

EDITED_SINCE = "2026-10-18T07:59:00.000Z"


def test_without_write_the_tool_is_offered_where_bodies_are_kept(setup: Setup) -> None:
    kept = setup.tools(write=False)["read_body"]
    text = kept.description or ""

    assert "body_not_kept" in text and "no [write]" in text and "body_stale" in text
    assert kept.annotations is not None and kept.annotations.open_world_hint is False
    assert "read_body" not in setup.tools(write=False, enabled=False)
    assert "list_comments" not in setup.tools(write=False)


def test_without_write_a_fresh_copy_is_answered(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))

    answer = _payload(setup.read(LOAN, write=False))

    assert (answer["source"], answer["markdown"]) == ("db", "Kept text\n")
    assert "body_stale" not in answer


def test_without_write_a_copy_behind_its_page_is_answered_as_stale(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.put("loans", 11, Name="Drill", edited=EDITED_SINCE)

    answer = _payload(setup.read(LOAN, write=False))

    assert (answer["source"], answer["markdown"]) == ("db", "Kept text\n")
    assert answer["body_stale"] is True
    assert "no [write]" in answer["warning"]
    assert answer["body_synced_at"] == _kept_row(setup, LOAN)["synced_at"]


def test_without_write_a_copy_made_by_another_version_of_render_is_answered_as_stale(
    setup: Setup,
) -> None:
    """Its body_version is not the one a write meets, though Notion has not
    changed: the warning says so, not only that it may be behind."""
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.conn.execute("UPDATE bodies SET render_rev = render_rev - 1 WHERE page_id = ?",
                            (LOAN,))

    answer = _payload(setup.read(LOAN, write=False))

    assert (answer["source"], answer["markdown"]) == ("db", "Kept text\n")
    assert answer["body_stale"] is True
    assert "another version of Trove" in answer["warning"], answer["warning"]
    assert "no [write]" in answer["warning"]


def test_without_write_a_copy_in_a_collection_behind_is_answered_as_stale(
    setup: Setup,
) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.fail("loans", db.utc_now(), "HTTP 500")

    answer = _payload(setup.read(LOAN, write=False))

    assert answer["body_stale"] is True and answer["freshness"]["stale"] is True


def test_without_write_a_fresh_copy_too_large_is_refused_as_too_large(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.conn.execute(
        "UPDATE bodies SET markdown = NULL, body_version = NULL, lossless = NULL, "
        "too_large = ? WHERE page_id = ?", (json.dumps({"blocks": 1001, "gets": 11}), LOAN))

    assert _refusal(setup.read(LOAN, write=False)).startswith("body_too_large: ")


def test_without_write_a_copy_too_large_and_behind_is_refused_as_too_large(
    setup: Setup,
) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.conn.execute(
        "UPDATE bodies SET markdown = NULL, body_version = NULL, lossless = NULL, "
        "too_large = ? WHERE page_id = ?", (json.dumps({"blocks": 1001, "gets": 11}), LOAN))
    setup.sync.put("loans", 11, Name="Drill", edited=EDITED_SINCE)

    assert _refusal(setup.read(LOAN, write=False)).startswith("body_too_large: ")


@pytest.mark.parametrize(("page", "why"), [
    (LOAN, "not read the page's body yet"),
    (page_id(99), "not in Trove's database"),
    ("not-an-id", "not a page id"),
    # 32 characters that are not 32 hex digits: no id, not that of another page.
    ("+" + LOAN.replace("-", "")[1:], "not a page id"),
    ("_".join((LOAN.replace("-", "")[:15], LOAN.replace("-", "")[16:])), "not a page id"),
    ("0x" + LOAN.replace("-", "")[2:], "not a page id"),
    (" " + LOAN.replace("-", "")[2:] + " ", "not a page id"),
    ("\t" + LOAN.replace("-", "")[2:] + "\t", "not a page id"),
    ("\n" + LOAN.replace("-", "")[2:] + "\n", "not a page id"),
])
def test_without_write_a_page_whose_body_is_not_kept_is_refused(
    setup: Setup, page: str, why: str
) -> None:
    """Not read yet, not in the database, no page id: nothing to answer from."""
    text = _refusal(setup.read(page, write=False))

    assert text.startswith("body_not_kept: ") and why in text and "no [write]" in text, text


def test_without_write_a_page_out_of_its_window_is_refused(setup: Setup) -> None:
    """A row that left its collection's window goes from the file, body and all."""
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.conn.execute("DELETE FROM bodies WHERE page_id = ?", (LOAN,))
    setup.sync.conn.execute("DELETE FROM pages WHERE id = ?", (LOAN,))

    text = _refusal(setup.read(LOAN, write=False))

    assert text.startswith("body_not_kept: ") and "out of its collection's window" in text


def test_without_write_a_gone_page_is_refused(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.gone("loans", [LOAN])

    text = _refusal(setup.read(LOAN, write=False))

    assert text.startswith("body_not_kept: ") and "is gone" in text, text


def test_without_write_a_collection_that_keeps_no_bodies_is_refused(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))

    text = _refusal(setup.read(LOAN, write=False, loans_kept=False))

    assert text.startswith("body_not_kept: ") and "not kept for loans" in text, text


# -- in pieces -------------------------------------------------------------------


def _pieces(setup: Setup, page: str, max_chars: int) -> list[dict[str, Any]]:
    """Every piece of the body, each call going on from the one before."""
    out = [_payload(setup.read(page, {"max_chars": max_chars}))]
    while out[-1]["next_offset"] is not None:
        assert len(out) < 1000
        out.append(_payload(setup.read(page, {"offset": out[-1]["next_offset"],
                                              "max_chars": max_chars})))
    return out


def test_a_kept_body_of_two_thousand_blocks_is_read_in_pieces(setup: Setup) -> None:
    blocks = [block("paragraph", f"Paragraph {n}") for n in range(2100)]
    setup.keep((LOAN, blocks))
    whole = render(blocks)
    setup.daemon_up()

    pieces = _pieces(setup, LOAN, 4000)

    assert len(pieces) > 5
    assert "".join(p["markdown"] for p in pieces) == whole.markdown
    assert {p["body_version"] for p in pieces} == {whole.version}
    assert {p["total_chars"] for p in pieces} == {len(whole.markdown)}
    assert all(p["source"] == "db" for p in pieces)
    # Cut only at the end of a line, each piece within the bound.
    assert all(p["markdown"].endswith("\n") and len(p["markdown"]) <= 4000 for p in pieces)
    assert setup.requests() == []


def test_a_small_body_is_one_piece(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))

    answer = _payload(setup.read(LOAN))

    assert answer["markdown"] == "Kept text\n"
    assert (answer["next_offset"], answer["total_chars"]) == (None, len("Kept text\n"))


def test_a_line_longer_than_max_chars_comes_whole(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "a" * 300), block("paragraph", "short")]))

    first = _payload(setup.read(LOAN, {"max_chars": 100}))

    assert first["markdown"] == "a" * 300 + "\n"
    rest = _pieces(setup, LOAN, 100)
    assert "".join(p["markdown"] for p in rest) == "a" * 300 + "\n\nshort\n"


@pytest.mark.parametrize("args", [{"max_chars": 40001}, {"max_chars": 0}, {"offset": -1},
                                  {"offset": 1000}])
def test_a_piece_out_of_bounds_is_invalid_value(setup: Setup, args: dict) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))

    assert _refusal(setup.read(LOAN, args)).startswith("invalid_value: ")


def test_a_live_body_is_read_in_pieces_too(setup: Setup) -> None:
    text = "".join(f"line {n}\n" for n in range(3000))
    setup.daemon_up({**LIVE, "markdown": text})

    pieces = _pieces(setup, MEMBER, 5000)

    assert "".join(p["markdown"] for p in pieces) == text
    assert {p["body_version"] for p in pieces} == {"v-live"}
    assert all(p["source"] == "live" for p in pieces)
    # Each piece is a whole live read: no copy of it waits in the daemon.
    assert len(setup.requests()) == len(pieces)


def test_the_tool_says_to_start_again_when_the_version_moves(setup: Setup) -> None:
    described = setup.tools()["read_body"]

    assert "offset=0" in (described.description or "")
    assert {"offset", "max_chars"} <= set(described.input_schema["properties"])


# -- past one call's live read -----------------------------------------------------


TOO_LARGE = {"ok": False, "code": "body_too_large",
             "error": "body_too_large: the body takes more than 130 requests to read"}


def test_a_live_body_too_large_with_no_copy_says_to_keep_bodies(setup: Setup) -> None:
    setup.daemon_up(TOO_LARGE)

    text = _refusal(setup.read(MEMBER))

    assert text.startswith("body_too_large: ") and "[bodies]" in text, text


def test_a_copy_behind_answers_when_the_live_read_is_too_large(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.put("loans", 11, Name="Drill", edited="2026-10-18T07:59:00.000Z")
    setup.daemon_up(TOO_LARGE)

    answer = _payload(setup.read(LOAN))

    assert (answer["source"], answer["markdown"]) == ("db", "Kept text\n")
    assert answer["body_stale"] is True
    assert "body_too_large" in answer["warning"]


def test_a_body_the_sync_gave_up_on_is_not_told_to_turn_on_bodies(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))
    setup.sync.conn.execute(
        "UPDATE bodies SET markdown = NULL, body_version = NULL, lossless = NULL, "
        "too_large = ? WHERE page_id = ?", (json.dumps({"blocks": 20001, "gets": 201}), LOAN))
    setup.sync.put("loans", 11, Name="Drill", edited="2026-10-18T07:59:00.000Z")
    setup.daemon_up(TOO_LARGE)

    text = _refusal(setup.read(LOAN))

    assert text.startswith("body_too_large: ") and "20001 blocks" in text, text
    assert "[bodies]" not in text


def test_a_line_counts_with_its_line_break(setup: Setup) -> None:
    """A line of max_chars characters and its line break pass max_chars: it
    comes whole, alone."""
    setup.keep((LOAN, [block("paragraph", "a" * 100), block("paragraph", "b")]))

    first = _payload(setup.read(LOAN, {"max_chars": 100}))

    assert first["markdown"] == "a" * 100 + "\n" and first["next_offset"] == 101
    assert "with its line break" in (setup.tools()["read_body"].description or "")


def test_an_offset_at_the_end_is_an_empty_last_piece(setup: Setup) -> None:
    setup.keep((LOAN, [block("paragraph", "Kept text")]))

    answer = _payload(setup.read(LOAN, {"offset": len("Kept text\n")}))

    assert (answer["markdown"], answer["next_offset"]) == ("", None)


def test_a_refusal_of_read_body_repeats_only_the_head_of_a_long_page_id(setup: Setup) -> None:
    from trove.server import ECHO_MAX

    text = _refusal(setup.read("N" * 200_000, write=False))

    assert text.startswith("body_not_kept")
    assert "N" * ECHO_MAX in text
    assert "N" * (ECHO_MAX + 1) not in text


@pytest.mark.parametrize("text", ["{" + LOAN, LOAN + "}"])
def test_an_id_with_a_lone_brace_names_no_page(setup: Setup, text: str) -> None:
    """Without [write] it is no page id; with it the text goes to the daemon as it
    was sent, which refuses what is no id, and the kept body is not answered."""
    setup.keep((LOAN, [block("paragraph", "Kept text")]))

    refused = _refusal(setup.read(text, write=False))
    assert refused.startswith("body_not_kept: ") and "not a page id" in refused, refused

    setup.daemon_up()
    setup.read(text)
    assert setup.requests() == [{"op": "read_body", "page_id": text}]
