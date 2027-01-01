"""A file of the user's disk is read for an upload only out of a folder they named.

Everything here is done on a real file system. What another process does between
two steps is really done, at the moment the module under test opens a name or has
looked at the file (`at_open`, `at_look`); the one thing faked is the flag of a
file iCloud keeps in the cloud, which no user can set.
"""

from __future__ import annotations

import fcntl
import gc
import hashlib
import os
import pwd
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path

import pytest

from trove.upload_files import BLOCKS, NAME_MAX_BYTES, Upload, block_of, read_upload
from trove.write_base import Refused

LIMIT = 1000
SECRET = b"a secret"

not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root is held by no mode of a file")
macos = pytest.mark.skipif(sys.platform != "darwin", reason="macOS alone has it")

_opening: list[Callable[[str], None]] = []


def _audit(event: str, args: tuple[object, ...]) -> None:
    if event == "open" and isinstance(args[0], str | bytes | os.PathLike):
        for seen in tuple(_opening):
            seen(os.fsdecode(args[0]))


sys.addaudithook(_audit)


@pytest.fixture
def at_open() -> Iterator[Callable[[str, Callable[[], object]], None]]:
    """`at_open(name, do)`: `do` runs once, right before a path that ends in `name`
    is opened, whoever opens it and however; of several planned, the first met."""
    def plan(name: str, do: Callable[[], object]) -> None:
        def seen(path: str) -> None:
            if os.path.basename(path) == name:
                _opening.clear()
                do()
        _opening.append(seen)
    yield plan
    _opening.clear()


@pytest.fixture
def once_open(monkeypatch: pytest.MonkeyPatch) -> Callable[[str, Callable[[], object]], None]:
    """`once_open(name, do)`: `do` runs once, right after `name` was opened."""
    real = os.open

    def plan(name: str, do: Callable[[], object]) -> None:
        def opened(path: str, flags: int, *, dir_fd: int | None = None) -> int:
            fd = real(path, flags, dir_fd=dir_fd)
            if path == name:
                monkeypatch.setattr(os, "open", real)
                do()
            return fd
        monkeypatch.setattr(os, "open", opened)
    return plan


@pytest.fixture
def at_look(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[], object]], None]:
    """`at_look(do)`: `do` runs once, right after the open file was looked at for the second
    time: the last before it is read."""
    real = os.fstat

    def plan(do: Callable[[], object]) -> None:
        looks: list[int] = []

        def fstat(fd: int) -> os.stat_result:
            st = real(fd)
            if stat.S_ISREG(st.st_mode):
                looks.append(fd)
                if len(looks) == 2:
                    monkeypatch.setattr(os, "fstat", real)
                    do()
            return st
        monkeypatch.setattr(os, "fstat", fstat)
    return plan


@pytest.fixture
def once_told(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[], object]], None]:
    """`once_told(do)`: `do` runs once, right after the system told the name of the open file."""
    def plan(do: Callable[[], object]) -> None:
        module, name = (fcntl, "fcntl") if sys.platform == "darwin" else (os, "readlink")
        real = getattr(module, name)

        def told(at: int | str, *args: object) -> object:
            said = real(at, *args)
            if stat.S_ISREG(os.stat(at).st_mode):
                monkeypatch.setattr(module, name, real)
                do()
            return said
        monkeypatch.setattr(module, name, told)
    return plan


_fstat = os.fstat  # a test may have its own in place of it still (`at_look`)


def _descriptors() -> dict[str, tuple[int, int, int]]:
    """The open descriptors by number, and the file behind each: a number is given anew
    once it is closed. The one the listing itself takes is closed by then, and is not told."""
    found = {}
    for fd in os.listdir("/dev/fd"):
        with suppress(OSError):
            st = _fstat(int(fd))
            found[fd] = (st.st_dev, st.st_ino, stat.S_IFMT(st.st_mode))
    return found


def _opened_since(before: dict[str, tuple[int, int, int]]) -> dict[str, tuple[int, int, int]]:
    """The descriptors open now that were not in `before`. One closed since says nothing: a
    test before may have left it to the garbage collector, or to a thread of its own."""
    return {fd: file for fd, file in _descriptors().items() if before.get(fd) != file}


