"""A file of the user's disk, read to be sent to Notion.

The user names the folders files may come from (`upload_from` of a profile); an
agent names a file. The agent may have been told what to ask for by a text it
read, so nothing here trusts the path. What is checked is what is read: the
folder is opened and known by its device and inode, each name below it is opened
from the one above and never through a symbolic link, and the file is looked at
and read by that one descriptor. A link that stands in the path when the call
comes is resolved first, and what it leads to must lie in a folder named.

A path outside is refused in the same words whatever is there. Knows neither the
network nor MCP; runs as the user, in the MCP server: the daemon may read none
of their files.
"""

from __future__ import annotations

import errno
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
from typing import NamedTuple

from trove.profiles import Directory
from trove.write_base import Refused

# The longest name of a file Notion takes, its extension included.
NAME_MAX_BYTES = 900
# `SF_DATALESS` of macOS' sys/stat.h, which Python's `stat` lacks: the file is
# listed, and its bytes are still in iCloud.
_DATALESS = 0x40000000
# macOS shows what lies on its data volume under `/` and under this path too, and
# `realpath` turns neither into the other.
_DATA_VOLUME = "/System/Volumes/Data"
# In a file's name these end a line, control a terminal or are no character.
_NOT_IN_A_NAME = frozenset({"Cc", "Cs", "Zl", "Zp"})


class Kind(NamedTuple):
    """The MIME type a file is sent as, and the block that shows it."""

    mime: str
    block: str


# The one table of what Notion takes, by the block that shows it: extensions by MIME
# type. Both are the page's ("Supported file types" of
# developers.notion.com/guides/data-apis/working-with-files-and-media); it does not
# say which goes with which. An extension it names no fitting type for is sent as
# application/octet-stream: Notion then goes by the name. The page lists .mp4 as audio
# too: here it is a video.
_BY_BLOCK: Mapping[str, Mapping[str, str]] = {
    "audio": {
        "audio/aac": "aac adts",
        "audio/midi": "mid midi",
        "audio/mpeg": "mp3 mpga",
        "audio/mp4": "m4a m4b",
        "audio/ogg": "oga ogg opus",
        "audio/wav": "wav",
        "audio/x-ms-wma": "wma",
        "audio/webm": "weba",
        "audio/x-flac": "flac",
    },
    "image": {
        "image/gif": "gif",
        "image/heic": "heic",
        "image/jpeg": "jpeg jpg",
        "image/png": "png",
        "image/svg+xml": "svg",
        "image/tiff": "tif tiff",
        "image/webp": "webp",
        "image/vnd.microsoft.icon": "ico",
        "image/bmp": "bmp",
        "image/avif": "avif",
        "image/apng": "apng",
    },
    "video": {
        "video/x-amv": "amv",
        "video/x-ms-asf": "asf",
        "video/x-msvideo": "avi",
        "video/x-f4v": "f4v",
        "video/x-flv": "flv",
        "video/mp4": "mp4 m4v",
        "video/webm": "webm",
        "video/quicktime": "mov qt",
        "video/mpeg": "mpeg",
        "video/ogg": "ogv",
        "video/3gpp": "3gp",
        "video/3gpp2": "3g2",
        "application/octet-stream": "wmv gifv mkv",
    },
    "pdf": {"application/pdf": "pdf"},
    "file": {
        "text/plain": "txt",
        "text/csv": "csv",
        "application/json": "json",
        "text/javascript": "js",
        "application/typescript": "ts tsx",
        "text/x-python": "py",
        "application/msword": "doc dot",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.template": "dotx",
        "application/vnd.ms-excel": "xls xlt xla",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.template": "xltx",
        "application/vnd.ms-powerpoint": "ppt pot pps ppa",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
        "application/vnd.openxmlformats-officedocument.presentationml.template": "potx",
        "application/rtf": "rtf",
        "text/markdown": "md markdown",
        "text/html": "html htm",
        "application/epub+zip": "epub",
        "application/xml": "xml",
        "text/css": "css",
        "application/vnd.oasis.opendocument.text": "odt",
        "application/vnd.oasis.opendocument.spreadsheet": "ods",
        "application/vnd.oasis.opendocument.presentation": "odp",
        "text/calendar": "ics",
        "text/yaml": "yaml yml",
        "text/tab-separated-values": "tsv",
        "application/zip": "zip",
        "application/gzip": "gz gzip",
        "application/x-tar": "tar",
        "application/x-7z-compressed": "7z",
        "application/x-bzip2": "bz2",
        "application/vnd.rar": "rar",
        "image/vnd.dwg": "dwg",
        "image/vnd.dxf": "dxf",
        "model/vnd.dwf": "dwf",
        "application/vnd.autodesk.revit": "rvt rfa",
        "application/vnd.autodesk.fbx": "fbx",
        "application/vnd.mcneel.3dm": "3dm",
        "model/step": "step stp",
        "model/iges": "iges igs",
        "model/stl": "stl",
        "model/obj": "obj",
        "model/3mf": "3mf",
        "model/gltf+json": "gltf",
        "model/gltf-binary": "glb",
        "model/vnd.collada+xml": "dae",
        "model/vnd.usdz+zip": "usdz",
    },
}
TYPES: Mapping[str, Kind] = MappingProxyType({
    f".{extension}": Kind(mime, block)
    for block, by_mime in _BY_BLOCK.items()
    for mime, extensions in by_mime.items()
    for extension in extensions.split()
})


