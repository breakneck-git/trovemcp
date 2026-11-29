"""Synthetic fixtures: the sync database the server reads.

Every id, name and tag here is invented. Nothing in this directory comes from a
real Notion workspace, and nothing should ever be copied into it from one.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from db_fixtures import SyncDb, build, settings_toml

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
def server_config(db_file: Path, tmp_path: Path) -> Path:
    """trove.toml of the server over `db_file`: host `example-host`, the five synthetic
    sources, the briefing above."""
    path = tmp_path / "server.toml"
    path.write_text(settings_toml(db_file) + SCENARIOS)
    return path
