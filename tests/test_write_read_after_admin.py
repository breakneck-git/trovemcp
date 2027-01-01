"""The schema a write of a collection reads once it has landed: a pause Notion asks for that
would end past the caller's wait for its answer is not waited out (`test_write_read_after`, of
pages). The write is done, and its answer says so in time; the schema is left to the next pass.

Every id and name is invented.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from daemon import Daemon
from fake_notion import FakeNotion
from test_create_database import ADMIN, make
from test_write_admin import PROFILES_4, stored_hash
from test_write_outside import outside_daemon  # noqa: F401 - a fixture
from test_write_read_after import PAUSES, limited

from trove.write_protocol import ANSWER_TIMEOUT_S


@pytest.fixture(name="d")
def admins(daemon: Daemon) -> Daemon:
    daemon.profiles_path.write_text(PROFILES_4 + ADMIN)
    return daemon


def _update(d: Daemon) -> Callable[[], dict]:
    held = stored_hash(d)
    return lambda: d.call(op="update_schema", profile="owner", collection="example_db",
                          expected_schema_hash=held,
                          changes=[{"op": "set_title", "title": "New"}])


def _create(d: Daemon) -> Callable[[], dict]:
    return lambda: make(d, "star_admin")


def _restore(d: Daemon) -> Callable[[], dict]:
    gone = d.call(op="trash_database", profile="owner", collection="example_db")
    assert gone["ok"] is True, gone
    return lambda: d.call(op="restore_database", profile="owner", collection="example_db")


# By the write: the call, and the method of its request.
WRITES: dict[str, tuple[Callable[[Daemon], Callable[[], dict]], str]] = {
    "update_schema": (_update, "PATCH"),
    "create_database": (_create, "POST"),
    "restore_database": (_restore, "PATCH"),
}


@PAUSES
@pytest.mark.parametrize("by", WRITES)
def test_the_schema_is_waited_for_only_while_the_caller_waits(
        d: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, by: str, pause: int,
        read: bool) -> None:
    prepared, method = WRITES[by]
    write = prepared(d)
    clock = limited(monkeypatch, d, fake, method, pause, 1, path="^/v1/data_sources/")
    began = clock.now

    answer = write()

    assert answer["ok"] is True, answer
    assert (clock.now - began >= pause) is read
    assert clock.now - began < ANSWER_TIMEOUT_S
    if by != "restore_database":  # whose answer does not say it
        assert answer["db_fresh"] is read
    assert d.writes()[-1]["state"] == "done"
