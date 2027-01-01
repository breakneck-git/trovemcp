"""A file of the user's disk, read to be sent to Notion.

The user names the folders files may come from (`upload_from` of a profile); an
agent names a file. The agent may have been told what to ask for by a text it
read, so nothing here trusts the path. What is checked is what is read: the
folder is opened and known by its device and inode, each name below it is opened
from the one above and never through a symbolic link, and the file is looked at
and read by that one descriptor. Its name is asked for twice: as written, before
anything is opened, and as the system knows the open file, for a file system may
find a file by a name that is not its own. A link that stands in the path when the
call comes is resolved first, and what it leads to must lie in a folder named.

Before that the path is compared as it is written (`_may_lie`), and the system is asked
nothing of one that is under no folder named: a look alone may mount a share, or wait for
a server that is gone. So a link that lies elsewhere and leads into a folder is not taken.

A path outside is refused in the same words whatever is there. Knows neither the
network nor MCP. A file is read as the user, in the MCP server: the daemon may read
none of their files, and takes from here only what is told by a name: the block that
shows the file, and how long the name may be.
"""

from __future__ import annotations

import errno
import fcntl
import hashlib
import os
import pwd
import stat
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from trove.profiles import Directory, absolute
from trove.write_base import Refused

# The longest name of a file Notion takes, its extension included.
NAME_MAX_BYTES = 900
# And in a files property, in UTF-16 units (`write_base.units`): it uploads a file of a longer
# one, and refuses to put it there.
FIELD_NAME_MAX = 100
# The longest path asked about: Linux takes none longer, and macOS none of a quarter
# of it. The time it takes to resolve one grows with the square of its length.
_PATH_MAX_BYTES = 4096
# What `F_GETPATH` of macOS fills: `MAXPATHLEN`.
_GETPATH_BYTES = 1024
# What Linux puts after the name of an open file once the name is deleted or is another file's.
_NAME_GONE = " (deleted)"
# `SF_DATALESS` of macOS' sys/stat.h, which Python's `stat` lacks: the file is
# listed, and its bytes are still in iCloud.
_DATALESS = 0x40000000
# macOS shows what lies on its data volume under `/` and under this path too, and
# `realpath` turns neither into the other.
_DATA_VOLUME = "/System/Volumes/Data"
# In a file's name these end a line, control a terminal or are no character.
_NOT_IN_A_NAME = frozenset({"Cc", "Cs", "Zl", "Zp"})


# The one table of what may be sent: the extensions by the block that shows the file.
# They are those of "Supported file types" on Notion's page
# (developers.notion.com/guides/data-apis/working-with-files-and-media) and no other,
# whatever else Notion takes: it takes a private key named `.key` for a Keynote deck.
# The page lists mp4 as audio too: here it is a video.
_EXTENSIONS: Mapping[str, str] = {
    "audio": "aac adts mid midi mp3 mpga m4a m4b oga ogg opus wav wma weba flac",
    "image": "gif heic jpeg jpg png svg tif tiff webp ico bmp avif apng",
    "video": "amv asf wmv avi f4v flv gifv m4v mp4 mkv webm mov qt mpeg ogv 3gp 3g2",
    "pdf": "pdf",
    "file": """
        txt csv json js ts tsx py doc dot docx dotx xls xlt xla xlsx xltx ppt pot pps ppa pptx potx
        rtf md markdown html htm epub xml css odt ods odp ics yaml yml tsv
        zip gz gzip tar 7z bz2 rar
        dwg dxf dwf rvt rfa fbx 3dm step stp iges igs stl obj 3mf gltf glb dae usdz
    """,
}
BLOCKS: Mapping[str, str] = MappingProxyType({
    f".{extension}": block
    for block, extensions in _EXTENSIONS.items() for extension in extensions.split()
})


@dataclass(frozen=True)
class Upload:
    """A file as it was read: `name` without its folder, as the system knows the open file
    but composed (NFC), the kind of block that shows it, the bytes and their sha256;
    `folder`: the one it was read out of, as the user wrote it. On ExFAT and FAT32 macOS may
    know the file by the case it was asked for in, not the disk's."""

    name: str
    folder: str
    block: str
    sha256: str
    data: bytes = field(repr=False)

    @property
    def size(self) -> int:
        return len(self.data)


