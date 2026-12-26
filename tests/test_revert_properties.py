"""The row of a write of a page marks each property as the write left it (`fields`), for its
revert; the journal as answered does not show it.

Notion is the fake on 127.0.0.1; every id and value is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from daemon import P1, Daemon

from trove.catalog import Catalog


def _update(daemon: Daemon, **values: Any) -> int:
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties=values)
    assert done["ok"] is True, done
    return int(done["write_id"])


def _created(daemon: Daemon) -> tuple[str, int]:
    done = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                       properties={"Name": "Made"})
    assert done["ok"] is True, done
    return done["id"], done["write_id"]


def _trashed(daemon: Daemon) -> tuple[str, int]:
    done = daemon.call(op="trash_page", profile="wide", page_id=P1,
                       expected_version=daemon.version(P1))
    assert done["ok"] is True, done
    return P1, done["write_id"]


def _restored(daemon: Daemon) -> tuple[str, int]:
    _trashed(daemon)
    done = daemon.call(op="restore_page", profile="wide", page_id=P1)
    assert done["ok"] is True, done
    return P1, done["write_id"]


def _brought_back(daemon: Daemon) -> tuple[str, int]:
    """The revert of a trash_page, itself a write that has a revert."""
    _pid, write = _trashed(daemon)
    done = daemon.revert(write, profile="wide")
    assert done["ok"] is True, done
    return P1, done["write_id"]


@pytest.mark.parametrize("made", [lambda d: (P1, _update(d, Amount=5)), _created, _trashed,
                                  _restored, _brought_back])
def test_the_journal_as_answered_does_not_show_what_tells_the_properties(
    daemon: Daemon, made: Callable[[Daemon], tuple[str, int]]
) -> None:
    _pid, write = made(daemon)
    (kept,) = [json.loads(r["after_json"]) for r in daemon.writes() if r["id"] == write]
    # Every property a write can change, and no other: not Total, a formula, nor Sum.
    assert set(kept["fields"]) == {"enam", "eamt", "edue", "edon", "eown", "ests", "etag",
                                   "enot", "efil", "eurl", "ewho"}
    assert {len(mark) for mark in kept["fields"].values()} == {16}

    catalog = Catalog(daemon.settings, now=lambda: datetime.now(UTC))
    (row,) = catalog.answer().writes(None, None, None, 1, row_id=write)

    assert row["after"] == {k: v for k, v in kept.items() if k != "fields"}
