"""The profile file: who may write what.

```toml
[profiles.<name>]
comment = ["<collection>", "page:<id>", "*"]
write   = [...]
delete  = [...]
admin   = [...]
create_options = ["<collection>.<field>"]
upload_from = ["~/reports"]
roots   = ["/path/to/project", "~/project-clone"]
```

`comment` comments on pages and changes nothing; `write` changes pages and
comments too; `delete` moves pages to the trash and back, and nothing else;
`admin` holds every level. `create_options` names the select and multi_select
fields where a page write may make an option the schema lacks, as Notion does
with a new name; it is no level and gives no write of its own: the write still
needs `write` on the collection. Empty by default: a name the schema lacks is
refused. `upload_from` names the folders of the user's disk a file may be sent to
Notion from (`attach_file`), and gives no write of its own either; empty by default:
no file is read. `roots` are the directories whose sessions write by the profile when
the launcher names none (`write_access.choose`). Of both the file checks only how they
are written: whose `~` it is, the server alone knows. One directory of `roots` belongs
to one profile: named in two, it gives no session a profile by its roots
(`twice_named`). Which levels include which is `INCLUDED_BY`; the level each operation
needs is `OP_LEVEL`, read by the daemon to decide and by the MCP server to offer its
tools.

Every key is checked: a key, a level or a collection the file does not know is
an error, and so is a file that does not parse. Read only by permission: a
profile has no level it does not name. The daemon decides by this file and
reads it again whenever its mtime, size or inode moves; a broken file refuses
every write until it is mended, for the version before it may have been wider.
The MCP server reads it with the same code.
"""

from __future__ import annotations

import hashlib
import logging
import os
import stat
import sys
import threading
import tomllib
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from trove.errors import ConfigInvalid
from trove.naming import spelled

log = logging.getLogger("trove.profiles")

LEVELS = ("comment", "write", "delete", "admin")
# The levels that hold each level as well: a scope of one of them is a scope of it.
INCLUDED_BY: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "comment": ("write", "admin"),
    "write": ("admin",),
    "delete": ("admin",),
    "admin": (),
})
# The level each operation on Notion needs. `revert` is not here: it takes the
# level of the reverse it carries out. `delete_blocks` needs more where the blocks
# hold a page or a database (`TRASH_LEVEL`).
OP_LEVEL: Mapping[str, str] = MappingProxyType({
    "add_comment": "comment",
    "update_page": "write", "update_page_destructive": "write", "create_page": "write", "append_body": "write",
    "replace_body": "write", "update_block": "write", "delete_blocks": "write",
    "apply_template": "write", "apply_template_destructive": "write", "attach_file": "write",
    "trash_page": "delete", "restore_page": "delete",
    **{op: "admin" for op in (
        "update_schema", "update_schema_destructive", "update_database", "create_database",
        "trash_database", "restore_database", "list_views", "create_view", "update_view",
        "delete_view", "move_page",
    )},
})
# The level that trashes each kind of block that is a page or a database of its
# own, as `trash_page` and `trash_database` do: a block sent to the trash takes
# with it those it holds.
TRASH_LEVEL: Mapping[str, str] = MappingProxyType({
    "child_page": "delete", "child_database": "admin",
})
# The levels whose operations have a reverse: `revert` is offered at them. A
# comment has none. The daemon checks it against its table of reverses.
REVERT_LEVELS = ("write", "delete", "admin")
ALL = "*"
PAGE_PREFIX = "page:"
ROOTS = "roots"
CREATE_OPTIONS = "create_options"
UPLOAD_FROM = "upload_from"
# The one table of the file, and the keys of each profile in it.
TABLE = "profiles"
PROFILE_KEYS = (*LEVELS, CREATE_OPTIONS, UPLOAD_FROM, ROOTS)


def trash_level(kinds: Collection[str]) -> str:
    """The level a trash of blocks needs that takes with it blocks of `kinds`
    (keys of `TRASH_LEVEL`): the strongest of theirs; with none, `write`."""
    return max(("write", *(TRASH_LEVEL[kind] for kind in kinds)), key=LEVELS.index)


