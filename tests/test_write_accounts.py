"""Which account may write with which profile: the daemon decides by the uid the
kernel gives for each connection, never by a field of the request.

`[write.accounts]` in `trove.toml` names, for each account of the system, the
profiles it writes with (`["*"]` all of them, `[]` none). Without the table only
the owner of the profile file writes. Anyone else is refused `forbidden`, with
a row in the journal and no request to Notion. Reads through the socket are
not checked.

The accounts here are the one running the tests and `root`, which every unix
system has; a uid no account holds stands for a stranger.
"""

from __future__ import annotations

import os
import pwd
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from daemon import P1, PROFILES, Daemon
from db_fixtures import host_settings
from fake_notion import FakeNotion
from test_write_create import age, create
from test_write_peer import _update, _with_peer

from trove import profiles
from trove import settings as trove_settings
from trove.errors import ConfigInvalid
from trove.profiles import ProfileStore
from trove.settings import Settings, WriteSettings
from trove.sync import accounts, runner

ME = pwd.getpwuid(os.getuid()).pw_name


def _stranger() -> int:
    """A uid no account of this system holds."""
    uid = 4242
    while True:
        try:
            pwd.getpwuid(uid)
        except KeyError:
            return uid
        uid += 1


STRANGER = _stranger()


def _accounts(table: dict[str, tuple[str, ...]] | None) -> accounts.Accounts:
    return accounts.resolve(table, "trove.toml")


