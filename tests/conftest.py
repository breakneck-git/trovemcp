"""Synthetic fixtures: the sync database the server reads, and the write daemon over
a fake Notion.

Every id, name and tag here is invented. Nothing in this directory comes from a
real Notion workspace, and nothing should ever be copied into it from one.

A module that needs another `fake` or `daemon` defines its own. One that lends its
version to a second module names the function apart from the fixture
(`@pytest.fixture(name=...)`), so the import is never shadowed by a parameter.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
from daemon import (
    DS_MAIN,
    DS_OTHER,
    DS_PEOPLE,
    EDITED,
    O21,
    P1,
    T11,
    Daemon,
    _p,
    main_page,
    main_schema,
    people_schema,
    person_page,
    text,
)
from db_fixtures import NOW_DT, SyncDb, build, settings_for, settings_toml
from fake_notion import FakeNotion

from trove import db
from trove.catalog import Catalog

# What the server answers with beyond [[sources]]: field names are those of
# `db_fixtures.SCHEMAS`.
SCENARIOS = """
[dossier]
projects_collection = "members"

[briefing]
today_token = "$today"

[[briefing.sections]]
title = "due back"
collection = "loans"
state = "active"
fields = ["Name", "Due"]
sort = "Due"
limit = 10
where = { Due = { before = "$today" } }

[[briefing.sections]]
title = "loans per member"
collection = "loans"
state = "active"
group_by = "Member"
"""


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """A test marked `host` runs only when asked for with `-m host`: a full run and CI
    never reach the live database."""
    if "host" in (config.getoption("-m") or ""):
        return
    skip = pytest.mark.skip(reason="host test: run it with -m host (see the test's docstring)")
    for item in items:
        if item.get_closest_marker("host"):
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _closed_connections(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every sqlite connection opened in this process while a test runs - by the
    test, the product or a Catalog that holds its own - is closed when it ends.
    One made in another thread with that check on is that thread's to close."""
    made: list[sqlite3.Connection] = []
    connect = sqlite3.connect

    def noting(*args: Any, **kwargs: Any) -> Any:
        conn = connect(*args, **kwargs)
        made.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", noting)
    yield
    for conn in made:
        with suppress(sqlite3.ProgrammingError):
            conn.close()


@pytest.fixture
def short_dir() -> Iterator[Path]:
    """A directory with a short path: a unix socket path is at most 104 bytes on
    macOS, and pytest's tmp_path there is longer than that."""
    path = Path(tempfile.mkdtemp(prefix="tw", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def fake() -> Iterator[FakeNotion]:
    with FakeNotion() as fake:
        fake.add_source(DS_MAIN, {"title": [], "properties": main_schema()})
        fake.add_source(DS_PEOPLE, {"title": [], "properties": people_schema()})
        fake.add_source(DS_OTHER, {"title": [], "properties": {
            "Name": _p("onam", "Name", "title")}})
        fake.link_dual(DS_MAIN, "eown", DS_PEOPLE, "xbck")
        fake.put_page(DS_MAIN, main_page(1, link=[T11]))
        fake.put_page(DS_MAIN, main_page(2, notes=text("loud", bold=True)))
        fake.put_page(DS_PEOPLE, person_page(11, [P1]))
        fake.put_page(DS_PEOPLE, person_page(12, []))
        fake.put_page(DS_OTHER, {
            "id": O21, "last_edited_time": EDITED,
            "properties": {"Name": {"id": "onam", "type": "title", "title": text("Other")}},
        })
        yield fake


@pytest.fixture
def daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    d = Daemon(short_dir, fake)
    yield d
    d.close()


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    """A writer of the database a sync test fills."""
    conn = db.open_writer(tmp_path / "trove.db")
    yield conn
    conn.close()


@pytest.fixture
def sync_db(tmp_path: Path) -> Iterator[SyncDb]:
    """The synthetic sync database of `db_fixtures.build`, its writer left open."""
    folder = tmp_path / "sync"
    folder.mkdir()
    sync = build(folder / "trove.db")
    yield sync
    sync.close()


@pytest.fixture
def db_file(sync_db: SyncDb) -> Path:
    return sync_db.path


@pytest.fixture
def sync(sync_db: SyncDb) -> SyncDb:
    return sync_db


@pytest.fixture
def cat(sync_db: SyncDb) -> Catalog:
    return Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)


@pytest.fixture
def out(tmp_path: Path) -> Path:
    """The folder an export is written to."""
    folder = tmp_path / "export"
    folder.mkdir()
    return folder


@pytest.fixture
def server_config(db_file: Path, tmp_path: Path) -> Path:
    """trove.toml of the server over `db_file`: host `example-host`, the five synthetic
    sources, the briefing above."""
    path = tmp_path / "server.toml"
    path.write_text(settings_toml(db_file) + SCENARIOS)
    return path