@dataclass(frozen=True)
class Profile:
    name: str
    comment: tuple[str, ...] = ()
    write: tuple[str, ...] = ()
    delete: tuple[str, ...] = ()
    admin: tuple[str, ...] = ()
    # As written: absolute or under `~`, resolved where they are matched.
    roots: tuple[str, ...] = ()
    # (collection, field) pairs of `create_options`.
    create_options: tuple[tuple[str, str], ...] = ()
    # As written, as `roots` are: the MCP server resolves them (`upload_files`).
    upload_from: tuple[str, ...] = ()

    def option_fields(self, collection: str) -> frozenset[str]:
        """The fields of `collection` where a write may make a new option."""
        return frozenset(f for c, f in self.create_options if c == collection)

    def scopes(self, level: str) -> tuple[str, ...]:
        """Where the profile holds `level`: named for it, or for a level that
        includes it (`INCLUDED_BY`)."""
        scopes: list[str] = []
        for held in (level, *INCLUDED_BY[level]):
            scopes.extend(s for s in getattr(self, held) if s not in scopes)
        return tuple(scopes)

    def covers(self, level: str, collection: str) -> bool:
        """Whether the profile holds `level` on the pages of `collection`: named, or
        `*`. A `page:<id>` is pages outside databases only, never a collection's
        rows."""
        scopes = self.scopes(level)
        return collection in scopes or ALL in scopes


def parsed_toml(text: str, where: str) -> dict[str, Any]:
    """The tables of a file a user writes; ConfigInvalid where it is no TOML, or holds a
    number of more digits than Python reads."""
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigInvalid(where, str(exc)) from None
    except ValueError:  # tomllib lets that of `int` through as it is
        raise ConfigInvalid(where, "a number in it has more than "
                            f"{sys.get_int_max_str_digits()} digits") from None


def parse(text: str, known: Collection[str], where: str) -> Mapping[str, Profile]:
    """The profiles of a file's text; ConfigInvalid names what is wrong."""
    raw = parsed_toml(text, where)
    for key in raw:
        if key != TABLE:
            raise ConfigInvalid(where, f"the file has no table {key!r}; known: {TABLE}")
    table = raw.get(TABLE, {})
    if not isinstance(table, dict):
        raise ConfigInvalid(where, "profiles must be written as [profiles.<name>]")
    profiles: dict[str, Profile] = {}
    for name, entry in table.items():
        label = f"[profiles.{name}]"
        if not isinstance(entry, dict):
            raise ConfigInvalid(where, f"{label} must be a table")
        for key in entry:
            if key not in PROFILE_KEYS:
                raise ConfigInvalid(
                    where, f"{label} has no key {key!r}; known: {', '.join(PROFILE_KEYS)}"
                )
        levels = {level: _scopes(entry.get(level, []), label, level, known, where)
                  for level in LEVELS}
        options = _option_fields(entry.get(CREATE_OPTIONS, []), label, known, where)
        roots, upload_from = (_directories(entry.get(key, []), label, key, where)
                              for key in (ROOTS, UPLOAD_FROM))
        profiles[name] = Profile(name=name, **levels, create_options=options, roots=roots,
                                 upload_from=upload_from)
    return MappingProxyType(profiles)


def strings(value: object, what: str, where: str, of: str = "strings") -> tuple[str, ...]:
    """A list of strings of a config. A bare string is refused: tuple("Done") is four letters.
    `what` names the key in the refusal, `of` what its strings are."""
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigInvalid(where, f"{what} must be a list of {of}")
    return tuple(value)