@pytest.fixture(autouse=True)
def _no_descriptor_is_left() -> Iterator[None]:
    """Whatever a test ends in, each descriptor opened in it is closed."""
    gc.collect()  # what it closes now gives no number to a descriptor of the test
    before = _descriptors()
    yield
    assert _opened_since(before) == {}


def test_a_descriptor_another_test_left_may_be_closed_in_this_one(tmp_path: Path) -> None:
    other = os.open(tmp_path, os.O_RDONLY)
    before = _descriptors()
    os.close(other)
    assert _opened_since(before) == {}


def test_a_descriptor_left_open_is_told_by_a_number_closed_meanwhile_too(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"hello")
    other = os.open(tmp_path, os.O_RDONLY)
    before = _descriptors()
    first = os.open(tmp_path / "a.txt", os.O_RDONLY)
    os.close(other)
    second = os.open(tmp_path / "a.txt", os.O_RDONLY)
    try:
        assert second == other
        assert set(_opened_since(before)) == {str(first), str(second)}
    finally:
        os.close(first)
        os.close(second)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The user's home: `reports` in it is the folder they named, `private` is not."""
    home = tmp_path / "home"
    (home / "reports" / "sub").mkdir(parents=True)
    (home / "private").mkdir()
    (home / "private" / "key.txt").write_bytes(SECRET)
    (home / "reports" / "a.txt").write_bytes(b"hello")
    (home / "reports" / "sub" / "b.pdf").write_bytes(b"%PDF")
    monkeypatch.setenv("HOME", str(home))
    return home


