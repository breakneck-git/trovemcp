"""Who connected to the write socket: the daemon asks the kernel for the uid of
the account on the other end of each connection, before it reads the request,
and the journal keeps it beside the `caller` the client names (`peer_uid`).
No field of the request says who connected."""

from __future__ import annotations

import os
import socket
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from daemon import MAIN, P1, Daemon
from db_fixtures import host_settings
from fake_notion import FakeNotion

from trove import db
from trove.catalog import Catalog
from trove.errors import ConfigInvalid
from trove.settings import Settings, SyncSettings, WriteSettings
from trove.sync import runner, write_socket
from trove.sync.write_socket import WriteServer
from trove.write_base import CALLER_MAX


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
    # Neither owns the profile file: both are refused, each row with its uid.
    assert _update(daemon)["code"] == "forbidden"
    assert _update(daemon)["code"] == "forbidden"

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
    settings = host_settings(
        MAIN,
        path=short_dir / "t.db",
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


# -- what the request says of itself, read once ----------------------------------


@pytest.mark.parametrize("caller", ["c" * 5000, ["c" * 5000], {"name": 7}],
                         ids=["long", "long_list", "dict"])
def test_a_caller_that_is_long_or_no_text_is_journaled_cut_and_the_write_goes_on(
    daemon: Daemon, fake: FakeNotion, caller: object
) -> None:
    answer = daemon.call(caller=caller, profile="editor", page_id=P1,
                         expected_version=daemon.version(P1), properties={"Done": True})

    assert answer["ok"] is True, answer
    (row,) = daemon.writes()
    assert isinstance(row["caller"], str)
    assert len(row["caller"]) <= CALLER_MAX
    if isinstance(caller, str):
        assert row["caller"].startswith("c" * (CALLER_MAX // 2))
    if len(str(caller)) > CALLER_MAX:
        assert row["caller"].endswith(f"… (cut: {len(str(caller))} characters in all)")
    else:
        assert row["caller"] == str(caller)


def test_a_dry_run_and_a_refusal_journal_the_caller_cut_too(
    daemon: Daemon, fake: FakeNotion
) -> None:
    long = "c" * 5000
    dry = daemon.call(caller=long, profile="editor", page_id=P1,
                      expected_version=daemon.version(P1), properties={"Done": True},
                      dry_run=True)
    refused = daemon.call(caller=long, profile="ghost", page_id=P1, properties={"Done": True})

    assert dry["ok"] is True and refused["code"] == "config_invalid", (dry, refused)
    rows = daemon.writes()
    assert [len(r["caller"]) for r in rows] == [CALLER_MAX] * 2
    assert all(r["peer_uid"] == os.getuid() for r in rows)


@pytest.mark.parametrize("page_id", ["no-such-page", 12, ["x"]])
def test_a_page_id_that_is_no_id_is_refused_and_journaled_without_a_target(
    daemon: Daemon, fake: FakeNotion, page_id: object
) -> None:
    answer = daemon.call(profile="editor", page_id=page_id, properties={"Done": True})

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    (row,) = daemon.writes()
    assert (row["state"], row["reason"], row["target_id"], row["peer_uid"]) == (
        "refused", "invalid_value", None, os.getuid())


def test_a_page_id_spelled_otherwise_is_journaled_as_the_api_spells_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = daemon.call(profile="editor", page_id="{" + P1.replace("-", "").upper() + "}",
                         expected_version=daemon.version(P1), properties={"Done": True})

    assert answer["ok"] is True, answer
    (row,) = daemon.writes()
    assert row["target_id"] == P1


def test_a_request_wrong_every_way_is_refused_forbidden_then_config_invalid_then_busy(
    daemon: Daemon, fake: FakeNotion
) -> None:
    wrong = {"profile": "ghost", "page_id": "no-such-page", "nonsense": 1,
             "caller": ["c" * 5000]}
    turn = daemon.client.write_turn
    daemon.service._write_wait_s = 0.05
    assert turn.acquire(timeout=1, holder="a test")
    try:
        owner_in_line = daemon.call(**wrong)
        busy = daemon.call(**{**wrong, "profile": "editor"})
    finally:
        turn.release()
    owner = daemon.call(**wrong)
    unknown_key = daemon.call(**{**wrong, "profile": "editor"})
    _with_peer(daemon, lambda _sock: 4242)
    stranger = daemon.call(**wrong)

    assert [a["code"] for a in (owner_in_line, busy, owner, unknown_key, stranger)] == [
        "config_invalid", "busy", "config_invalid", "invalid_value", "forbidden"]
    assert "nonsense" in unknown_key["error"]
    rows = daemon.writes()
    assert [(r["state"], r["reason"], r["target_id"]) for r in rows] == [
        ("refused", code, None)
        for code in ("config_invalid", "busy", "config_invalid", "invalid_value", "forbidden")]
    assert [r["peer_uid"] for r in rows] == [os.getuid()] * 4 + [4242]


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
        assert db.migrate(conn) == db.SCHEMA_VERSION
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
    settings = host_settings(MAIN, path=path)

    answer = Catalog(settings, now=lambda: datetime.now(UTC)).answer()
    assert answer.writes(None, None, None, 10) == []


def test_writes_finds_a_long_caller_by_the_whole_name(daemon: Daemon, fake: FakeNotion) -> None:
    long = "c" * 5000
    daemon.call(caller=long, profile="editor", page_id=P1,
                expected_version=daemon.version(P1), properties={"Done": True})
    daemon.call(caller="c" * 4999, profile="ghost", page_id=P1, properties={"Done": True})
    settings = Settings(sync=SyncSettings(), host=daemon.settings.host,
                        sources=daemon.settings.sources)
    answer = Catalog(settings, now=lambda: datetime.now(UTC)).answer()

    (row,) = answer.writes(None, None, long, 10)
    assert row["id"] == daemon.writes()[0]["id"]


def test_writes_shows_the_uid_that_connected(daemon: Daemon, fake: FakeNotion) -> None:
    _update(daemon)
    settings = Settings(sync=SyncSettings(), host=daemon.settings.host,
                        sources=daemon.settings.sources)

    (row,) = Catalog(settings, now=lambda: datetime.now(UTC)).answer().writes(None, None, None, 10)
    assert row["peer_uid"] == os.getuid()


# -- what the kernel answers, read ------------------------------------------------


class _Conn:
    """A connection whose kernel answers `getsockopt` with `answer` (bytes, or an
    OSError to raise), and only at the level and option asked for."""

    def __init__(self, level: int, option: int, answer: bytes | OSError) -> None:
        self._asked = (level, option)
        self._answer = answer

    def getsockopt(self, level: int, option: int, size: int) -> bytes:
        assert (level, option) == self._asked
        if isinstance(self._answer, OSError):
            raise self._answer
        return self._answer[:size]


def _xucred(version: int, uid: int) -> bytes:
    return write_socket._XUCRED.pack(version, uid, 1, *([20] * 16))


@pytest.fixture
def xucred_only(monkeypatch: pytest.MonkeyPatch) -> int:
    """A kernel that tells the peer by LOCAL_PEERCRED, as macOS does."""
    monkeypatch.setattr(socket, "LOCAL_PEERCRED", 1, raising=False)
    monkeypatch.delattr(socket, "SO_PEERCRED", raising=False)
    return 1


def _so_peercred_only(monkeypatch: pytest.MonkeyPatch, platform: str) -> int:
    """A system of that `sys.platform` whose sockets name SO_PEERCRED alone."""
    monkeypatch.delattr(socket, "LOCAL_PEERCRED", raising=False)
    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)
    monkeypatch.setattr(sys, "platform", platform)
    return 17


def _peer_uid(conn: _Conn, short_dir: Path) -> int | None:
    return write_socket.kernel_peer(short_dir / "w.sock")(conn)  # type: ignore[arg-type]


@pytest.mark.parametrize(("answer", "uid"), [
    (_xucred(write_socket._XUCRED_VERSION, 4242), 4242),
    (_xucred(write_socket._XUCRED_VERSION + 1, 4242), None),  # a layout this code does not know
    (_xucred(write_socket._XUCRED_VERSION, 4242)[:6], None),  # cut short
    (OSError(22, "Invalid argument"), None),
], ids=["read", "other_version", "short", "oserror"])
def test_xucred_gives_the_uid_the_kernel_wrote_and_none_when_it_does_not_say(
    short_dir: Path, xucred_only: int, answer: bytes | OSError, uid: int | None
) -> None:
    assert _peer_uid(_Conn(write_socket._SOL_LOCAL, xucred_only, answer), short_dir) == uid


_UCRED_READ = write_socket._UCRED.pack(31337, 4242, 20)


@pytest.mark.parametrize(("platform", "answer", "uid"), [
    ("linux", _UCRED_READ, 4242),
    ("android", _UCRED_READ, 4242),
    ("linux", _UCRED_READ[:8], None),  # cut short
    ("linux", OSError(22, "Invalid argument"), None),
], ids=["linux", "android", "short", "oserror"])
def test_ucred_gives_the_uid_the_kernel_wrote_and_none_when_it_does_not_say(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch,
    platform: str, answer: bytes | OSError, uid: int | None
) -> None:
    option = _so_peercred_only(monkeypatch, platform)
    assert _peer_uid(_Conn(socket.SOL_SOCKET, option, answer), short_dir) == uid


def test_writes_are_refused_where_so_peercred_is_not_read(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenBSD names the option too, and answers it with the fields in another order."""
    _so_peercred_only(monkeypatch, "openbsd7")

    with pytest.raises(ConfigInvalid, match="cannot tell which account connected"):
        write_socket.kernel_peer(short_dir / "w.sock")