@dataclass(frozen=True)
class Upload:
    """A file as it was read: `name` without its folder, the MIME type it is sent as, the
    kind of block that shows it, the bytes and their sha256."""

    name: str
    mime: str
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
    if not _absolute(path):
        raise Refused("invalid_value", f"path {path!r} is no absolute path (nor one under ~/)")
    if ".." in path.split("/"):
        # Resolved, it would tell of the links outside the folders.
        raise Refused("invalid_value", f"path {path!r} goes up by '..': give it without")
    asked = Directory.of(path)
    depth, folder = max(
        ((depth, folder) for folder in allowed if (depth := folder.holds(asked)) is not None),
        key=lambda held: held[0], default=(0, None),
    )
    if folder is None:
        raise Refused("forbidden", f"{path!r} is in none of the folders the profile's "
                                   "upload_from names")
    parts = asked.path.parts
    kind = _kind(path, parts[depth:])
    try:
        fd = _opened(path, folder, Path(*parts[:depth]), parts[depth:])
        try:
            data = _bytes(path, fd, limit)
        finally:
            os.close(fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise Refused("forbidden", f"{path!r}: a name on the way to it is a symbolic link "
                                       "or no folder") from None
        raise Refused("invalid_value", f"{path!r} cannot be read: {exc.strerror}") from None
    return Upload(parts[-1], *kind, hashlib.sha256(data).hexdigest(), data)


def _absolute(spelled: str) -> bool:
    """Whether it is an absolute path or one under the caller's own `~`, and one the
    system can be asked for: no NUL in it, nor half a character."""
    try:
        spelled.encode()
    except UnicodeEncodeError:
        return False
    return spelled.startswith(("/", "~/")) and "\0" not in spelled


def _allowed(folders: Sequence[str]) -> list[Directory]:
    """The folders named; Refused where there is none, or where one of them is no
    absolute path or holds the home folder, whatever else is named beside it."""
    if not folders:
        raise Refused("forbidden", "the profile names no folder in upload_from: no file is "
                                   "read from this machine")
    homes = list(_homes())
    allowed = []
    for spelled in folders:
        if spelled != "~" and not _absolute(spelled):
            raise Refused("forbidden", f"upload_from names {spelled!r}, no absolute path (nor "
                                       "one under ~/)")
        folder = Directory.of(spelled)
        if any(folder.holds(home) is not None for home in homes):
            raise Refused("forbidden", f"upload_from names {spelled!r}, the home folder or one "
                                       "that holds it: name a folder inside it")
        allowed.append(folder)
    return allowed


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
    invisible characters, so they are passed over."""
    return next((c for c in name if unicodedata.category(c) != "Cf"), "") == "."


def _kind(path: str, names: Sequence[str]) -> Kind:
    """What the file is sent as, by its name, the last of `names` below the folder;
    Refused where one of them is hidden or the file's is none Notion takes."""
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
    kind = TYPES.get(os.path.splitext(name)[1].lower())
    if kind is None:
        raise Refused("invalid_value", f"{path!r}: the file's name ends in no extension Notion "
                                       "takes")
    return kind


def _opened(path: str, folder: Directory, at: Path, names: Sequence[str]) -> int:
    """A descriptor of the file `names` lead to from `folder`, which lies at `at`. The
    caller closes it."""
    fd = os.open(at, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != folder.key:
            raise Refused("forbidden", f"{path!r}: another folder was put in place of the one "
                                       "upload_from names")
        for left, name in enumerate(names, 1 - len(names)):
            # A pipe is opened at once, not when someone writes to it.
            flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if left else os.O_NONBLOCK)
            below = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = below
    except BaseException:
        os.close(fd)
        raise
    return fd


def _bytes(path: str, fd: int, limit: int) -> bytes:
    """All of the open file; Refused where it is no file to send, or changed meanwhile."""
    st = os.fstat(fd)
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