@pytest.fixture(params=["this system", "Linux"])
def told_by(request: pytest.FixtureRequest, home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The name of an open file as this system tells it, and as `/proc` of Linux does: with
    ` (deleted)` after that of `a.txt` once the name is deleted or is another file's."""
    if request.param == "this system":
        return
    if sys.platform == "linux":
        pytest.skip("this system is Linux")
    getpath = fcntl.F_GETPATH

    def readlink(link: str) -> str:
        fd = int(link.removeprefix("/proc/self/fd/"))
        path, held = home / "reports" / "a.txt", os.stat(fd)
        if stat.S_ISREG(held.st_mode) and not (
                path.exists() and os.path.samestat(held, path.stat())):
            return f"{path} (deleted)"
        return os.fsdecode(fcntl.fcntl(fd, getpath, bytes(1024)).split(b"\0")[0])
    monkeypatch.delattr("fcntl.F_GETPATH")
    monkeypatch.setattr(os, "readlink", readlink)


def _read(path: str | Path, *folders: str, limit: int = LIMIT) -> Upload:
    return read_upload(str(path), folders or ("~/reports",), limit)


def _refused(code: str, path: str | Path, *folders: str, limit: int = LIMIT) -> str:
    with pytest.raises(Refused) as refused:
        _read(path, *folders, limit=limit)
    assert refused.value.code == code, refused.value.message
    return refused.value.message


# --- a file that may be sent ---


def test_a_file_of_the_folder_is_read(home: Path) -> None:
    found = _read("~/reports/a.txt")
    assert (found.name, found.data, found.size) == ("a.txt", b"hello", 5)
    assert found.sha256 == hashlib.sha256(b"hello").hexdigest()
    assert found.block == "file"
    assert _read(home / "reports" / "sub" / "b.pdf").block == "pdf"
    assert "hello" not in repr(found)


def test_a_file_at_the_limit_is_read_and_one_past_it_is_not(home: Path) -> None:
    big = home / "reports" / "big.txt"
    big.write_bytes(b"x" * LIMIT)
    assert _read(big).size == LIMIT
    big.write_bytes(b"x" * (LIMIT + 1))
    said = _refused("invalid_value", big)
    assert "1001" in said and "1000" in said


def test_a_link_that_stays_in_the_folder_gives_the_file_it_leads_to(home: Path) -> None:
    (home / "reports" / "latest.pdf").symlink_to("sub/b.pdf")
    assert _read("~/reports/latest.pdf").name == "b.pdf"


def test_a_folder_named_by_a_link_is_the_one_it_leads_to(home: Path) -> None:
    (home / "linked").symlink_to("reports")
    assert _read("~/linked/a.txt", "~/linked").data == b"hello"
    assert _read("~/reports/a.txt", "~/linked").data == b"hello"


def test_a_folder_made_anew_is_the_folder(home: Path) -> None:
    folders = ("~/reports",)
    _read("~/reports/a.txt", *folders)
    shutil.rmtree(home / "reports")
    _refused("invalid_value", "~/reports/a.txt", *folders)
    (home / "reports").mkdir()
    (home / "reports" / "a.txt").write_bytes(b"new")
    assert _read("~/reports/a.txt", *folders).data == b"new"


def test_a_hidden_folder_the_user_named_is_read(home: Path) -> None:
    (home / "reports" / ".out").mkdir()
    (home / "reports" / ".out" / "a.txt").write_bytes(b"out")
    _refused("forbidden", "~/reports/.out/a.txt")
    assert _read("~/reports/.out/a.txt", "~/reports", "~/reports/.out").data == b"out"


@pytest.mark.skipif(not os.path.isdir("/dev/shm"), reason="Linux alone has a volume there")
def test_a_volume_inside_the_folder_is_of_the_folder(home: Path) -> None:
    with tempfile.TemporaryDirectory(dir="/dev/shm") as inside:
        (Path(inside) / "a.txt").write_bytes(b"there")
        assert os.stat(inside).st_dev != os.stat("/dev").st_dev
        assert _read(f"{inside}/a.txt", "/dev").data == b"there"


# --- the folders ---


def test_with_no_folder_named_nothing_is_read(home: Path) -> None:
    with pytest.raises(Refused, match="forbidden: .*names no folder in upload_from"):
        read_upload(str(home / "reports" / "a.txt"), (), LIMIT)


@pytest.mark.parametrize("folder", ["/", "~", "~/", "~/reports/..", "{home}", "{above}", "~/me"])
def test_the_home_folder_or_one_that_holds_it_is_no_folder_to_send_from(
    home: Path, folder: str
) -> None:
    (home / "me").symlink_to(home)
    spelled = folder.format(home=home, above=home.parent)
    assert repr(spelled) in _refused("forbidden", "~/reports/a.txt", spelled)
    # Beside a good one too: the list is wrong until it is mended.
    _refused("forbidden", "~/reports/a.txt", "~/reports", spelled)


def test_the_home_of_the_account_counts_whatever_home_the_environment_names(home: Path) -> None:
    _refused("forbidden", "~/reports/a.txt", "~/reports", pwd.getpwuid(os.getuid()).pw_dir)


@macos
def test_the_home_folder_is_known_under_the_second_path_macos_gives_it(home: Path) -> None:
    second = f"/System/Volumes/Data{os.path.realpath(home)}"
    assert os.path.samefile(second, home) and os.path.realpath(second) == second
    for folder in (second, "/System/Volumes/Data", "/System/Volumes", "/System"):
        assert repr(folder) in _refused("forbidden", f"{second}/reports/a.txt", folder)
    assert _read(f"{second}/reports/a.txt").data == b"hello"


@pytest.mark.parametrize("folder", ["reports", "./reports", "~root/reports", "", "~/re\0ports"])
def test_a_folder_that_is_no_absolute_path_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    monkeypatch.chdir(home)
    _refused("forbidden", "~/reports/a.txt", folder)


# --- the path ---


@pytest.mark.parametrize("path", [
    "a.txt", "reports/a.txt", "./a.txt", "", "~", "~root/a.txt", "~nobody/reports/a.txt",
    "~/reports/a.txt\0", "~/reports/a.txt\0.pdf", "~/reports/\ud800.txt",
])
def test_a_path_that_is_not_absolute_or_no_path_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.chdir(home / "reports")
    _refused("invalid_value", path)


@pytest.mark.parametrize("path", [
    "~/reports/../private/key.txt", "~/reports/sub/../a.txt", "~/private/../reports/a.txt", "~/..",
])
def test_a_path_that_goes_up_is_refused(home: Path, path: str) -> None:
    assert "'..'" in _refused("invalid_value", path)


def test_the_file_is_known_in_any_spelling_the_file_system_takes(home: Path) -> None:
    (home / "reports" / "caf\u00e9.txt").write_bytes(b"cafe")
    for spelled in ("//{0}/reports/a.txt", "{0}/reports//sub/.//b.pdf"):
        assert _read(spelled.format(home)).data
    if not (home / "REPORTS").exists():
        pytest.skip("the file system tells the cases apart")
    assert _read("~/REPORTS/A.TXT").data == b"hello"
    assert _read("~/reports/cafe\u0301.txt").data == b"cafe"


@pytest.mark.parametrize("path, folder", [
    ("~/cafe\u0301/a.txt", "~/caf\u00e9"), ("~/caf\u00e9/a.txt", "~/cafe\u0301")])
def test_a_folder_is_known_however_its_letters_are_composed(
    home: Path, path: str, folder: str
) -> None:
    (home / "caf\u00e9").mkdir()
    (home / "caf\u00e9" / "a.txt").write_bytes(b"cafe")
    if not (home / "cafe\u0301").exists():
        pytest.skip("the file system tells the two spellings apart")
    assert _read(path, folder).data == b"cafe"


def test_the_name_is_the_one_on_the_disk(home: Path) -> None:
    if not (home / "REPORTS").exists():
        pytest.skip("the file system tells the cases apart")
    assert _read("~/reports/A.TXT").name == "a.txt"
    assert _read("~/reports/SUB/B.pdf").name == "b.pdf"


def test_the_name_is_composed_however_the_disk_keeps_it(home: Path) -> None:
    (home / "reports" / "cafe\u0301.txt").write_bytes(b"cafe")
    assert _read("~/reports/cafe\u0301.txt").name == "caf\u00e9.txt"


@pytest.mark.parametrize("path", ["~/reports/{0}a.txt", "~/private/{0}a.txt"])
def test_a_path_longer_than_any_system_takes_is_refused_wherever_it_leads(
    home: Path, path: str
) -> None:
    said = _refused("invalid_value", path.format("x/" * 2100))
    assert "4096" in said and "x/x/" not in said


def test_a_path_is_measured_in_bytes(home: Path) -> None:
    longest = "~/reports" + "/" * (4096 - len("~/reportsa.txt")) + "a.txt"
    assert len(longest) == 4096
    assert _read(longest).data == b"hello"
    _refused("invalid_value", longest.replace("//", "///", 1))
    assert "4096" in _refused("invalid_value", "~/private/" + "\u00e9/" * 1400)


def test_a_path_outside_is_refused_alike_whatever_is_there(home: Path) -> None:
    private = home / "private"
    (private / "sub").mkdir()
    (private / "link.txt").symlink_to("key.txt")
    (private / "loop.txt").symlink_to("loop.txt")
    os.mkfifo(private / "pipe.txt")
    (home / "reports-2").mkdir()
    said = {
        _refused("forbidden", path).replace(repr(path), "PATH")
        for path in ("~/private/key.txt", "~/private/none.txt", "~/private/sub",
                     "~/private/link.txt", "~/private/loop.txt", "~/private/pipe.txt",
                     "~/private/.ssh/id_rsa", "~/private/none/none.txt", "~/reports-2/a.txt",
                     "~/private/key.txt/none.txt", "~/private/n\nn.txt", "/")
    }
    assert len(said) == 1


@pytest.mark.parametrize("path", ["/elsewhere/share/a.txt", "~/private/key.txt",
                                  "//elsewhere/a.txt", "~/reports-2/a.txt"])
def test_nothing_of_a_path_outside_is_asked_of_the_system(
    home: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """To look at one would mount a share, or wait for a server that is gone."""
    asked: list[str] = []

    def watched(real: Callable[..., object]) -> Callable[..., object]:
        def look(at: str | Path | int, *args: object, **named: object) -> object:
            asked.append(str(at))
            return real(at, *args, **named)
        return look

    for name in ("stat", "lstat", "readlink", "open", "scandir", "listdir"):
        monkeypatch.setattr(os, name, watched(getattr(os, name)))
    _refused("forbidden", path)
    monkeypatch.undo()

    assert asked, "the folders themselves are looked at"
    outside = os.path.dirname(path).replace("~", os.path.realpath(home)).replace("//", "/")
    assert [at for at in asked if at.replace("//", "/").startswith(outside)] == []


def test_a_path_through_a_link_that_is_no_name_of_the_folder_is_not_taken(home: Path) -> None:
    (home / "elsewhere").symlink_to("reports")
    outside = _refused("forbidden", "~/private/a.txt").replace("private", "elsewhere")
    assert _refused("forbidden", "~/elsewhere/a.txt") == outside


def test_the_folder_a_file_came_from_is_told_as_it_is_written(home: Path) -> None:
    (home / "linked").symlink_to("reports")
    for folders, told in ((("~/private", "~/reports"), "~/reports"),
                          (("~/linked",), "~/linked"),
                          (("~/reports", "~/reports/sub"), "~/reports/sub")):
        assert _read(home / "reports/sub/b.pdf", *folders).folder == told


# --- links ---


@pytest.mark.parametrize("target", ["key.txt", "none.txt"])
def test_a_link_out_of_the_folder_is_refused_and_does_not_say_where_it_leads(
    home: Path, target: str
) -> None:
    (home / "reports" / "link.txt").symlink_to(home / "private" / target)
    (home / "reports" / "out").symlink_to(home / "private")
    outside = _refused("forbidden", "~/private/key.txt").replace("private/key", "reports/link")
    assert _refused("forbidden", "~/reports/link.txt") == outside
    assert "private" not in _refused("forbidden", f"~/reports/out/{target}")


def test_a_link_put_in_place_of_the_file_is_not_followed(
    home: Path, at_open: Callable[..., None]
) -> None:
    target = home / "reports" / "a.txt"

    def swap() -> None:
        target.unlink()
        target.symlink_to(home / "private" / "key.txt")
    at_open("a.txt", swap)
    _refused("forbidden", target)
    assert target.is_symlink()


def test_a_link_put_in_place_of_a_folder_on_the_way_is_not_followed(
    home: Path, at_open: Callable[..., None]
) -> None:
    (home / "private" / "b.pdf").write_bytes(SECRET)
    sub = home / "reports" / "sub"

    def swap() -> None:
        sub.rename(home / "was")
        sub.symlink_to(home / "private")
    # Opened name by name, or the whole path at once: whichever comes.
    at_open("sub", swap)
    at_open("b.pdf", swap)
    _refused("forbidden", sub / "b.pdf")
    assert sub.is_symlink()


@pytest.mark.parametrize("by_link", [False, True])
def test_another_folder_put_in_place_of_the_one_named_is_not_read(
    home: Path, at_open: Callable[..., None], by_link: bool
) -> None:
    (home / "private" / "a.txt").write_bytes(SECRET)
    reports = home / "reports"

    def swap() -> None:
        reports.rename(home / "was")
        if by_link:
            reports.symlink_to(home / "private")
        else:
            (home / "private").rename(reports)
    at_open("reports", swap)
    at_open("a.txt", swap)
    _refused("forbidden", reports / "a.txt")
    assert (home / "was").exists()


def test_a_loop_of_links_is_refused(home: Path) -> None:
    (home / "reports" / "loop.txt").symlink_to("loop.txt")
    _refused("forbidden", "~/reports/loop.txt")


def test_a_second_hard_link_is_refused(home: Path) -> None:
    os.link(home / "private" / "key.txt", home / "reports" / "key.txt")
    assert "copy" in _refused("forbidden", "~/reports/key.txt")


# --- names ---


@pytest.mark.parametrize("name", [
    ".env", ".env.txt", ".ssh/a.txt", "sub/.git/a.txt",
    # A name HFS+ takes for the one without the character no one sees.
    "\u200c.ssh/a.txt", "\ufeff.env.txt", "\u202e\u200d.env.txt",
    # The character macOS takes for a dot on ExFAT.
    "\uf029env.txt", "\uf029git/a.txt", "sub/\u200d\uf029git/a.txt",
])
def test_a_hidden_name_is_refused(home: Path, name: str) -> None:
    said = _refused("forbidden", f"~/reports/{name}").replace(repr(name)[1:-1], "NAME")
    path = home / "reports" / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(SECRET)
    assert _refused("forbidden", path).replace(str(home), "~").replace(
        repr(name)[1:-1], "NAME") == said


@pytest.mark.parametrize("name", [
    "id_rsa", "txt", "a.", "a.txt ", "a.pem", "a.pdf.pem", "prod.env", "a.exe",
    # Notion takes this one, for a Keynote deck, and its page does not name it: a private
    # key goes by the same name.
    "a.key", "a.KEY",
])
def test_a_name_with_no_extension_of_notions_page_is_refused_unopened(
    home: Path, at_open: Callable[..., None], name: str
) -> None:
    (home / "reports" / name).write_bytes(SECRET)
    opened: list[str] = []
    at_open(name, lambda: opened.append(name))
    _refused("invalid_value", f"~/reports/{name}")
    assert not opened


@pytest.mark.parametrize(("code", "opened", "real"), [
    ("forbidden", "sub/b.pdf", "sub/.b.pdf"),
    ("forbidden", "sub", ".sub"),
    ("invalid_value", "sub/b.pdf", "sub/b.pem"),
])
def test_a_file_is_judged_by_the_name_the_system_knows_it_by(
    home: Path, once_open: Callable[..., None], code: str, opened: str, real: str
) -> None:
    """A file system may find a file by a name that is not its own. Here the two differ
    because the file, or its folder, is renamed once it is open."""
    reports = home / "reports"
    once_open("b.pdf", lambda: (reports / opened).rename(reports / real))
    _refused(code, "~/reports/sub/b.pdf")
    assert (reports / real).exists()


def test_the_name_the_system_knows_is_judged_before_a_byte_is_read(
    home: Path, once_open: Callable[..., None]
) -> None:
    """The file is hidden by its real name and too large to send: what is said first is
    the name, for the size is looked at only as the file is about to be read."""
    reports = home / "reports"
    (reports / "sub" / "b.pdf").write_bytes(bytes(LIMIT + 1))
    once_open("b.pdf", lambda: (reports / "sub/b.pdf").rename(reports / "sub/.b.pdf"))
    _refused("forbidden", "~/reports/sub/b.pdf")


def test_the_name_sent_is_the_one_the_system_knows_the_file_by(
    home: Path, once_open: Callable[..., None]
) -> None:
    reports = home / "reports"
    once_open("a.txt", lambda: (reports / "a.txt").rename(reports / "c.csv"))
    found = _read("~/reports/a.txt")
    assert (found.name, found.data) == ("c.csv", b"hello")


@pytest.mark.parametrize("to", ["{reports}/.hidden/deep/a.txt", "{reports}/sub/a.txt",
                                "{private}/a.txt"])
def test_a_file_moved_to_another_folder_as_it_was_opened_is_refused(
    home: Path, once_open: Callable[..., None], to: str
) -> None:
    """Judged by its last name alone, one moved under a hidden folder would go."""
    reports = home / "reports"
    (reports / ".hidden" / "deep").mkdir(parents=True)
    moved = to.format(reports=reports, private=home / "private")
    once_open("a.txt", lambda: (reports / "a.txt").rename(moved))
    said = _refused("forbidden", reports / "a.txt")
    assert "was moved as it was read: call again" in said and "hidden" not in said


@pytest.mark.usefixtures("told_by")
@pytest.mark.parametrize("since", ["replaced", "deleted", "deleted, with a link elsewhere"])
def test_a_file_that_is_gone_once_it_is_open_is_refused(
    home: Path, once_open: Callable[..., None], since: str
) -> None:
    path = home / "reports" / "a.txt"
    if since.endswith("elsewhere"):
        os.link(path, home / "private" / "a.txt")
    once_open("a.txt", path.unlink if since != "replaced"
              else lambda: os.replace(home / "private" / "key.txt", path))
    assert "was deleted or replaced as it was read: call again" in _refused("invalid_value", path)


@pytest.mark.usefixtures("told_by")
def test_a_file_deleted_once_its_name_is_told_is_refused(
    home: Path, once_told: Callable[..., None]
) -> None:
    path = home / "reports" / "a.txt"
    once_told(path.unlink)
    assert "was deleted or replaced as it was read: call again" in _refused("invalid_value", path)


@pytest.mark.usefixtures("told_by")
@pytest.mark.parametrize("moved", [True, False])
def test_a_file_rewritten_once_its_name_is_told_is_refused(
    home: Path, once_told: Callable[..., None], moved: bool
) -> None:
    """Moved out of the folder first, it would send what was never in it."""
    path = home / "reports" / "a.txt"

    def rewrite() -> None:
        (path.rename(home / "private" / "a.txt") if moved else path).write_bytes(SECRET)
    once_told(rewrite)
    assert "changed while it was read" in _refused("invalid_value", path)


@macos
def test_a_file_whose_name_the_system_does_not_tell_is_refused(home: Path) -> None:
    # Past the 1024 bytes macOS tells of a path; no call takes one so long at once.
    fd = os.open(home / "reports", os.O_RDONLY)
    for _ in range(6):
        os.mkdir("x" * 200, dir_fd=fd)
        below = os.open("x" * 200, os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = below
    os.close(os.open("a.txt", os.O_WRONLY | os.O_CREAT, dir_fd=fd))
    os.close(fd)
    said = _refused("invalid_value", f"~/reports/{'x' * 200}" + f"/{'x' * 200}" * 5 + "/a.txt")
    assert "does not tell the name" in said


@macos
def test_where_the_system_has_no_way_to_tell_the_name_is_the_one_asked_for(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delattr("fcntl.F_GETPATH")
    assert _read("~/reports/sub/b.pdf").name == "b.pdf"
    _refused("forbidden", "~/reports/.b.pdf")


def test_a_name_longer_than_notion_takes_is_refused(home: Path) -> None:
    long = "\u00e9" * (NAME_MAX_BYTES // 2) + ".txt"
    assert "900 bytes" in _refused("invalid_value", f"~/reports/{long}")


def test_a_name_of_all_the_bytes_notion_takes_is_let_through() -> None:
    name = "a" * (NAME_MAX_BYTES - 4) + ".txt"

    assert block_of(f"~/reports/{name}", [name]) == BLOCKS[".txt"]


@pytest.mark.parametrize("char", ["\n", "\r", "\x1b", "\x7f", "\u2028"])
def test_a_name_with_a_line_break_or_a_control_character_is_refused(
    home: Path, char: str
) -> None:
    (home / "reports" / f"a{char}b.txt").write_bytes(b"x")
    (home / "reports" / "link.txt").symlink_to(f"a{char}b.txt")
    assert char not in _refused("invalid_value", f"~/reports/a{char}b.txt")
    _refused("invalid_value", "~/reports/link.txt")


# --- what lies there ---


def test_a_pipe_a_socket_and_a_folder_are_refused_at_once(home: Path) -> None:
    os.mkfifo(home / "reports" / "pipe.txt")
    (home / "reports" / "folder.txt").mkdir()
    _refused("invalid_value", "~/reports/pipe.txt")
    _refused("forbidden", "~/reports/pipe.txt/a.txt")
    _refused("invalid_value", "~/reports/folder.txt")
    _refused("invalid_value", "~/reports")
    with tempfile.TemporaryDirectory(dir="/tmp") as short, socket.socket(socket.AF_UNIX) as bound:
        bound.bind(f"{short}/s.txt")
        _refused("invalid_value", f"{short}/s.txt", short)


def test_a_file_that_is_not_there_or_is_empty_is_refused(home: Path) -> None:
    (home / "reports" / "blank.txt").touch()  # a name that does not say so itself
    assert "is empty" in _refused("invalid_value", "~/reports/blank.txt")
    assert "No such file" in _refused("invalid_value", "~/reports/none.txt")
    _refused("forbidden", "~/reports/a.txt/b.txt")


@not_root
def test_a_file_or_a_folder_that_may_not_be_read_is_refused(home: Path) -> None:
    (home / "reports" / "a.txt").chmod(0)
    assert "Permission denied" in _refused("invalid_value", "~/reports/a.txt")
    sub = home / "reports" / "sub"
    for mode in (0o600, 0o000):
        sub.chmod(mode)
        try:
            assert "Permission denied" in _refused("invalid_value", "~/reports/sub/b.pdf")
        finally:
            sub.chmod(0o700)


@macos
@not_root
def test_a_file_an_acl_closes_is_refused(home: Path) -> None:
    subprocess.run(["/bin/chmod", "+a", "everyone deny read", str(home / "reports" / "a.txt")],
                   check=True)
    assert "Permission denied" in _refused("invalid_value", "~/reports/a.txt")


def test_a_file_icloud_has_not_brought_down_is_refused_unread(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.fstat

    class InTheCloud:
        def __init__(self, st: os.stat_result) -> None:
            self._st = st
            self.st_flags = 0x40000000 | getattr(st, "st_flags", 0)

        def __getattr__(self, name: str) -> object:
            return getattr(self._st, name)
    monkeypatch.setattr(os, "fstat", lambda fd: InTheCloud(real(fd)))
    assert "iCloud" in _refused("invalid_value", "~/reports/a.txt")


@pytest.mark.parametrize("change", ["grown", "cut", "rewritten"])
def test_a_file_that_changes_while_it_is_read_is_refused(
    home: Path, at_look: Callable[..., None], change: str
) -> None:
    path = home / "reports" / "a.txt"

    def write() -> None:
        path.write_bytes({"grown": b"hello and more", "cut": b"he", "rewritten": b"HELLO"}[change])
        os.utime(path, ns=(1, 1))
    at_look(write)
    assert "changed" in _refused("invalid_value", path)


@pytest.mark.usefixtures("told_by")
def test_a_file_replaced_while_it_is_read_is_the_one_that_was_opened(
    home: Path, at_look: Callable[..., None]
) -> None:
    path = home / "reports" / "a.txt"
    at_look(lambda: os.replace(home / "private" / "key.txt", path))
    assert _read(path).data == b"hello"
    assert path.read_bytes() == SECRET


# --- the extensions ---

# developers.notion.com/guides/data-apis/working-with-files-and-media, "Supported
# file types", as read on 2026-12-24: the extensions of each category.
PAGE = {
    "audio": "aac adts mid midi mp3 mpga m4a m4b mp4 oga ogg opus wav wma weba flac",
    "document": """pdf txt csv json js ts tsx py doc dot docx dotx xls xlt xla xlsx xltx ppt pot pps
        ppa pptx potx rtf md markdown html htm epub xml css odt ods odp ics yaml yml tsv zip gz
        gzip tar 7z bz2 rar""",
    "image": "gif heic jpeg jpg png svg tif tiff webp ico bmp avif apng",
    "video": "amv asf wmv avi f4v flv gifv m4v mp4 mkv webm mov qt mpeg ogv 3gp 3g2",
    "cad": "dwg dxf dwf rvt rfa fbx 3dm step stp iges igs stl obj 3mf gltf glb dae usdz",
}


def test_the_extensions_are_those_of_notions_page_each_with_its_block() -> None:
    block = {"document": "file", "cad": "file"}
    page = {f".{ext}": block.get(category, category)
            for category, extensions in PAGE.items() for ext in extensions.split()}
    # Of the audio and of the video both: the later, a video.
    assert page[".mp4"] == "video"
    assert page | {".pdf": "pdf"} == BLOCKS


def test_the_extension_is_read_in_any_case(home: Path) -> None:
    for name, block in (("c.JPG", "image"), ("d.PDF", "pdf"), ("e.Mp4", "video")):
        (home / "reports" / name).write_bytes(b"x")
        assert _read(f"~/reports/{name}").block == block