@pytest.fixture
def with_table(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    """A daemon whose `[write.accounts]` gives this account `editor` and root none."""
    d = Daemon(short_dir, fake, accounts=_accounts({ME: ("editor",), "root": ()}))
    yield d
    d.close()


def _row(daemon: Daemon) -> dict:
    return daemon.writes()[-1]


def _forbidden(answer: dict) -> str:
    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    return answer["error"]


# -- without [write.accounts]: the owner of the profile file -----------------------


def test_without_accounts_another_account_is_forbidden_and_nothing_is_asked_of_notion(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _with_peer(daemon, lambda _sock: STRANGER)
    version = daemon.version(P1)
    daemon.mark = len(fake.requests)

    error = _forbidden(daemon.call(profile="editor", page_id=P1, expected_version=version,
                                   properties={"Done": True}))

    assert f"uid {STRANGER}" in error and "'editor'" in error
    assert f"only the owner of the profile file (uid {os.getuid()}) writes" in error
    assert "name this account in [write.accounts]" in error
    assert daemon.since_mark() == []
    row = _row(daemon)
    assert (row["state"], row["reason"], row["peer_uid"], row["profile"]) == (
        "refused", "forbidden", STRANGER, "editor")


def test_without_accounts_the_owner_of_the_profile_file_writes(
    daemon: Daemon, fake: FakeNotion
) -> None:
    assert os.stat(daemon.profiles_path).st_uid == os.getuid()

    assert _update(daemon)["ok"] is True


def test_an_account_the_kernel_did_not_name_is_forbidden(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _with_peer(daemon, lambda _sock: None)
    daemon.mark = len(fake.requests)

    error = _forbidden(_update(daemon))

    assert "could not tell which account connected" in error
    assert daemon.since_mark() == []
    row = _row(daemon)
    assert (row["state"], row["reason"], row["peer_uid"]) == ("refused", "forbidden", None)


def test_the_refusal_names_the_account_when_the_system_knows_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _with_peer(daemon, lambda _sock: 0)

    error = _forbidden(_update(daemon))

    assert "account root (uid 0)" in error


# -- with [write.accounts] -----------------------------------------------------------


def test_the_table_gives_an_account_its_profiles(with_table: Daemon) -> None:
    assert _update(with_table, profile="editor")["ok"] is True

    error = _forbidden(_update(with_table, profile="wide"))

    assert f"uid {os.getuid()}" in error and "'wide'" in error
    assert "[write.accounts] gives it: 'editor'" in error
    assert _row(with_table)["peer_uid"] == os.getuid()


def test_an_account_given_no_profile_only_reads(with_table: Daemon) -> None:
    _with_peer(with_table, lambda _sock: 0)

    error = _forbidden(_update(with_table))

    assert "[write.accounts] gives it no profile: it only reads" in error


def test_an_account_the_table_does_not_name_only_reads(with_table: Daemon) -> None:
    _with_peer(with_table, lambda _sock: STRANGER)

    error = _forbidden(_update(with_table))

    assert "is not named in [write.accounts]: it only reads" in error


def test_the_table_replaces_the_owner_of_the_file(short_dir: Path, fake: FakeNotion) -> None:
    d = Daemon(short_dir, fake, accounts=_accounts({"root": ("*",)}))
    try:
        error = _forbidden(_update(d))
    finally:
        d.close()

    assert "is not named in [write.accounts]" in error


def test_a_star_gives_every_profile_of_the_file_even_one_added_after_the_start(
    short_dir: Path, fake: FakeNotion
) -> None:
    d = Daemon(short_dir, fake, accounts=_accounts({ME: ("*",)}))
    try:
        assert _update(d, profile="wide")["ok"] is True
        d.profiles_path.write_text(PROFILES + '\n[profiles.late]\nwrite = ["example_db"]\n')

        assert _update(d, profile="late")["ok"] is True
    finally:
        d.close()


# -- what is checked before the account, and what after -----------------------------


def _tells_nothing_of_the_file(error: str) -> None:
    for word in ("editor", "wide", "known", "profiles.toml", "usable"):
        assert word not in error, error


def test_a_broken_profile_file_is_forbidden_to_an_account_that_may_not_write(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _with_peer(daemon, lambda _sock: STRANGER)
    daemon.profiles_path.write_text("[profiles.ghost\n")

    error = _forbidden(_update(daemon, profile="ghost"))

    _tells_nothing_of_the_file(error)
    row = _row(daemon)
    assert (row["state"], row["reason"], row["peer_uid"]) == ("refused", "forbidden", STRANGER)


def test_an_unknown_profile_is_forbidden_to_an_account_that_may_not_write(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _with_peer(daemon, lambda _sock: STRANGER)

    error = _forbidden(_update(daemon, profile="ghost"))

    _tells_nothing_of_the_file(error)
    row = _row(daemon)
    assert (row["state"], row["reason"], row["peer_uid"]) == ("refused", "forbidden", STRANGER)


def test_an_unknown_and_a_known_profile_are_refused_alike_to_an_account_not_in_the_table(
    with_table: Daemon,
) -> None:
    _with_peer(with_table, lambda _sock: STRANGER)

    unknown = _forbidden(_update(with_table, profile="ghost"))
    known = _forbidden(_update(with_table, profile="wide"))

    assert unknown.replace("'ghost'", "'wide'") == known
    _tells_nothing_of_the_file(unknown)


def test_a_missing_profile_file_is_forbidden_to_an_account_not_in_the_table(
    with_table: Daemon,
) -> None:
    _with_peer(with_table, lambda _sock: STRANGER)
    with_table.profiles_path.unlink()

    error = _forbidden(_update(with_table, profile="ghost"))

    _tells_nothing_of_the_file(error)


def test_an_account_that_may_write_is_told_the_profile_is_unknown(
    short_dir: Path, fake: FakeNotion
) -> None:
    d = Daemon(short_dir, fake, accounts=_accounts({ME: ("*",)}))
    try:
        answer = _update(d, profile="ghost")
    finally:
        d.close()

    assert answer["code"] == "config_invalid" and "known: " in answer["error"], answer


def test_the_owner_is_told_the_profile_is_unknown(daemon: Daemon) -> None:
    answer = _update(daemon, profile="ghost")

    assert answer["code"] == "config_invalid" and "known: " in answer["error"], answer


def _told_the_file_is_broken(answer: dict, daemon: Daemon) -> None:
    assert answer["code"] == "config_invalid", answer
    assert "profiles.toml" in answer["error"], answer
    row = _row(daemon)
    assert (row["state"], row["reason"], row["peer_uid"]) == (
        "refused", "config_invalid", os.getuid())


def test_the_owner_is_told_the_profile_file_is_broken(daemon: Daemon) -> None:
    daemon.profiles_path.write_text("[profiles.editor\n")

    _told_the_file_is_broken(_update(daemon), daemon)


def test_an_account_given_every_profile_is_told_the_profile_file_is_broken(
    short_dir: Path, fake: FakeNotion
) -> None:
    d = Daemon(short_dir, fake, accounts=_accounts({ME: ("*",)}))
    try:
        d.profiles_path.write_text("[profiles.editor\n")

        _told_the_file_is_broken(_update(d), d)
    finally:
        d.close()


def test_with_no_table_and_no_profile_file_any_account_is_told_config_invalid(
    daemon: Daemon,
) -> None:
    _with_peer(daemon, lambda _sock: STRANGER)
    daemon.profiles_path.unlink()

    answer = _update(daemon)

    assert answer["code"] == "config_invalid", answer
    assert _row(daemon)["peer_uid"] == STRANGER


def test_a_key_another_account_made_is_not_answered_to_an_account_without_the_profile(
    with_table: Daemon, fake: FakeNotion
) -> None:
    first = create(with_table, properties={"Name": "Report"}, idempotency_key="rep:1")
    assert first["ok"] is True, first
    _with_peer(with_table, lambda _sock: 0)
    with_table.mark = len(fake.requests)

    _forbidden(create(with_table, properties={"Name": "Report"}, idempotency_key="rep:1"))

    assert with_table.since_mark() == []
    made, refused = with_table.writes()
    assert (made["state"], made["idempotency_key"], made["target_id"]) == (
        "done", "rep:1", first["id"])
    assert (refused["reason"], refused["peer_uid"], refused["idempotency_key"]) == (
        "forbidden", 0, None)


def test_a_key_left_without_an_outcome_is_not_looked_for_by_an_account_without_the_profile(
    with_table: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    first = create(with_table, properties={"Name": "Draft"}, idempotency_key="k-lost")
    assert first["code"] == "outcome_unknown", first
    age(with_table, first["write_id"], 3600)
    _with_peer(with_table, lambda _sock: 0)
    with_table.mark = len(fake.requests)

    _forbidden(create(with_table, properties={"Name": "Draft"}, idempotency_key="k-lost"))

    assert with_table.since_mark() == []
    lost = with_table.writes()[0]
    assert (lost["state"], lost["idempotency_key"]) == ("unknown", "k-lost")


def test_a_revert_by_another_account_is_forbidden(daemon: Daemon, fake: FakeNotion) -> None:
    done = _update(daemon)
    assert done["ok"] is True, done
    _with_peer(daemon, lambda _sock: STRANGER)
    daemon.mark = len(fake.requests)

    _forbidden(daemon.call(op="revert", profile="editor", write_id=done["write_id"]))

    assert daemon.since_mark() == []
    assert daemon.writes()[0]["reverted_by"] is None


def test_a_dry_run_by_another_account_is_forbidden(daemon: Daemon, fake: FakeNotion) -> None:
    _with_peer(daemon, lambda _sock: STRANGER)
    version = daemon.version(P1)
    daemon.mark = len(fake.requests)

    _forbidden(daemon.call(profile="editor", page_id=P1, expected_version=version,
                           properties={"Done": True}, dry_run=True))

    assert daemon.since_mark() == []


@pytest.mark.parametrize("request_", [
    {"op": "add_comment", "profile": "editor", "page_id": P1, "text": "A note."},
    {"op": "update_schema", "profile": "keeper", "collection": "example_db",
     "changes": [{"set_title": {"title": "Renamed"}}], "expected_schema_hash": "0" * 64},
    {"op": "create_database", "profile": "wide",
     "parent": {"page_id": "00000000-0000-4000-8000-000000000099"}, "title": "New",
     "properties": {"Name": {"title": {}}}},
], ids=["add_comment", "update_schema", "create_database"])
def test_a_comment_or_an_admin_call_by_another_account_is_forbidden(
    daemon: Daemon, fake: FakeNotion, request_: dict
) -> None:
    daemon.profiles_path.write_text(PROFILES + '\n[profiles.keeper]\nadmin = ["example_db"]\n')
    _with_peer(daemon, lambda _sock: STRANGER)
    daemon.mark = len(fake.requests)

    _forbidden(daemon.call(**request_))

    assert daemon.since_mark() == []
    row = _row(daemon)
    assert (row["op"], row["reason"], row["peer_uid"]) == (
        request_["op"], "forbidden", STRANGER)


@pytest.mark.parametrize("uid", [STRANGER, None])
def test_reads_through_the_socket_are_not_checked(
    daemon: Daemon, fake: FakeNotion, uid: int | None
) -> None:
    _with_peer(daemon, lambda _sock: uid)

    answer = daemon.call(op="read_body", page_id=P1)

    assert answer["ok"] is True, answer


# -- the table in trove.toml, and the names in it ------------------------------------

HOST = """
[hosts.example-host]
db_path = "t.db"
incremental_interval_s = 30

[write]
socket = "w.sock"
profiles = "profiles.toml"
"""


def _load(folder: Path, accounts: str) -> Settings:
    config = folder / "trove.toml"
    config.write_text(HOST + "\n[write.accounts]\n" + accounts, encoding="utf-8")
    return trove_settings.load_settings(config)


def test_the_table_is_read_as_names_and_their_profiles(short_dir: Path) -> None:
    loaded = _load(short_dir, 'alice = ["example-editor"]\nbob = ["*"]\ncarol = []\n')

    assert loaded.write is not None
    assert loaded.write.accounts == {
        "alice": ("example-editor",), "bob": ("*",), "carol": (),
    }


def test_without_the_table_there_are_no_accounts(short_dir: Path) -> None:
    config = short_dir / "trove.toml"
    config.write_text(HOST, encoding="utf-8")

    loaded = trove_settings.load_settings(config)

    assert loaded.write is not None and loaded.write.accounts is None


@pytest.mark.parametrize(("accounts", "why"), [
    ('alice = ["*", "example-editor"]\n', '"*" stands alone'),
    ('alice = "example-editor"\n', "must be a list of strings"),
    ('alice = [""]\n', "names an empty profile"),
    ('alice = [7]\n', "must be a list of strings"),
])
def test_a_malformed_table_is_config_invalid(short_dir: Path, accounts: str, why: str) -> None:
    with pytest.raises(ConfigInvalid, match=why):
        _load(short_dir, accounts)


def test_an_empty_table_gives_nobody_a_profile(short_dir: Path) -> None:
    loaded = _load(short_dir, "")
    assert loaded.write is not None and loaded.write.accounts == {}

    given = accounts.resolve(loaded.write.accounts, "trove.toml")

    assert given.refusal(os.getuid(), "example-editor", owner=os.getuid()) is not None


def test_an_account_the_system_does_not_know_is_config_invalid() -> None:
    with pytest.raises(ConfigInvalid, match="names no account 'no-such-account-x'"):
        accounts.resolve({"no-such-account-x": ()}, "trove.toml")


def test_two_names_of_one_uid_are_config_invalid() -> None:
    def getpwnam(name: str) -> pwd.struct_passwd:
        return pwd.struct_passwd((name, "*", 5000, 5000, "", "/", "/bin/sh"))

    with pytest.raises(ConfigInvalid, match="alice and bob are both uid 5000"):
        accounts.resolve({"alice": (), "bob": ("*",)}, "trove.toml", getpwnam=getpwnam)


def test_the_daemon_does_not_start_with_an_account_the_system_does_not_know(
    short_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = host_settings(
        path=short_dir / "t.db",
        write=WriteSettings(socket=short_dir / "w.sock", profiles=short_dir / "p.toml",
                            accounts={"no-such-account-x": ()}),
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
    assert "no-such-account-x" in capsys.readouterr().err
    assert not (short_dir / "t.db").exists()


# -- the owner of the profile file ------------------------------------------------


def _owned_by(monkeypatch: pytest.MonkeyPatch, owner: Callable[[os.stat_result], int]) -> None:
    """Files owned as `owner` says, by path and by open file: a test cannot chown."""
    def telling(look: Callable[..., os.stat_result]) -> Callable[..., os.stat_result]:
        def looked(*args: Any, **kwargs: Any) -> os.stat_result:
            st = look(*args, **kwargs)
            return os.stat_result((*st[:4], owner(st), *st[5:10]),
                                  {"st_mtime_ns": st.st_mtime_ns})
        return looked

    monkeypatch.setattr("trove.profiles.os.stat", telling(os.stat))
    monkeypatch.setattr("trove.profiles.os.fstat", telling(os.fstat))


def test_the_owner_of_the_profile_file_is_read_again_when_it_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "profiles.toml"
    path.write_text('[profiles.example-editor]\nwrite = ["example_db"]\n')
    store = ProfileStore(path, lambda: {"example_db"})
    assert store.load().owner == os.getuid()
    # The file after a chown to root: mtime, size and inode as they were.
    _owned_by(monkeypatch, lambda st: 0)

    assert store.load().owner == 0


def test_the_owner_given_is_of_the_file_whose_profiles_are_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file is replaced between the look at it and its read: the answer holds
    the new file's profiles, so it names the new file's owner."""
    path = tmp_path / "profiles.toml"
    path.write_text('[profiles.example-before]\nwrite = ["example_db"]\n')
    other = tmp_path / "other.toml"
    other.write_text('[profiles.example-after]\nwrite = ["example_db"]\n')
    # Two files of two accounts, told apart by their inodes: a test cannot chown.
    uids = {path.stat().st_ino: 1001, other.stat().st_ino: 1002}

    def known() -> set[str]:
        """Asked for after the look at the file and before its read."""
        if other.exists():
            other.replace(path)
        return {"example_db"}

    _owned_by(monkeypatch, lambda st: uids.get(st.st_ino, st.st_uid))

    loaded = ProfileStore(path, known).load()

    assert list(loaded.usable()) == ["example-after"]
    assert loaded.owner == 1002


def _why_unusable(path: Path) -> str:
    with pytest.raises(ConfigInvalid) as said:
        ProfileStore(path, lambda: {"example_db"}).load().usable()
    return str(said.value)


def test_a_profile_file_that_cannot_be_read_gives_no_profile_and_says_why(tmp_path: Path) -> None:
    """A directory in its place: looked at as a file is, and not opened as one."""
    path = tmp_path / "profiles.toml"
    path.mkdir()

    assert _why_unusable(path).endswith("is not usable: Is a directory")


def test_a_profile_file_not_in_utf8_gives_no_profile_and_says_so(tmp_path: Path) -> None:
    path = tmp_path / "profiles.toml"
    path.write_bytes('[profiles.example]\nwrite = ["example_db"]  # r\xe9sum\xe9\n'.encode("latin-1"))

    assert _why_unusable(path).endswith("is not usable: not UTF-8")


def test_a_file_put_back_after_another_was_read_in_its_place_is_read_again(
    tmp_path: Path,
) -> None:
    """The file is replaced between the look at it and its read, then put back:
    what is given is the file at the path, not the one read in its place."""
    path = tmp_path / "profiles.toml"
    path.write_text('[profiles.example-before]\nwrite = ["example_db"]\n')
    kept = tmp_path / "kept.toml"
    other = tmp_path / "other.toml"
    other.write_text('[profiles.example-after]\nwrite = ["example_db"]\n')

    def known() -> set[str]:
        """Asked for after the look at the file and before its read."""
        if other.exists():
            path.replace(kept)
            other.replace(path)
        return {"example_db"}

    store = ProfileStore(path, known)
    assert list(store.load().usable()) == ["example-after"]
    kept.replace(path)

    assert list(store.load().usable()) == ["example-before"]


# -- a profile file others may write -----------------------------------------------
#
# Whoever may write the profile file, or put another in its place, gives themself any
# profile: such a file is refused as a broken one is, whatever it holds.


def profile_file_in(tmp_path: Path, file_mode: int, dir_mode: int) -> Path:
    where = tmp_path / "conf"
    where.mkdir()
    path = where / "profiles.toml"
    path.write_text('[profiles.editor]\nwrite = ["example_db"]\n')
    path.chmod(file_mode)
    where.chmod(dir_mode)
    return path


@pytest.mark.parametrize("file_mode, dir_mode, loose", [
    (0o666, 0o750, "file"),
    (0o620, 0o750, "file"),
    (0o640, 0o777, "directory"),
])
def test_a_profile_file_others_may_write_is_refused(
    tmp_path: Path, file_mode: int, dir_mode: int, loose: str
) -> None:
    path = profile_file_in(tmp_path, file_mode, dir_mode)
    try:
        loaded = ProfileStore(path, lambda: {"example_db"}).load()
    finally:
        path.parent.chmod(0o750)

    assert loaded.profiles is None
    named = path if loose == "file" else path.parent
    mode = file_mode if loose == "file" else dir_mode
    assert loaded.error == (
        f"{named} may be written by others (mode {mode:04o}): run chmod g-w,o-w {named}")
    with pytest.raises(ConfigInvalid):
        loaded.profile("editor")


@pytest.mark.parametrize("file_mode, dir_mode", [(0o640, 0o750), (0o640, 0o1777),
                                                 (0o600, 0o700)])
def test_a_profile_file_only_its_owner_may_write_is_read(
    tmp_path: Path, file_mode: int, dir_mode: int
) -> None:
    path = profile_file_in(tmp_path, file_mode, dir_mode)
    try:
        loaded = ProfileStore(path, lambda: {"example_db"}).load()
    finally:
        path.parent.chmod(0o750)

    assert loaded.error is None
    assert loaded.profile("editor").name == "editor"


def test_the_profile_file_is_read_again_once_its_directory_is_closed(tmp_path: Path) -> None:
    path = profile_file_in(tmp_path, 0o640, 0o777)
    store = ProfileStore(path, lambda: {"example_db"})
    try:
        assert store.load().profiles is None
    finally:
        path.parent.chmod(0o750)

    assert store.load().error is None


def test_a_write_by_a_profile_file_others_may_write_is_config_invalid(daemon: Daemon) -> None:
    daemon.profiles_path.chmod(0o666)

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Done": True})

    assert answer["ok"] is False and answer["code"] == "config_invalid", answer
    assert "chmod g-w,o-w" in answer["error"]
    assert daemon.since_mark() == []


def test_a_link_to_a_profile_file_in_a_directory_others_may_write_is_refused(
    tmp_path: Path
) -> None:
    target = profile_file_in(tmp_path, 0o640, 0o777)
    safe = tmp_path / "safe"
    safe.mkdir(mode=0o750)
    link = safe / "link.toml"
    link.symlink_to(target)
    try:
        loaded = ProfileStore(link, lambda: {"example_db"}).load()
    finally:
        target.parent.chmod(0o750)

    real = Path(os.path.realpath(target.parent))
    assert loaded.profiles is None
    assert loaded.error == (
        f"{real} may be written by others (mode 0777): run chmod g-w,o-w {real}")


def test_a_link_in_a_directory_others_may_write_to_a_profile_file_is_refused(
    tmp_path: Path
) -> None:
    """Whoever may write the link's directory puts another link in its place."""
    target = profile_file_in(tmp_path, 0o640, 0o750)
    loose = tmp_path / "loose"
    loose.mkdir()
    loose.chmod(0o777)
    link = loose / "link.toml"
    link.symlink_to(target)
    try:
        loaded = ProfileStore(link, lambda: {"example_db"}).load()
    finally:
        loose.chmod(0o750)

    assert loaded.profiles is None
    assert loaded.error == (
        f"{loose} may be written by others (mode 0777): run chmod g-w,o-w {loose}")


# -- every link of the path, from the root down (as ssh's StrictModes) --------------
#
# A directory others may write, with the sticky bit, lets each remove only what is
# theirs: what lies in it must belong to root, to the account this process runs as, or
# to the owner of that directory. Another owner is no account a test can make: its
# uid is put in what the look at the path sees.

STRANGER = 4_000_001


def owned_by(monkeypatch: pytest.MonkeyPatch, owners: dict[Path, int]) -> None:
    """The look at each link of the path sees each of `owners` owned by its uid."""
    real_lstat = profiles._lstat
    uids = {os.path.realpath(path): uid for path, uid in owners.items()}

    def lstat(at: str | os.PathLike[str]) -> os.stat_result:
        st = real_lstat(at)
        uid = uids.get(os.path.realpath(at))
        if uid is None:
            return st
        fields = list(st)
        fields[4] = uid
        return os.stat_result(fields)

    monkeypatch.setattr(profiles, "_lstat", lstat)


def sticky_with_a_file(tmp_path: Path) -> Path:
    where = tmp_path / "shared"
    where.mkdir()
    where.chmod(0o1777)
    path = where / "profiles.toml"
    path.write_text('[profiles.editor]\nwrite = ["example_db"]\n')
    path.chmod(0o640)
    return path


def test_a_profile_file_of_another_owner_in_a_sticky_directory_others_write_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = sticky_with_a_file(tmp_path)
    owned_by(monkeypatch, {path: STRANGER})
    try:
        loaded = ProfileStore(path, lambda: {"example_db"}).load()
    finally:
        path.parent.chmod(0o750)

    real, where = Path(os.path.realpath(path)), Path(os.path.realpath(path.parent))
    assert loaded.profiles is None
    assert loaded.error == (
        f"{real} is owned by uid {STRANGER} in {where}, which others may write "
        f"(mode 1777): chown it to root or to the owner of {where}, or run "
        f"chmod g-w,o-w {where} (with no [write.accounts] only the owner of the profile "
        f"file writes)")


@pytest.mark.parametrize("reader", ["this account", "another"])
@pytest.mark.parametrize("owner", ["root", "the directory's"])
def test_a_profile_file_of_root_or_the_directorys_owner_in_a_sticky_directory_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str, reader: str
) -> None:
    """Whatever account reads it, trove-sync or a server that runs as another: what the
    refusal advises is enough for both."""
    path = sticky_with_a_file(tmp_path)
    # The way to the test's own directory may go through a sticky one, as /tmp is.
    above = dict.fromkeys(path.parents, 0)
    if owner == "root":
        owned_by(monkeypatch, {**above, path: 0})
    else:
        owned_by(monkeypatch, {**above, path.parent: STRANGER, path: STRANGER})
    if reader == "another":
        monkeypatch.setattr("trove.profiles.os.getuid", lambda: STRANGER + 1)
    try:
        loaded = ProfileStore(path, lambda: {"example_db"}).load()
    finally:
        path.parent.chmod(0o750)

    assert loaded.error is None


def test_a_grandparent_others_may_write_without_the_sticky_bit_is_refused(
    tmp_path: Path
) -> None:
    top = tmp_path / "top"
    top.mkdir()
    path = profile_file_in(top, 0o640, 0o750)
    top.chmod(0o777)
    try:
        loaded = ProfileStore(path, lambda: {"example_db"}).load()
    finally:
        top.chmod(0o750)

    real = Path(os.path.realpath(top))
    assert loaded.profiles is None
    assert loaded.error == (
        f"{real} may be written by others (mode 0777): run chmod g-w,o-w {real}")


def test_a_link_to_a_file_of_another_owner_in_a_sticky_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = sticky_with_a_file(tmp_path)
    owned_by(monkeypatch, {target: STRANGER})
    safe = tmp_path / "safe"
    safe.mkdir(mode=0o750)
    link = safe / "link.toml"
    link.symlink_to(target)
    try:
        loaded = ProfileStore(link, lambda: {"example_db"}).load()
    finally:
        target.parent.chmod(0o750)

    assert loaded.profiles is None
    assert loaded.error is not None and f"is owned by uid {STRANGER}" in loaded.error


def test_the_rule_is_the_same_with_write_accounts(
    short_dir: Path, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = Daemon(short_dir, fake, accounts=_accounts({ME: ("*",)}))
    try:
        assert _update(d)["ok"] is True
        short_dir.chmod(0o1777)
        owned_by(monkeypatch, {d.profiles_path: STRANGER})

        answer = _update(d)
    finally:
        short_dir.chmod(0o700)
        d.close()

    assert answer["ok"] is False and answer["code"] == "config_invalid", answer
    assert f"is owned by uid {STRANGER}" in answer["error"]


# -- the path walked one link at a time, as ssh does -------------------------------
#
# Each link is judged by the directory it lies in; where a link is a symlink, its
# target is walked on from the link's directory (or the root). Every directory a
# link passes through is judged, not only those of the path realpath ends at.


def open_and_safe(tmp_path: Path) -> tuple[Path, Path]:
    """`open`, which all may write and has no sticky bit; `safe`, with a profile
    file no one but its owner may write."""
    open_dir = tmp_path / "open"
    open_dir.mkdir()
    safe = tmp_path / "safe"
    safe.mkdir(mode=0o750)
    (safe / "p.toml").write_text('[profiles.editor]\nwrite = ["example_db"]\n')
    (safe / "p.toml").chmod(0o640)
    return open_dir, safe


def load_with_open(open_dir: Path, path: Path) -> object:
    open_dir.chmod(0o777)
    try:
        return ProfileStore(path, lambda: {"example_db"}).load()
    finally:
        open_dir.chmod(0o750)


def refused_for(loaded: object, where: Path) -> None:
    real = Path(os.path.realpath(where))
    assert loaded.profiles is None  # type: ignore[attr-defined]
    assert loaded.error == (  # type: ignore[attr-defined]
        f"{real} may be written by others (mode 0777): run chmod g-w,o-w {real}")


def test_a_directory_link_in_a_directory_others_may_write_is_refused(tmp_path: Path) -> None:
    """open/dirlink -> safe: whoever writes `open` points dirlink at their own."""
    open_dir, safe = open_and_safe(tmp_path)
    (open_dir / "dirlink").symlink_to(safe)

    refused_for(load_with_open(open_dir, open_dir / "dirlink" / "p.toml"), open_dir)


def test_a_link_on_the_way_in_a_directory_others_may_write_is_refused(tmp_path: Path) -> None:
    """safe3/p.toml -> open/l3 -> safe/p.toml: `open` holds a link passed through."""
    open_dir, safe = open_and_safe(tmp_path)
    (open_dir / "l3").symlink_to(safe / "p.toml")
    safe3 = tmp_path / "safe3"
    safe3.mkdir(mode=0o750)
    (safe3 / "p.toml").symlink_to(open_dir / "l3")

    refused_for(load_with_open(open_dir, safe3 / "p.toml"), open_dir)


def test_a_relative_link_is_walked_from_its_own_directory(tmp_path: Path) -> None:
    open_dir, _safe = open_and_safe(tmp_path)
    (open_dir / "l3").symlink_to(Path("..") / "safe" / "p.toml")
    safe3 = tmp_path / "safe3"
    safe3.mkdir(mode=0o750)
    (safe3 / "p.toml").symlink_to(Path("..") / "open" / "l3")

    refused_for(load_with_open(open_dir, safe3 / "p.toml"), open_dir)


def test_a_relative_link_through_safe_directories_is_read(tmp_path: Path) -> None:
    _open_dir, _safe = open_and_safe(tmp_path)
    safe3 = tmp_path / "safe3"
    safe3.mkdir(mode=0o750)
    (safe3 / "p.toml").symlink_to(Path("..") / "safe" / "p.toml")

    loaded = ProfileStore(safe3 / "p.toml", lambda: {"example_db"}).load()

    assert loaded.error is None and loaded.profiles is not None


def test_a_loop_of_links_is_refused(tmp_path: Path) -> None:
    (tmp_path / "a").symlink_to(tmp_path / "b")
    (tmp_path / "b").symlink_to(tmp_path / "a")

    loaded = ProfileStore(tmp_path / "a", lambda: {"example_db"}).load()

    assert loaded.profiles is None
    assert loaded.error is not None


def test_a_link_repointed_after_the_load_is_noticed(tmp_path: Path) -> None:
    """The links passed through are in the stamp: the store reads again."""
    _open_dir, safe = open_and_safe(tmp_path)
    other = tmp_path / "other"
    other.mkdir(mode=0o750)
    (other / "p.toml").write_text('[profiles.reader]\nwrite = ["example_db"]\n')
    (other / "p.toml").chmod(0o640)
    (other / "p.toml").touch()
    safe3 = tmp_path / "safe3"
    safe3.mkdir(mode=0o750)
    (safe3 / "dirlink").symlink_to(safe)
    store = ProfileStore(safe3 / "dirlink" / "p.toml", lambda: {"example_db"})
    assert set(store.load().usable()) == {"editor"}

    (safe3 / "dirlink").unlink()
    (safe3 / "dirlink").symlink_to(other)

    assert set(store.load().usable()) == {"reader"}


def each_link_to(path: Path) -> list[tuple[str, str]]:
    """Every link of an absolute path from the root on, with the directory it lies in."""
    links = [*reversed(path.parents), path][1:]
    return [(str(link.parent), str(link)) for link in links]


def test_the_walk_tells_every_directory_from_the_root_on_both_sides_of_a_link(
    tmp_path: Path
) -> None:
    """The first directory below the root is one of them, for the path given and
    for the absolute target of a link: whoever may write it chooses the file. Read
    of the walk itself: no test may open such a directory to others."""
    root = Path(os.path.realpath(tmp_path))  # no link on the way but the one made here
    _open_dir, safe = open_and_safe(root)
    (root / "dirlink").symlink_to(safe)

    steps, too_many = profiles._walk(root / "dirlink" / "p.toml")

    assert too_many is False
    assert [(where, inside) for (where, *_), (inside, *_) in steps] == [
        *each_link_to(root / "dirlink"), *each_link_to(safe / "p.toml")]


def test_a_directory_taken_away_and_put_back_gives_the_profiles_again(tmp_path: Path) -> None:
    """The file is the one read before, not a thing of it moved: it is read all the
    same, for the last answer was that there is none."""
    _open_dir, safe = open_and_safe(tmp_path)
    store = ProfileStore(safe / "p.toml", lambda: {"example_db"})
    assert store.load().error is None
    safe.rename(tmp_path / "away")
    assert store.load().error == "No such file or directory"

    (tmp_path / "away").rename(safe)

    loaded = store.load()
    assert loaded.error is None and set(loaded.usable()) == {"editor"}


def test_the_walk_gives_up_on_a_loop_of_links(tmp_path: Path) -> None:
    """The kernel refuses the loop first; the walk ends on its own too."""
    (tmp_path / "a").symlink_to(tmp_path / "b")
    (tmp_path / "b").symlink_to(tmp_path / "a")

    _steps, too_many = profiles._walk(tmp_path / "a")

    assert too_many is True
