"""A file of the user's disk is read for an upload only out of a folder they named.

Everything here is done on a real file system. What another process does between
two steps is really done, at the moment the module under test opens a name or has
looked at the file (`at_open`, `at_look`); the one thing faked is the flag of a
file iCloud keeps in the cloud, which no user can set.
"""

from __future__ import annotations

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
from pathlib import Path

import pytest

from trove.upload_files import NAME_MAX_BYTES, TYPES, Upload, read_upload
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
def at_look(monkeypatch: pytest.MonkeyPatch) -> Callable[[Callable[[], object]], None]:
    """`at_look(do)`: `do` runs once, right after the open file was looked at."""
    real = os.fstat

    def plan(do: Callable[[], object]) -> None:
        def fstat(fd: int) -> os.stat_result:
            st = real(fd)
            if stat.S_ISREG(st.st_mode):
                monkeypatch.setattr(os, "fstat", real)
                do()
            return st
        monkeypatch.setattr(os, "fstat", fstat)
    return plan


@pytest.fixture(autouse=True)
def _no_descriptor_is_left() -> Iterator[None]:
    """Whatever a test ends in, each descriptor opened in it is closed."""
    before = sorted(os.listdir("/dev/fd"))
    yield
    assert sorted(os.listdir("/dev/fd")) == before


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
    assert (found.mime, found.block) == ("text/plain", "file")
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
    ".env.txt", ".ssh/a.txt", "sub/.git/a.txt",
    # A name HFS+ takes for the one without the character no one sees.
    "\u200c.ssh/a.txt", "\ufeff.env.txt", "\u202e\u200d.env.txt",
])
def test_a_hidden_name_is_refused(home: Path, name: str) -> None:
    said = _refused("forbidden", f"~/reports/{name}").replace(repr(name)[1:-1], "NAME")
    path = home / "reports" / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(SECRET)
    assert _refused("forbidden", path).replace(str(home), "~").replace(
        repr(name)[1:-1], "NAME") == said


@pytest.mark.parametrize("name", ["id_rsa", "a.pem", "a.key", "a.exe", "a.", "a.txt ", "txt"])
def test_a_name_with_no_type_notion_takes_is_refused(home: Path, name: str) -> None:
    (home / "reports" / name).write_bytes(SECRET)
    _refused("invalid_value", f"~/reports/{name}")


def test_a_name_longer_than_notion_takes_is_refused(home: Path) -> None:
    long = "\u00e9" * (NAME_MAX_BYTES // 2) + ".txt"
    assert "900 bytes" in _refused("invalid_value", f"~/reports/{long}")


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
    (home / "reports" / "empty.txt").touch()
    assert "empty" in _refused("invalid_value", "~/reports/empty.txt")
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


def test_a_file_replaced_while_it_is_read_is_the_one_that_was_opened(
    home: Path, at_look: Callable[..., None]
) -> None:
    path = home / "reports" / "a.txt"
    at_look(lambda: os.replace(home / "private" / "key.txt", path))
    assert _read(path).data == b"hello"
    assert path.read_bytes() == SECRET


# --- the types ---

# developers.notion.com/guides/data-apis/working-with-files-and-media, "Supported
# file types", as read on 2026-12-24: each category's extensions and MIME types.
PAGE = {
    "audio": (
        "aac adts mid midi mp3 mpga m4a m4b mp4 oga ogg opus wav wma weba flac",
        """audio/aac audio/midi audio/mpeg audio/mp4 audio/ogg audio/wav audio/x-ms-wma
        audio/webm audio/x-flac""",
    ),
    "document": (
        """pdf txt csv json js ts tsx py doc dot docx dotx xls xlt xla xlsx xltx ppt pot pps ppa
        pptx potx rtf md markdown html htm epub xml css odt ods odp ics yaml yml tsv zip gz
        gzip tar 7z bz2 rar""",
        """application/pdf text/plain text/csv application/csv application/json
        application/javascript text/javascript application/typescript text/x-python
        application/msword
        application/vnd.openxmlformats-officedocument.wordprocessingml.document
        application/vnd.openxmlformats-officedocument.wordprocessingml.template
        application/vnd.ms-excel
        application/vnd.openxmlformats-officedocument.spreadsheetml.sheet
        application/vnd.openxmlformats-officedocument.spreadsheetml.template
        application/vnd.ms-powerpoint
        application/vnd.openxmlformats-officedocument.presentationml.presentation
        application/vnd.openxmlformats-officedocument.presentationml.template application/rtf
        text/markdown text/html application/epub+zip text/xml application/xml text/css
        application/vnd.oasis.opendocument.text application/vnd.oasis.opendocument.spreadsheet
        application/vnd.oasis.opendocument.presentation text/calendar text/yaml
        text/tab-separated-values application/zip application/gzip application/x-tar
        application/x-7z-compressed application/x-bzip2 application/vnd.rar""",
    ),
    "image": (
        "gif heic jpeg jpg png svg tif tiff webp ico bmp avif apng",
        """image/gif image/heic image/jpeg image/png image/svg+xml image/tiff image/webp
        image/vnd.microsoft.icon image/bmp image/avif image/apng""",
    ),
    "video": (
        "amv asf wmv avi f4v flv gifv m4v mp4 mkv webm mov qt mpeg ogv 3gp 3g2",
        """video/x-amv video/x-ms-asf video/x-msvideo video/x-f4v video/x-flv video/mp4
        application/mp4 video/webm video/quicktime video/mpeg video/ogg video/3gpp video/3gpp2""",
    ),
    "cad": (
        "dwg dxf dwf rvt rfa fbx 3dm step stp iges igs stl obj 3mf gltf glb dae usdz",
        """image/vnd.dwg image/vnd.dxf model/vnd.dwf application/vnd.autodesk.revit
        application/vnd.autodesk.fbx application/vnd.mcneel.3dm model/step model/iges
        model/stl model/obj model/3mf model/gltf+json model/gltf-binary model/vnd.collada+xml
        model/vnd.usdz+zip""",
    ),
}
# The page names no type for these: the general one, by which Notion goes by the name.
UNTYPED = {".wmv", ".gifv", ".mkv"}


def test_the_types_are_those_of_notions_page() -> None:
    assert set(TYPES) == {f".{ext}" for exts, _ in PAGE.values() for ext in exts.split()}
    for category, (exts, mimes) in PAGE.items():
        for ext in (f".{ext}" for ext in exts.split()):
            if (category, ext) == ("audio", ".mp4"):
                continue  # of two categories: a video
            kind = TYPES[ext]
            assert kind.block == {"document": "file", "cad": "file"}.get(category, category) or (
                (ext, kind.block) == (".pdf", "pdf")), ext
            if ext in UNTYPED:
                assert kind.mime == "application/octet-stream"
            else:
                assert kind.mime in mimes.split(), ext


def test_the_extension_is_read_in_any_case(home: Path) -> None:
    (home / "reports" / "c.JPG").write_bytes(b"x")
    assert _read("~/reports/c.JPG").block == "image"
