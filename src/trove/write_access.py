"""What a client of the MCP server may write, and the way its writes go.

The server holds no token and writes no database. A write is one JSON line to
the daemon's socket and one JSON line back; the daemon decides by the profile
file. The server reads the same file, by the same code, only to know which
tools to offer: a list the client holds that is out of date costs it a refusal
and nothing more.

The launcher names the profile in `TROVE_PROFILE` and the caller in
`TROVE_CALLER`. No profile is read only: no write tool is offered at all.

A read of Notion live — `read_body`, level read —
goes through the same socket, profile or not: the daemon holds the token. It
needs only `[write]` in trove.toml, which names the socket.
"""

from __future__ import annotations

import json
import socket
from collections.abc import Callable, Collection, Mapping
from pathlib import Path
from typing import Any

from trove.errors import ConfigInvalid, TroveError
from trove.profiles import ProfileStore
from trove.settings import Settings
from trove.write_values import Refused

PROFILE_ENV = "TROVE_PROFILE"
CALLER_ENV = "TROVE_CALLER"

# The tools each level of a profile offers. `revert` takes
# the level of the reverse it carries out, which the daemon checks.
LEVEL_TOOLS: Mapping[str, tuple[str, ...]] = {
    "write": ("update_page", "create_page", "append_body", "replace_body", "add_comment",
              "revert"),
    "delete": ("trash_page", "restore_page", "revert"),
    "admin": (
        "update_schema", "update_schema_destructive", "update_database", "create_database",
        "trash_database", "restore_database", "list_views", "create_view", "update_view", "delete_view", "revert",
    ),
}
WRITE_TOOLS = frozenset(name for names in LEVEL_TOOLS.values() for name in names)
# What the daemon reads for any client of a server with a socket.
READS = frozenset({"read_body", "comments"})

# How long a write may take the daemon: a PATCH waits its turn behind the
# throttle and the retries of a 429.
ANSWER_TIMEOUT_S = 120.0
# An answer is one line; the daemon's are far shorter than this.
MAX_ANSWER = 16 << 20


class Access:
    """The profile this server was started with, the file that says what it may
    do, and the daemon's socket."""

    def __init__(
        self,
        profile: str | None = None,
        caller: str | None = None,
        store: ProfileStore | None = None,
        socket_path: Path | None = None,
    ) -> None:
        self.profile = profile
        self._caller = caller
        self._store = store
        self._socket = socket_path
        self._last: frozenset[str] = frozenset()

    @classmethod
    def from_env(
        cls, settings: Settings, environ: Mapping[str, str], known: Callable[[], Collection[str]]
    ) -> Access:
        """The access the launcher's environment names; ConfigInvalid when it
        names a profile that cannot be read, so the server does not start.
        `known` gives the collections synced now (`trove.sources`)."""
        name = environ.get(PROFILE_ENV) or None
        caller = environ.get(CALLER_ENV) or None
        if name is None:
            return cls(caller=caller, socket_path=settings.write.socket if settings.write else None)
        if settings.write is None:
            raise ConfigInvalid(
                "trove.toml",
                f"{PROFILE_ENV}={name!r} is set, but there is no [write] table "
                "to name the profile file",
            )
        store = ProfileStore(settings.write.profiles, known)
        access = cls(name, caller, store, settings.write.socket)
        store.load().profile(name)
        access.tools()
        return access

    def tools(self) -> frozenset[str]:
        """The write tools the profile offers as the file is now. A file that
        cannot be used now leaves the set as it was: the daemon refuses every
        write with `config_invalid` until the file is mended. So does a database
        that cannot be read now, which the file's collections are checked against."""
        if self._store is None or self.profile is None:
            return frozenset()
        try:
            profile = self._store.load().profile(self.profile)
        except TroveError:
            return self._last
        self._last = frozenset(
            name for level, names in LEVEL_TOOLS.items() if profile.scopes(level) for name in names
        )
        return self._last

    @property
    def reads_live(self) -> bool:
        """Whether the daemon's socket is known: `read_body` is offered then."""
        return self._socket is not None

    def send(self, op: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """The daemon's answer to one write or read; Refused with the daemon's code
        when it refuses, `sync_down` when it cannot be reached or does not answer."""
        reading = op in READS
        if self._socket is None or (self.profile is None and not reading):
            raise Refused("forbidden", "the server was started without a profile: it only reads")
        request = {k: v for k, v in arguments.items() if v is not None}
        request["op"] = op
        if self.profile is not None:
            request["profile"] = self.profile
        if self._caller is not None:
            request["caller"] = self._caller
        answer = _ask(self._socket, request, reading=reading)
        if answer.get("ok") is True:
            return answer
        code, error = answer.get("code"), answer.get("error")
        if not isinstance(code, str) or not isinstance(error, str):
            raise Refused("sync_down", f"the daemon answered with no code: {answer!r}")
        raise Refused(code, error.removeprefix(f"{code}: "))


def _ask(path: Path, request: Mapping[str, Any], *, reading: bool = False) -> dict[str, Any]:
    line = json.dumps(request, ensure_ascii=False).encode() + b"\n"
    # A write whose answer is lost may have landed; a read lost is only lost.
    lost = "nothing was read" if reading else "it may have landed: see `writes`"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(ANSWER_TIMEOUT_S)
        try:
            sock.connect(str(path))
        except OSError as exc:
            raise Refused(
                "sync_down",
                f"the sync daemon takes no calls on {path} ({exc.strerror or exc}); "
                + ("nothing was read" if reading else "nothing was written"),
            ) from None
        try:
            sock.sendall(line)
            with sock.makefile("rb") as stream:
                data = stream.readline(MAX_ANSWER)
        except OSError as exc:
            data, why = b"", exc.strerror or type(exc).__name__
        else:
            why = "it closed the connection"
    if not data.endswith(b"\n"):
        raise Refused(
            "sync_down",
            f"the sync daemon took the call but gave no answer ({why}); {lost}",
        )
    try:
        answer = json.loads(data)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise Refused(
            "sync_down",
            f"the sync daemon took the call but its answer is no JSON object; {lost}",
        )
    return answer