def _scopes(
    value: Any, label: str, level: str, known: Collection[str], where: str
) -> tuple[str, ...]:
    scopes: list[str] = []
    for scope in strings(value, f"{label} {level}", where):
        if scope == ALL:
            scopes.append(scope)
            continue
        if scope.startswith(PAGE_PREFIX):
            if not scope[len(PAGE_PREFIX):].strip():
                raise ConfigInvalid(where, f"{label} {level} {scope!r} names no page")
            scopes.append(scope)
            continue
        if spelled(scope) not in known:
            raise ConfigInvalid(
                where,
                f"{label} {level} names {scope!r}, which is no collection; "
                f"known: {', '.join(sorted(known))}",
            )
        scopes.append(spelled(scope))
    return tuple(scopes)


def _option_fields(
    value: Any, label: str, known: Collection[str], where: str
) -> tuple[tuple[str, str], ...]:
    """`create_options` as (collection, field) pairs. No collection's name holds a dot
    (`naming.is_name`), so the first one ends it. The field is left as written: it is a
    name of Notion's, compared as Notion spells it."""
    pairs: list[tuple[str, str]] = []
    for entry in strings(value, f"{label} {CREATE_OPTIONS}", where):
        collection, _, field_name = entry.partition(".")
        if not collection or not field_name or entry.endswith("."):
            raise ConfigInvalid(
                where, f"{label} {CREATE_OPTIONS} {entry!r} is not <collection>.<field>"
            )
        if spelled(collection) not in known:
            raise ConfigInvalid(
                where,
                f"{label} {CREATE_OPTIONS} {entry!r} names no collection; "
                f"known: {', '.join(sorted(known))}",
            )
        pairs.append((spelled(collection), field_name))
    return tuple(pairs)


@dataclass(frozen=True)
class Directory:
    """A directory as the file system knows it: `path` with `~` expanded and
    symlinks, `..` and a trailing `/` resolved; `key` its device and inode when
    it exists, else that path. Two spellings the file system takes for one
    directory — in another case or another Unicode normalization where it is
    blind to them — share the key. Read as whoever calls it, under their home:
    only the MCP server does (`twice_named`, `write_access.choose`), never the
    parse the daemon shares."""

    path: Path
    key: tuple[int, int] | Path

    @classmethod
    def of(cls, spelling: str) -> Directory:
        path = Path(os.path.realpath(os.path.expanduser(spelling)))
        return cls(path, _key(path))

    def holds(self, other: Directory) -> int | None:
        """How deep in `other`'s path this directory is, counted in `other`'s
        own parts — the length of its ancestor that is this directory; None when
        `other` is neither this directory nor lies in it. Counted on `other`, not
        on this spelling: one directory has paths of different lengths (a macOS
        firmlink), and the session's path is the one ruler every root shares."""
        for above in (other.path, *other.path.parents):
            if _key(above) == self.key or above == self.path:
                return len(above.parts)
        return None


def _key(path: Path) -> tuple[int, int] | Path:
    try:
        st = os.stat(path)
    except OSError:
        return path
    return (st.st_dev, st.st_ino)


def twice_named(profiles: Mapping[str, Profile]) -> tuple[tuple[str, str], tuple[str, str]] | None:
    """The first directory in the file's order that two profiles name, as
    (profile, root as written) of the earlier and of the later; None when no
    directory is named twice."""
    owners: dict[tuple[int, int] | Path, tuple[str, str]] = {}
    for profile in profiles.values():
        for root in profile.roots:
            key = Directory.of(root).key
            owner = owners.get(key)
            if owner is not None and owner[0] != profile.name:
                return owner, (profile.name, root)
            owners.setdefault(key, (profile.name, root))
    return None


def absolute(spelling: str) -> bool:
    """Whether a path is one that means the same wherever it is read from: from the
    root, or from the reader's own `~`."""
    return spelling == "~" or spelling.startswith(("/", "~/"))


def _directories(value: Any, label: str, key: str, where: str) -> tuple[str, ...]:
    paths = strings(value, f"{label} {key}", where)
    for path in paths:
        if not absolute(path):
            raise ConfigInvalid(
                where, f"{label} {key} {path!r} is not an absolute path (nor one under ~)"
            )
    return paths


