"""What a client of the MCP server may write, and the way its writes go.

The server holds no token and writes no database. A write is one JSON line to
the daemon's socket and one JSON line back; the daemon decides by the profile
file. The server reads the same file, by the same code, only to know which
tools to offer: a list the client holds that is out of date costs it a refusal
and nothing more.

The launcher may name the profile in `TROVE_PROFILE`; otherwise each write
call's directories — the MCP roots its client names with that call, or the
server's working directory for a client that names none — pick the profile
whose `roots` they lie under (`choose`). The list offers then what the
profiles with roots allow at most; the call learns its own. The caller is
`TROVE_CALLER` as it is, or else the profile's name, `@`, and the call's
directory. No profile is read only: a write is refused here, before the socket.

`attach_file` sends a file of the user's disk: the server, which runs as the user, reads
it, out of a folder `upload_from` of the call's profile names (`send_file`), and sends its
bytes once the daemon, told what the file is, asks for them.

A read of Notion live — `read_body`, `list_comments`, `list_templates`, level read —
goes through the same socket, profile or not: the daemon holds the token. It
needs only `[write]` in trove.toml, which names the socket.
"""

from __future__ import annotations

import json
import socket
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import unquote, urlsplit

from trove.errors import (
    ConfigInvalid,
    DatabaseBusy,
    DatabaseNotHeld,
    DatabaseNotReadable,
    DatabaseSchema,
    DatabaseUnreadable,
    TroveError,
)
from trove.profiles import (
    LEVELS,
    OP_LEVEL,
    REVERT_LEVELS,
    Directory,
    Profile,
    ProfileStore,
    twice_named,
)
from trove.settings import Settings
from trove.tool_names import INSPECT_SYNC, LIST_WRITES
from trove.upload_files import folder_problems, read_upload
from trove.write_base import (
    Refused,
)
from trove.write_protocol import (
    ANSWER_TIMEOUT_S,
    CHECK,
    CHECK_ANSWER_S,
    GO,
    LATE_IN_FILES,
    MAX_ANSWER,
    MAX_REQUEST,
    READ_KEYS,
    READ_OPS,
    SECOND_COMMENT,
    SECOND_PAGE,
    UPLOAD_MAX,
    json_line,
    look_first,
    no_operation,
    request_line,
    takes_no,
)

PROFILE_ENV = "TROVE_PROFILE"
CALLER_ENV = "TROVE_CALLER"

# The tools each level of a profile offers: the operations of that level, by the
# table the daemon decides by; `revert` at the levels that have a reverse. It
# takes the level of the reverse it carries out, which the daemon checks.
LEVEL_TOOLS: Mapping[str, tuple[str, ...]] = {
    level: (*(op for op, needs in OP_LEVEL.items() if needs == level),
            *(("revert",) if level in REVERT_LEVELS else ()))
    for level in LEVELS
}
WRITE_TOOLS = frozenset(name for names in LEVEL_TOOLS.values() for name in names)
# A database the server starts on and answers each call with: its schema is not
# one read here, the sync does not hold the file, this account has no right to it, it is
# busy, or SQLite cannot read it: damage, a full disk. No file stops the server at start.
_NOT_READ_NOW = (DatabaseSchema, DatabaseNotHeld, DatabaseNotReadable, DatabaseBusy,
                 DatabaseUnreadable)



Reason = Literal[
    "env", "root", "conflict", "no_match", "roots_unavailable", "config_invalid", "per_call",
]

# The roots of the write call being made (None: they did not come), set by the
# server around that call (`Access.calling`).
_CALL_ROOTS: ContextVar[list[str] | None] = ContextVar("trove_call_roots", default=None)


