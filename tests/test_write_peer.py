"""Who connected to the write socket: the daemon asks the kernel for the uid of
the account on the other end of each connection, before it reads the request,
and the journal keeps it beside the `caller` the client names (`peer_uid`).
No field of the request says who connected."""

from __future__ import annotations

import os
import socket
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_notion import FakeNotion
from test_write_daemon import MAIN, P1, Daemon

from trove import db
from trove.catalog import Catalog
from trove.errors import ConfigInvalid
from trove.settings import Host, Settings, SyncSettings, WriteSettings
from trove.sync import runner, write_socket
from trove.sync.write_socket import WriteServer


def _update(daemon: Daemon, profile: str = "editor") -> dict:
    return daemon.call(profile=profile, page_id=P1, expected_version=daemon.version(P1),
                       properties={"Done": True})


def _with_peer(daemon: Daemon, peer: write_socket.Peer) -> None:
    """The daemon's socket served again, its peer told by `peer`."""
    daemon.server.close()
    daemon.server = WriteServer(daemon.socket_path, daemon.service, peer=peer)
    daemon.server.start()


def test_a_write_journals_the_uid_of_the_account_that_connected(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = _update(daemon)

    assert answer["ok"] is True, answer
    (row,) = daemon.writes()
    assert row["peer_uid"] == os.getuid()
    assert row["caller"] == "test-caller"


def test_a_request_cannot_say_who_connected(daemon: Daemon, fake: FakeNotion) -> None:
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True}, peer_uid=0)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    (row,) = daemon.writes()
    assert row["peer_uid"] == os.getuid()


def test_a_refusal_in_the_daemon_journals_the_uid_too(daemon: Daemon, fake: FakeNotion) -> None:
    answer = _update(daemon, profile="ghost")

    assert answer["code"] == "config_invalid", answer
    (row,) = daemon.writes()
    assert (row["state"], row["peer_uid"]) == ("refused", os.getuid())
    assert fake.patches() == []


def test_the_uid_comes_from_the_peer_the_server_was_given(
    daemon: Daemon, fake: FakeNotion
) -> None:
    told: list[socket.socket] = []

    def peer(sock: socket.socket) -> int | None:
        told.append(sock)
        return 4242 if len(told) == 1 else None

    _with_peer(daemon, peer)
    assert _update(daemon)["ok"] is True
    assert _update(daemon)["ok"] is True

    assert [r["peer_uid"] for r in daemon.writes()] == [4242, None]
    assert all(s.family == socket.AF_UNIX for s in told)


@pytest.fixture
def no_peer_credentials(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A platform whose sockets tell neither LOCAL_PEERCRED nor SO_PEERCRED."""
    monkeypatch.delattr(socket, "LOCAL_PEERCRED", raising=False)
    monkeypatch.delattr(socket, "SO_PEERCRED", raising=False)
    yield


def test_a_platform_that_cannot_tell_the_peer_takes_no_writes(
    short_dir: Path, no_peer_credentials: None
) -> None:
    path = short_dir / "w.sock"
    with pytest.raises(ConfigInvalid, match="cannot tell which account connected"):
        WriteServer(path, object())
    assert not path.exists()


def test_the_daemon_with_write_does_not_start_where_the_peer_cannot_be_told(
    short_dir: Path, no_peer_credentials: None, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str]
) -> None:
    settings = Settings(
        sync=SyncSettings(),
        host=Host(name="example-host", role="replica", db_path=short_dir / "t.db",
                  incremental_interval_s=30, integration="Trove test"),
        sources=(MAIN,),
        write=WriteSettings(socket=short_dir / "w.sock", profiles=short_dir / "p.toml"),
    )
    monkeypatch.setattr(runner, "find_config", lambda: short_dir / "trove.toml")
    monkeypatch.setattr(runner, "load_settings", lambda _path: settings)
    monkeypatch.setattr(runner, "token", lambda _host: "not-a-real-token")

    def went_on(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the daemon went on past its settings")

    monkeypatch.setattr(runner, "NotionClient", went_on)

    with pytest.raises(SystemExit) as stopped:
        runner.main()

    assert stopped.value.code == 2
    assert "cannot tell which account connected" in capsys.readouterr().err
    assert not (short_dir / "t.db").exists()


# -- the journal's column, schema 11 ---------------------------------------------


def test_a_file_of_schema_10_gets_peer_uid_null_in_its_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "t.db"
    with monkeypatch.context() as m:
        m.setattr(db, "SCHEMA_VERSION", 10)
        old = db.open_writer(path)
    old.execute("INSERT INTO writes(id, created_at, op, state) VALUES (1, '2026-12-01', "
                "'update_page', 'done')")
    old.commit()
    old.close()

    for _ in range(2):  # a migration run again leaves the file as it was
        conn = db.open_writer(path)
        assert db.migrate(conn) == 11
        rows = [tuple(r) for r in conn.execute("SELECT id, peer_uid FROM writes")]
        columns = [r[1] for r in conn.execute("PRAGMA table_info(writes)")]
        conn.close()
        assert rows == [(1, None)]
        assert columns.count("peer_uid") == 1


def test_a_reader_of_schema_10_reads_a_file_of_schema_11(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "t.db"
    db.open_writer(path).close()
    monkeypatch.setattr(db, "SCHEMA_VERSION", 10)
    settings = Settings(
        sync=SyncSettings(),
        host=Host(name="example-host", role="replica", db_path=path,
                  incremental_interval_s=30, integration="Trove test"),
        sources=(MAIN,),
    )

    answer = Catalog(settings, now=lambda: datetime.now(UTC)).answer()
    assert answer.writes(None, None, None, 10) == []


def test_writes_shows_the_uid_that_connected(daemon: Daemon, fake: FakeNotion) -> None:
    _update(daemon)
    settings = Settings(sync=SyncSettings(), host=daemon.settings.host,
                        sources=daemon.settings.sources)

    (row,) = Catalog(settings, now=lambda: datetime.now(UTC)).answer().writes(None, None, None, 10)
    assert row["peer_uid"] == os.getuid()
