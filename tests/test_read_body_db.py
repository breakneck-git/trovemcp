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
from db_fixtures import NOW, SyncDb, page_id, settings_for, settings_toml
from fake_notion import FakeNotion
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from test_body import block
from test_server_write import Stub, _env
from test_write_daemon import short_dir  # noqa: F401 - fixture

from trove import db
from trove.notion import NotionClient
from trove.settings import BodySettings
from trove.sync import bodies

LIVE = {"ok": True, "markdown": "live text\n", "body_version": "v-live", "lossless": True}
EDITED = "2026-10-17T10:00:00.000Z"
LOAN = page_id(11)
MEMBER = page_id(1)


@pytest.fixture
def fake() -> Iterator[FakeNotion]:
    with FakeNotion() as fake:
        yield fake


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
        client = NotionClient("synthetic-token-0000", version="2026-03-11",
                              base_url=self.fake.base_url, sleep=lambda s: None)
        worker = bodies.Worker(self.sync.conn, client, settings,
                               lambda: datetime(2026, 10, 18, 8, 1, tzinfo=UTC))
        worker.start()
        worker.drain(60, threading.Event())

    def daemon_up(self) -> Stub:
        self.stub = Stub(self.socket, (json.dumps(LIVE) + "\n").encode())
        return self.stub

    def config(self, *, enabled: bool = True, loans_kept: bool = True,
               write: bool = True) -> Path:
        text = settings_toml(self.path)
        if not loans_kept:
            text = text.replace('name = "loans"\n', 'name = "loans"\nbodies = false\n')
        text += f"\n[bodies]\nenabled = {'true' if enabled else 'false'}\n"
        if write:
            text += (f"\n[write]\nsocket = {json.dumps(str(self.socket))}\n"
                     f"profiles = {json.dumps(str(self.root / 'profiles.toml'))}\n")
        path = self.root / "trove.toml"
        path.write_text(text)
        return path

    def read(self, page: str, **config: Any) -> types.CallToolResult:
        """`read_body` of `page` by a client over stdio, the clock at NOW."""
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "trove.server"],
            env=_env(self.config(**config)), cwd=self.root)

        async def run() -> types.CallToolResult:
            async with stdio_client(params) as (read, write_), \
                    ClientSession(read, write_) as session:
                await session.initialize()
                return await session.call_tool("read_body", {"page_id": page})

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
def setup(short_dir: Path, fake: FakeNotion) -> Iterator[Setup]:  # noqa: F811
    s = Setup(short_dir, fake)
    yield s
    s.close()


def _payload(result: types.CallToolResult) -> dict[str, Any]:
    assert not result.is_error, result.content[0].text
    return json.loads(result.content[0].text)


def _refusal(result: types.CallToolResult) -> str:
    assert result.is_error, result.content[0].text
    return result.content[0].text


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
    assert "comments" not in setup.tools(write=False)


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