@dataclass(frozen=True)
class Choice:
    """The profile a session writes by and why: `env` (the launcher named it),
    `root` (a root of the session lies under the profile's roots), or no profile
    for `conflict` (roots under two profiles, or one directory two profiles
    name: `detail` says which), `no_match`, `roots_unavailable`,
    `config_invalid` (the profile file cannot be used now) or `per_call` (only
    a write call's roots decide, and none is being made). `root` is the
    directory the caller is told by."""

    profile: str | None
    reason: Reason
    root: str | None = None
    conflict: tuple[str, ...] = ()
    detail: str | None = None

    def caller(self, name: str | None) -> str | None:
        """The caller the journal records: the launcher's name as it is — whoever
        reads the journal filters by it — or else the profile's name, `@` and the
        root, so sessions under one profile stay apart."""
        if name is not None:
            return name
        if self.root is None:
            return self.profile
        return f"{self.profile}@{self.root}" if self.profile else self.root


def choose(
    profiles: Mapping[str, Profile] | None, roots: Sequence[str] | None, env_profile: str | None
) -> Choice:
    """The profile of a session whose client named `roots` (None: they did not
    come), by the profile file's `profiles` (None: it cannot be used now). The
    launcher's profile wins: the daemon decides on it. Otherwise no profile when
    the file cannot be used, or names one directory in two profiles. Each root
    takes the profile
    with the longest of its roots the root lies in, each taken as the
    file system knows it (`profiles.Directory`) and measured on the root's own
    path; a root under none is left out. Roots under two profiles, or none
    under any, give no profile: the session only reads."""
    first = roots[0] if roots else None
    if env_profile is not None:
        return Choice(env_profile, "env", first)
    if roots is None:
        return Choice(None, "roots_unavailable")
    if profiles is None:
        return Choice(None, "config_invalid")
    twice = twice_named(profiles)
    if twice is not None:
        (first, first_root), (later, later_root) = twice
        return Choice(None, "conflict", conflict=tuple(sorted({first, later})), detail=(
            f"[profiles.{later}] roots names {later_root!r}, the directory "
            f"[profiles.{first}] names as {first_root!r}"))
    prefixes = [(Directory.of(r), p.name) for p in profiles.values() for r in p.roots]
    matched: list[tuple[str, str]] = []
    for root in roots:
        here = Directory.of(root)
        under = [(depth, name) for prefix, name in prefixes
                 if (depth := prefix.holds(here)) is not None]
        if not under:
            continue
        longest = max(length for length, _ in under)
        names = sorted({name for length, name in under if length == longest})
        if len(names) > 1:
            return Choice(None, "conflict", conflict=tuple(names))
        matched.append((root, names[0]))
    names = sorted({name for _, name in matched})
    if len(names) > 1:
        return Choice(None, "conflict", conflict=tuple(names))
    if not matched:
        return Choice(None, "no_match")
    return Choice(names[0], "root", matched[0][0])


def root_paths(uris: Iterable[str]) -> list[str]:
    """The absolute paths of the `file:` URIs among a client's roots,
    percent-decoded; a root of another scheme or another host, or a relative
    one, names no directory here."""
    paths = []
    for uri in uris:
        parts = urlsplit(uri)
        if (parts.scheme == "file" and parts.netloc in ("", "localhost")
                and parts.path.startswith("/")):
            paths.append(unquote(parts.path))
    return paths