def read_upload(path: str, folders: Sequence[str], limit: int) -> Upload:
    """The file at `path`, absolute or under `~/`, of 1 to `limit` bytes, out of one of
    `folders`, as the user wrote them. Refused `forbidden` where it may not be read for
    an upload, `invalid_value` where it is no path or no file that can be sent."""
    allowed = _allowed(folders)
    if path == "~" or not _askable(path):
        raise Refused("invalid_value", f"path {path!r} is no absolute path (nor one under ~/)")
    if ".." in path.split("/"):
        # Resolved, it would tell of the links outside the folders.
        raise Refused("invalid_value", f"path {path!r} goes up by '..': give it without")
    if (length := len(path.encode())) > _PATH_MAX_BYTES:
        raise Refused("invalid_value", f"the path is {length} bytes; at most {_PATH_MAX_BYTES} "
                                       "are taken")
    named = list(zip(folders, allowed, strict=True))
    outside = Refused("forbidden", f"{path!r} is in none of the folders the profile's "
                                   "upload_from names: write the path as it is written there")
    if not any(_may_lie(path, spelled, folder) for spelled, folder in named):
        raise outside
    asked = Directory.of(path)
    holding = [(depth, spelled, folder) for spelled, folder in named
               if (depth := folder.holds(asked)) is not None]
    if not holding:
        raise outside
    depth, spelled, folder = max(holding, key=lambda held: held[0])
    parts = asked.path.parts
    names = parts[depth:]
    block_of(path, names)
    try:
        fd, at = _opened(path, folder, Path(*parts[:depth]), names)
        try:
            st = os.fstat(fd)  # before its name is told: what changes since is refused
            names = _known(path, fd, names, at)
            if os.fstat(fd).st_nlink == 0:  # macOS tells the name it had
                raise _gone(path)
            block = block_of(path, names)
            data = _bytes(path, fd, st, limit)
        finally:
            os.close(fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise Refused("forbidden", f"{path!r}: a name on the way to it is a symbolic link "
                                       "or no folder") from None
        raise Refused("invalid_value", f"{path!r} cannot be read: {exc.strerror}") from None
    return Upload(names[-1], spelled, block, hashlib.sha256(data).hexdigest(), data)


def _may_lie(path: str, spelled: str, folder: Directory) -> bool:
    """Whether `path` as it is written may be under the folder, as that is `spelled` or as it
    lies: by the loosest comparison a file system makes, and with nothing asked of it."""
    return _loose(path).startswith((_loose(spelled), _loose(str(folder.path))))


def _loose(path: str) -> str:
    """The path in one case and one normalization, from the root, macOS' data volume left out,
    ended by `/`."""
    whole = os.path.normpath(os.path.expanduser(path))
    whole = unicodedata.normalize("NFD", unicodedata.normalize("NFD", whole).casefold())
    whole = f"/{whole.strip('/')}/".removeprefix(f"{_DATA_VOLUME.casefold()}/")
    return f"/{whole.removeprefix('/')}"


def _askable(spelled: str) -> bool:
    """Whether it is an absolute path, and one the system can be asked for: no NUL in
    it, nor half a character."""
    try:
        spelled.encode()
    except UnicodeEncodeError:
        return False
    return absolute(spelled) and "\0" not in spelled


def _allowed(folders: Sequence[str]) -> list[Directory]:
    """The folders named; Refused where there is none, or where one of them is no
    absolute path or holds the home folder, whatever else is named beside it."""
    if not folders:
        raise Refused("forbidden", "the profile names no folder in upload_from: no file is "
                                   "read from this machine")
    homes = list(_homes())
    return [_folder(spelled, homes) for spelled in folders]


def _folder(spelled: str, homes: Sequence[Directory]) -> Directory:
    """A folder named; Refused where it is none to send from, whatever is there."""
    if not _askable(spelled):
        raise Refused("forbidden", f"upload_from names {spelled!r}, no absolute path (nor "
                                   "one under ~/)")
    folder = Directory.of(spelled)
    if any(folder.holds(home) is not None for home in homes):
        raise Refused("forbidden", f"upload_from names {spelled!r}, the home folder or one "
                                   "that holds it: name a folder inside it")
    return folder


def folder_problems(folders: Sequence[str]) -> Iterator[str]:
    """Why files cannot be sent from the folders named, a line each: one that is none to send
    from, which stops the others too, or one that is not there now or cannot be looked at."""
    homes = list(_homes())
    for spelled in folders:
        try:
            folder = _folder(spelled, homes)
        except Refused as exc:
            yield f"{exc.message}; until then attach_file sends nothing by this profile"
            continue
        why = "no folder is there now"
        try:
            if stat.S_ISDIR(os.stat(folder.path).st_mode):
                continue
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError as exc:
            why = f"it cannot be looked at ({exc.strerror})"
        yield f"upload_from names {spelled!r}: {why}, and attach_file sends nothing from it"


def _homes() -> Iterator[Directory]:
    """The user's home, by the environment and by the account, under each path it has."""
    spelled = ["~"]
    with suppress(KeyError):  # an account with no entry
        spelled.append(pwd.getpwuid(os.getuid()).pw_dir)
    for home in map(Directory.of, spelled):
        yield home
        yield Directory.of(f"{_DATA_VOLUME}{home.path}")


def _hidden(name: str) -> bool:
    """Whether the name begins with a dot. HFS+ takes a name for the one without its
    invisible characters, so they are passed over; on ExFAT macOS takes U+F029 for a dot."""
    return next((c for c in name if unicodedata.category(c) != "Cf"), "") in (".", "\uf029")


def block_of(path: str, names: Sequence[str]) -> str:
    """The kind of block that shows the file, by its name, the last of `names` below
    the folder; Refused where one of them is hidden or the file's is none that may be sent."""
    if not names:
        raise Refused("invalid_value", f"{path!r} is a folder")
    if any(map(_hidden, names)):
        raise Refused("forbidden", f"{path!r} is hidden: a name that begins with a dot, below "
                                   "the folder upload_from names")
    name = names[-1]
    if any(unicodedata.category(c) in _NOT_IN_A_NAME for c in name):
        raise Refused("invalid_value", f"{path!r}: the file's name holds a line break or a "
                                       "control character")
    if (length := len(name.encode())) > NAME_MAX_BYTES:
        raise Refused("invalid_value", f"{path!r}: the file's name is {length} bytes; Notion "
                                       f"takes at most {NAME_MAX_BYTES} bytes")
    block = BLOCKS.get(os.path.splitext(name)[1].lower())
    if block is None:
        raise Refused("invalid_value", f"{path!r}: the file's name ends in none of the "
                                       "extensions Notion's documentation lists")
    return block


def _opened(path: str, folder: Directory, at: Path, names: Sequence[str]
            ) -> tuple[int, Path | None]:
    """A descriptor of the file `names` lead to from `folder`, which lies at `at`, and the path
    the system knew that folder by (`_told`). The caller closes the descriptor."""
    fd = os.open(at, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != folder.key:
            raise Refused("forbidden", f"{path!r}: another folder was put in place of the one "
                                       "upload_from names")
        told = _told(path, fd)
        for left, name in enumerate(names, 1 - len(names)):
            # A pipe is opened at once, not when someone writes to it.
            flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if left else os.O_NONBLOCK)
            below = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = below
    except BaseException:
        os.close(fd)
        raise
    return fd, told


def _gone(path: str) -> Refused:
    return Refused("invalid_value", f"{path!r} was deleted or replaced as it was read: call again")


def _told(path: str, fd: int) -> Path | None:
    """The path the system knows the open file or folder by; None where it has no way to
    tell, Refused where it has one and does not tell."""
    getpath = getattr(fcntl, "F_GETPATH", None)  # macOS alone has it
    try:
        if getpath is not None:
            return Path(os.fsdecode(
                fcntl.fcntl(fd, getpath, bytes(_GETPATH_BYTES)).split(b"\0")[0]))
        with suppress(FileNotFoundError):  # no /proc
            return Path(os.readlink(f"/proc/self/fd/{fd}"))
    except FileNotFoundError:  # macOS, where another link to the file is left
        raise _gone(path) from None
    except OSError:
        raise Refused("invalid_value", f"{path!r}: the system does not tell the name of the "
                                       "file, as where its path is too long") from None
    return None


def _known(path: str, fd: int, names: Sequence[str], at: Path | None) -> tuple[str, ...]:
    """The names the system knows the open file by, composed (NFC): as many, from the
    last, as the `names` it was opened by from the folder the system knew as `at`. Those
    themselves where the system has no way to tell; Refused where the name is the file's no
    more, or what is above them is that folder no more: a folder on the way is judged by its
    name too."""
    told = _told(path, fd)
    if told is None or at is None:
        known = tuple(names)
    elif told.parts[:-len(names)] != at.parts:
        raise Refused("forbidden", f"{path!r} was moved as it was read: call again")
    elif told.name.endswith(_NAME_GONE):
        raise _gone(path)
    else:
        known = told.parts[-len(names):]
    return tuple(unicodedata.normalize("NFC", name) for name in known)


def _bytes(path: str, fd: int, st: os.stat_result, limit: int) -> bytes:
    """All of the open file, `st` as it was looked at before its name was asked for; Refused
    where it is no file to send, or changed since."""
    if not stat.S_ISREG(st.st_mode):
        raise Refused("invalid_value", f"{path!r} is no regular file")
    if st.st_nlink != 1:
        raise Refused("forbidden", f"{path!r} is one of {st.st_nlink} hard links to a file, which "
                                   "may lie elsewhere too: make a copy of it and send that")
    if getattr(st, "st_flags", 0) & _DATALESS:
        raise Refused("invalid_value", f"{path!r} is still in iCloud: download it to this "
                                       "machine first")
    if not 0 < st.st_size <= limit:
        raise Refused("invalid_value", f"{path!r} is {st.st_size} bytes; at most {limit} can be "
                                       "sent" if st.st_size else f"{path!r} is empty")
    with open(fd, "rb", closefd=False) as file:
        data = file.read(st.st_size + 1)
    now = os.fstat(fd)
    if (len(data), now.st_size, now.st_mtime_ns) != (st.st_size, st.st_size, st.st_mtime_ns):
        raise Refused("invalid_value", f"{path!r} changed while it was read: send it when it is "
                                       "whole")
    return data