@dataclass(frozen=True)
class Loaded:
    """The file at `path` as last read: its profiles, or why it cannot be used;
    and the sha256 of the bytes read (None when nothing could be read); `owner`,
    the uid that owns the file (None when it could not be looked at)."""

    path: str
    profiles: Mapping[str, Profile] | None
    sha: str | None
    error: str | None
    owner: int | None = None

    def usable(self) -> Mapping[str, Profile]:
        """The profiles; ConfigInvalid when the file is broken."""
        if self.profiles is None:
            raise ConfigInvalid(self.path, self.error or "unreadable")
        return self.profiles

    def profile(self, name: str) -> Profile:
        """The named profile; ConfigInvalid when the file is broken or lacks it."""
        profiles = self.usable()
        found = profiles.get(name)
        if found is None:
            raise ConfigInvalid(
                self.path,
                f"no profile {name!r}; known: {', '.join(sorted(profiles)) or 'none'}",
            )
        return found


class ProfileStore:
    """The profile file at `path`, read again whenever it or the set of collections
    changes. `known` gives the collections as they are now: one the sync discovers
    after the start may be named at once."""

    def __init__(self, path: Path, known: Callable[[], Collection[str]]) -> None:
        self._path = Path(path)
        self._known = known
        self._lock = threading.Lock()
        self._stamp: _Stamp | None = None
        self._loaded: Loaded | None = None

    def load(self) -> Loaded:
        """The file as it is now: read again when its `_stamp` moved."""
        with self._lock:
            try:
                st = os.stat(self._path)
            except OSError as exc:
                self._stamp = None
                self._loaded = Loaded(str(self._path), None, None, exc.strerror or str(exc))
                return self._loaded
            known = frozenset(self._known())
            around = _walk(self._path)
            if self._loaded is not None and _stamp(st, known, around) == self._stamp:
                return self._loaded
            # The stamp is of the file read: another put at the path since the
            # look at it, then taken away, is not taken for the one read.
            self._loaded, read = self._read(known, st, around)
            self._stamp = _stamp(read, known, around)
            if self._loaded.error is not None:
                # Read again only when the file or the collections moved: once each.
                # A profile naming a collection renamed away or excluded lands here.
                log.error("profiles %s cannot be used: %s", self._path, self._loaded.error)
            return self._loaded

    def _read(self, known: frozenset[str], seen: os.stat_result, around: _Around,
              ) -> tuple[Loaded, os.stat_result]:
        """The bytes, their owner, their mode and the stat they are stamped by, from
        one open file: another put at the path since it was looked at cannot give
        one of them. `seen` is told for a file that cannot be read. A file others
        may write, or put another in the place of (`_loose`), is not used: whoever
        may gives themself any profile. `around` is the links of its path (`_walk`)."""
        try:
            with self._path.open("rb") as file:
                st = os.fstat(file.fileno())
                data = file.read()
        except OSError as exc:
            return Loaded(str(self._path), None, None, exc.strerror or str(exc),
                          seen.st_uid), seen
        owner = st.st_uid
        sha = hashlib.sha256(data).hexdigest()
        loose = _loose(Path(os.path.realpath(self._path)), st.st_mode, around)
        if loose is not None:
            return Loaded(str(self._path), None, sha, loose, owner), st
        try:
            text = data.decode("utf-8")
            profiles = parse(text, known, str(self._path))
        except UnicodeDecodeError:
            return Loaded(str(self._path), None, sha, "not UTF-8", owner), st
        except ConfigInvalid as exc:
            return Loaded(str(self._path), None, sha, exc.reason, owner), st
        return Loaded(str(self._path), profiles, sha, None, owner), st


# The links of the path of the profile file as walked (`_walk`): each with the
# directory it lies in, both with their mode and owner; and whether the walk gave up
# on too many symbolic links.
_Link = tuple[str, int, int]
_Around = tuple[tuple[tuple[_Link, _Link], ...], bool]
_Stamp = tuple[int, int, int, int, int, _Around, frozenset[str]]