class Access:
    """The launcher's profile and caller, the file that says what each profile
    may do, and the daemon's socket; the roots of a write call while it is made."""

    def __init__(
        self,
        profile: str | None = None,
        caller: str | None = None,
        store: ProfileStore | None = None,
        socket_path: Path | None = None,
    ) -> None:
        self._env_profile = profile
        self._caller = caller
        self._store = store
        self._socket = socket_path
        # The tools offered last; None until the file was once read for them.
        self._last: frozenset[str] | None = None
        # The tools `from_env` found offered; None for an access made otherwise.
        self._at_start: frozenset[str] | None = None

    @classmethod
    def from_env(
        cls, settings: Settings, environ: Mapping[str, str], known: Callable[[], Collection[str]]
    ) -> Access:
        """The access the launcher's environment names; ConfigInvalid when it
        names a profile that cannot be read, so the server does not start.
        `known` gives the collections synced now (`trove.sources`); a database
        not read now (`_NOT_READ_NOW`) leaves the profile to be looked at by each
        call."""
        name = environ.get(PROFILE_ENV) or None
        caller = environ.get(CALLER_ENV) or None
        if settings.write is None:
            if name is not None:
                raise ConfigInvalid(
                    "trove.toml",
                    f"{PROFILE_ENV}={name!r} is set, but there is no [write] table "
                    "to name the profile file",
                )
            return cls(caller=caller)
        store = ProfileStore(settings.write.profiles, known)
        access = cls(name, caller, store, settings.write.socket)
        if name is not None:
            try:
                store.load().profile(name)
            except _NOT_READ_NOW:
                # The file is checked against the database's collections: a database
                # not read now is each call's refusal, not the start's. Nothing is
                # offered under a profile never read, so the database is not asked
                # again: a busy one keeps each question waiting.
                access._at_start = frozenset()
                return access
        access._at_start = access.tools()
        return access

    def offered_at_start(self) -> frozenset[str]:
        """The write tools offered when the server starts: what `from_env` found,
        with no second look."""
        return self.tools() if self._at_start is None else self._at_start

    @property
    def writes(self) -> bool:
        """Whether a profile file is known: the write tools are registered then,
        and offered as the session's profile allows."""
        return self._store is not None

    @property
    def needs_roots(self) -> bool:
        """Whether a write call asks its client for roots: they pick its profile,
        or tell its caller, unless the launcher named both."""
        return self._store is not None and (self._env_profile is None or self._caller is None)

    @contextmanager
    def calling(self, roots: list[str] | None) -> Iterator[None]:
        """The roots the client named with the write call made inside (None: they
        did not come)."""
        token = _CALL_ROOTS.set(roots)
        try:
            yield
        finally:
            _CALL_ROOTS.reset(token)

    def _profiles(self) -> Mapping[str, Profile] | None:
        return self._store.load().profiles if self._store is not None else {}

    def choice(self) -> Choice:
        """The profile of the write call being made, as the file is now: a file
        that cannot be used lets no root decide, for the roots it named may be the
        ones its edit took away; the launcher's profile stands, and the daemon
        refuses its writes."""
        return choose(self._profiles(), _CALL_ROOTS.get(), self._env_profile)

    def _standing(self) -> Choice:
        """The profile as far as it is known outside a write call: the
        launcher's, or what the file says before any root; else `per_call` where
        a profile has roots for a call to pick it by, `no_match` where none has."""
        profiles = self._profiles()
        choice = choose(profiles, [], self._env_profile)
        if choice.reason == "no_match" and any(p.roots for p in (profiles or {}).values()):
            return Choice(None, "per_call")
        return choice

    def state(self) -> dict[str, Any]:
        """What `inspect_sync` says of the session's profile: no call is being made,
        so no roots are known."""
        choice = self._standing()
        state: dict[str, Any] = {"profile": choice.profile, "chosen_by": choice.reason}
        if choice.conflict:
            state["conflict"] = list(choice.conflict)
        if choice.detail is not None:
            state["detail"] = choice.detail
        try:
            self._check_file()
        except ConfigInvalid as exc:
            state["detail"] = str(exc)
        state["roots"] = None
        return state

    def _check_file(self) -> None:
        """ConfigInvalid, as the load of the profile file says it, when the file
        cannot be used now or lacks the launcher's profile."""
        if self._store is None:
            return
        loaded = self._store.load()
        if self._env_profile is None:
            loaded.usable()
        else:
            loaded.profile(self._env_profile)

    def check_decides(self) -> None:
        """Refused, with the reason, when the profile file cannot say now which
        write tools the session has; asked before the arguments of a write call are
        looked at. Under the launcher's profile: `config_invalid` as the load of
        the file says it, which is what the daemon refuses a write with. Otherwise
        `forbidden`: the file cannot be used, or names one directory in two
        profiles, so no root decides. When it can say, a tool not offered is one
        the session does not have.

        The database the file is checked against may not be read now, which is no
        fault of the file. Under the launcher's profile the tools offered stay as
        they were, so this says nothing. Without it none is offered for the
        moment, and neither is one under the launcher's profile when the file was
        never read for them: the database's own error is raised."""
        try:
            if self._env_profile is not None and self._store is not None:
                self._check_file()
                return
            choice = self._standing()
        except ConfigInvalid as exc:
            raise Refused("config_invalid", str(exc)) from None
        except TroveError:
            if self._env_profile is None or self._last is None:
                raise
            return
        if choice.reason in ("config_invalid", "conflict"):
            raise Refused("forbidden", _why_no_profile(choice, None))

    def tools(self) -> frozenset[str]:
        """The write tools offered as the file is now: those of the launcher's
        profile, or else the most the profiles with roots allow, for a call's roots
        may pick any of them (and the call is refused what its own does not). A
        file that cannot be used now leaves the launcher's set as it was: the
        daemon refuses every write with `config_invalid` until the file is mended.
        So does a database that cannot be read now, which the file's collections
        are checked against. Without the launcher's profile no root decides then:
        nothing is offered."""
        if self._store is None:
            self._last = frozenset()
            return self._last
        try:
            profiles = self._may_decide()
        except TroveError:
            if self._env_profile is not None:
                return self._last or frozenset()
            profiles = []
        self._last = frozenset(name for p in profiles for name in _tools_of(p))
        return self._last

    def _may_decide(self) -> list[Profile]:
        """The profiles a write of this server may go by as the file is now: the
        launcher's, or else each with roots. ConfigInvalid where the file cannot be used
        under the launcher's profile, or lacks it."""
        if self._store is None:
            return []
        standing = self._standing()
        if standing.reason == "env":
            return [self._store.load().profile(self._env_profile or "")]
        if standing.reason == "per_call":
            return [p for p in (self._profiles() or {}).values() if p.roots]
        return []  # a file that lets no root decide, or has no root to decide by

    def problems(self, lacks_property: Callable[[str, str], bool]) -> list[str]:
        """What a profile a write may go by (`_may_decide`) names that is not there now, a
        line each, for `inspect_sync`: a folder, or a property of a collection that
        `lacks_property` tells of. It is no fault of the file: it may come later. A
        file that cannot be used is told of by `state`."""
        try:
            profiles = self._may_decide()
        except ConfigInvalid:
            return []
        return [f"[profiles.{p.name}] {line}" for p in profiles for line in (
            *folder_problems(p.upload_from),
            *(f"create_options names {f'{name}.{field}'!r}, but {name} has no property "
              f"{field!r}: no option is made there"
              for name, field in p.create_options if lacks_property(name, field)))]

    @property
    def reads_live(self) -> bool:
        """Whether the daemon's socket is known: `read_body` is offered then."""
        return self._socket is not None

    def send(self, op: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """The daemon's answer to one write or read; Refused with the daemon's code
        when it refuses; `sync_down` when the call never reached it, and when a
        read or a dry run gets no answer; `outcome_unknown` when a write was sent and
        its answer is lost (`_lost`). So `send_file`. A read that no profile decides
        (`READ_KEYS`) goes without a look at the profile file, or at the database it is
        checked against: neither may be read now."""
        if op not in READ_KEYS:
            return self._sent(self._chosen(), op, arguments)
        if self._socket is None:
            raise Refused("forbidden", _NO_SOCKET)
        return self._sent(None, op, arguments)

    def send_file(self, op: str, path: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """The daemon's answer to a write of the file at `path` of the user's disk, out of
        a folder the call's profile names: refused before the daemon hears of it where it
        may not be sent (`read_upload`). The daemon is told its name, its size and its
        sha256, of where it lies the folder alone, as the profile names it, and given its
        bytes when it asks for them."""
        choice = self._chosen()
        file = read_upload(path, self._folders(choice), UPLOAD_MAX)
        return self._sent(choice, op, {**arguments, "name": file.name, "size": file.size,
                                       "sha256": file.sha256, "folder": file.folder},
                          file.data)

    def check(self, collections: list[str], *, schema: bool = False) -> list[str]:
        """Which of the collections the daemon has read the edits of, now or a moment ago
        (`[sync] quiet_interval_s`); with `schema`, the schema of. None where it says
        nothing in time, refuses, is of a version without the check or cannot be reached:
        the copy answers as it is."""
        if self._socket is None:
            return []
        try:
            answer = ask(self._socket, {"op": CHECK, "collections": collections,
                                        **({"schema": True} if schema else {})},
                         reading=True, op=CHECK, timeout=CHECK_ANSWER_S)
        except Refused:
            return []
        checked = answer.get("checked")
        if not isinstance(checked, list):
            return []
        return [name for name in collections if name in checked]

    def _folders(self, choice: Choice) -> tuple[str, ...]:
        """The folders the chosen profile names in `upload_from`, as written."""
        if self._store is None or choice.profile is None:
            return ()
        try:
            return self._store.load().profile(choice.profile).upload_from
        except ConfigInvalid as exc:
            raise Refused("config_invalid", str(exc)) from None

    def _chosen(self) -> Choice:
        """The profile of the call being made (`choice`); Refused where there is none, or
        no socket to send it to."""
        choice = self.choice()
        if self._socket is None or choice.profile is None:
            raise Refused("forbidden", _why_no_profile(choice, _CALL_ROOTS.get()))
        return choice

    def _sent(self, choice: Choice | None, op: str, arguments: Mapping[str, Any],
              data: bytes | None = None) -> dict[str, Any]:
        """`send`, by the profile chosen, None for a read that none decides; `data`, the
        bytes of the file it describes."""
        assert self._socket is not None  # `_chosen`
        reading = op in READ_OPS
        request = {k: v for k, v in arguments.items() if v is not None}
        request["op"] = op
        if choice is not None:
            request["profile"] = choice.profile
            request["caller"] = choice.caller(self._caller)
        answer = ask(self._socket, request, reading=reading, op=op, data=data)
        if answer.get("ok") is True:
            return answer
        code, error = answer.get("code"), answer.get("error")
        if not isinstance(code, str) or not isinstance(error, str):
            raise _lost(request, f"the daemon answered with no code: {answer!r}",
                        reading=reading, op=op)
        said = error.removeprefix(f"{code}: ")
        lacks = (f"has no {op}" if said.startswith(no_operation(op))
                 else f"its {said}" if said.startswith(takes_no(op)) else None)
        if lacks is not None:
            raise Refused(code, f"trove-sync is of an older version than this server and {lacks}: "
                                "update it and restart it; nothing was "
                                + ("read" if reading else "written"))
        withheld = answer.get("withheld")
        raise Refused(code, said, withheld=withheld if isinstance(withheld, bool) else None)


def _tools_of(profile: Profile) -> Iterator[str]:
    """The tools the profile offers: those of each level it holds somewhere, but
    `attach_file` without a folder to send files from."""
    for level, names in LEVEL_TOOLS.items():
        if profile.scopes(level):
            yield from (n for n in names if n != "attach_file" or profile.upload_from)


_NO_SOCKET = "this server has no [write] table to name the daemon's socket: it only reads"


def _why_no_profile(choice: Choice, roots: list[str] | None) -> str:
    if choice.reason == "roots_unavailable":
        return ("this session has no profile: its client named no roots with this "
                f"call, and the launcher named no {PROFILE_ENV}; it only reads")
    if choice.reason == "conflict" and choice.detail is not None:
        return (f"this session has no profile: the profile file names one directory "
                f"twice ({choice.detail}); it only reads; see `{INSPECT_SYNC}`")
    if choice.reason == "conflict":
        return (f"this session has no profile: its roots {roots} lie under the roots of "
                f"profiles {', '.join(choice.conflict)}; it only reads")
    if choice.reason == "config_invalid":
        return ("this session has no profile: the profile file cannot be used now; "
                f"it only reads; see `{INSPECT_SYNC}`")
    if choice.reason == "no_match":
        return (f"this session has no profile: none of its roots {roots} lies under a "
                f"profile's roots, and the launcher named no {PROFILE_ENV}; it only reads")
    return _NO_SOCKET




# What a repeat of a write whose answer is lost may do, by operation.
_RETRY = {"create_page": SECOND_PAGE,
          "add_comment": SECOND_COMMENT,
          "attach_file": "call again with the same file: it is looked for on the page first, "
                         "and put there a second time only if the first call puts it there "
                         f"after that look{LATE_IN_FILES}",
          **dict.fromkeys(("update_page", "update_page_destructive"),
                          look_first("page") + LATE_IN_FILES),
          "revert": "revert the same write again: it looks first at what this one did"
                    + LATE_IN_FILES}


def _lost(request: Mapping[str, Any], what: str, *, reading: bool, op: str) -> Refused:
    """A call that left for the daemon and whose answer is lost: a read is only
    lost, and so is a dry run, of whatever write (`sync_down`); a write may have
    landed (`outcome_unknown`)."""
    if reading:
        return Refused("sync_down", f"{what}; nothing was read")
    if request.get("dry_run"):
        return Refused("sync_down", f"{what}; it was a dry run: nothing was written")
    retry = _RETRY.get(op, "a retry may do it twice")
    return Refused("outcome_unknown", f"{what}; it may have landed: see `{LIST_WRITES}`; {retry}")


@contextmanager
def _answer_may_be_there() -> Iterator[None]:
    """The daemon may stop taking what is sent, and says why before it closes: its answer is
    read however the sending failed. One that ran out of time is not waited for again."""
    try:
        yield
    except TimeoutError:
        raise
    except OSError:
        pass


def ask(path: Path, request: Mapping[str, Any], *, reading: bool, op: str,
        data: bytes | None = None, timeout: float | None = None) -> dict[str, Any]:
    """The daemon's answer to the request; `data`, the file it describes, goes once the
    daemon asks for it (`GO`). It asks for none where it puts on the page the upload of an
    earlier call: an answer lost before it asked is as lost as one after (`_lost`).
    `timeout` is how long it is waited for, `ANSWER_TIMEOUT_S` without one."""
    line = request_line(request)
    if len(line) > MAX_REQUEST:
        # The daemon would close on it unread: say so before anything goes.
        raise Refused("invalid_value", f"the request is {len(line)} bytes, longer than "
                      f"the {MAX_REQUEST} bytes the daemon takes; nothing was sent")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(ANSWER_TIMEOUT_S if timeout is None else timeout)
        try:
            sock.connect(str(path))
        except OSError as exc:
            raise Refused(
                "sync_down",
                f"the sync daemon takes no calls on {path} ({exc.strerror or exc}); "
                + ("nothing was read" if reading else "nothing was sent"),
            ) from None
        try:
            with _answer_may_be_there():
                sock.sendall(line)
            with sock.makefile("rb") as stream:
                said = stream.readline(MAX_ANSWER)
                if data is not None and said == json_line(GO):
                    with _answer_may_be_there():
                        sock.sendall(data)
                    said = stream.readline(MAX_ANSWER)
        except OSError as exc:
            said, why = b"", exc.strerror or type(exc).__name__
        else:
            why = "it closed the connection"
    if not said.endswith(b"\n"):
        raise _lost(request, f"the sync daemon took the call but gave no answer ({why})",
                    reading=reading, op=op)
    try:
        answer = json.loads(said)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise _lost(request, "the sync daemon took the call but its answer is no JSON object",
                    reading=reading, op=op)
    return answer