# As the kernel's ELOOP: more symbolic links than this on the way is a loop.
MAX_LINKS = 40


def _stamp(st: os.stat_result, known: frozenset[str], around: _Around) -> _Stamp:
    """What, moved, has the file read again: mtime, ctime (a write whose mtime was
    put back, of the same size, moves it; no call sets it; a chmod moves it too),
    size, inode, owner (a chown leaves the mtime as it was), the links of its path
    with their modes and owners, and the collections."""
    return (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino, st.st_uid, around, known)


# The look at one link of the path, a link itself not followed.
_lstat = os.lstat


def _walk(path: Path) -> _Around:
    """The path walked one link at a time, as ssh does: from the root (a relative
    path from the working directory), each link looked at where it lies; a symbolic
    link is walked on from its target, a relative one from the link's directory.
    Every directory passed through is told, those of links on the way too: whoever
    may put another in the place of any link chooses the file. Up to the first link
    that cannot be looked at (opening the file then tells why)."""
    todo = list(Path(os.path.join(os.getcwd(), path)).parts[1:])
    here = "/"
    try:
        here_st = _lstat(here)
    except OSError:
        return (), False
    steps: list[tuple[_Link, _Link]] = []
    links = 0
    while todo:
        name = todo.pop(0)
        if name in ("", "."):
            continue
        if name == "..":
            # `here` holds no symbolic link: its parent is the one by name.
            here = os.path.dirname(here)
            try:
                here_st = _lstat(here)
            except OSError:
                break
            continue
        at = os.path.join(here, name)
        try:
            st = _lstat(at)
        except OSError:
            break
        steps.append(((here, here_st.st_mode, here_st.st_uid), (at, st.st_mode, st.st_uid)))
        if not stat.S_ISLNK(st.st_mode):
            here, here_st = at, st
            continue
        links += 1
        if links > MAX_LINKS:
            return tuple(steps), True
        try:
            target = Path(os.readlink(at))
        except OSError:
            break
        parts = list(target.parts)
        if target.is_absolute():
            here, parts = "/", parts[1:]
            try:
                here_st = _lstat(here)
            except OSError:
                break
        todo = parts + todo
    return tuple(steps), False


def _loose(path: Path, mode: int, around: _Around) -> str | None:
    """Why the profile file at `path` (links followed), of `mode`, may be written by
    others than its owner, or have another put in its place, by the links of its
    path `around` (`_walk`), as ssh's StrictModes judges them; None when it may not.
    The file is writable by its group or by all; or a directory a link of the walk
    lies in is, and has no sticky bit; or it has, and the link belongs to none of
    root, the account this process runs as and the directory's owner. The refusal
    advises the owners any reader takes: `trove-sync` and the server may run as two
    accounts. Where no one but its owner may write a directory, the owner of what lies
    in it is not looked at. A walk with more than `MAX_LINKS` symbolic links is a loop."""
    if mode & (stat.S_IWGRP | stat.S_IWOTH):
        return _open_to_others(Path(path), mode)
    steps, too_many = around
    if too_many:
        return (f"more than {MAX_LINKS} symbolic links on the way to it: "
                f"point the path at the file itself")
    for (where, of, owner), (inside, _mode, inside_owner) in steps:
        if not of & (stat.S_IWGRP | stat.S_IWOTH):
            continue
        if not of & stat.S_ISVTX:
            return _open_to_others(Path(where), of)
        if inside_owner not in (0, os.getuid(), owner):
            return (f"{inside} is owned by uid {inside_owner} in {where}, which others "
                    f"may write (mode {stat.S_IMODE(of):04o}): chown it to root or "
                    f"to the owner of {where}, or run chmod g-w,o-w {where} (with no "
                    f"[write.accounts] only the owner of the profile file writes)")
    return None


def _open_to_others(path: Path, mode: int) -> str:
    return (f"{path} may be written by others (mode {stat.S_IMODE(mode):04o}): "
            f"run chmod g-w,o-w {path}")
