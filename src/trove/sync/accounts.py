"""Which account may write with which profile.

The daemon is told the uid of the account on the other end of each connection
by the kernel (`write_socket.kernel_peer`); a request names a profile. Here the
two meet: `[write.accounts]` in `trove.toml` gives each account named there the
profiles it writes with (`["*"]` every profile of the file, `[]` none). With no
table, only the account that owns the profile file writes: it may give itself
any profile by editing that file anyway. The names are turned into uids once,
when the daemon starts; a name the system does not know stops it.
"""

from __future__ import annotations

import pwd
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from trove.errors import ConfigInvalid
from trove.profiles import ALL


def account_name(uid: int) -> str | None:
    """The system's name of `uid`, None when it has none."""
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return None


@dataclass(frozen=True)
class Accounts:
    """`[write.accounts]` by uid; `table` None with no table."""

    table: Mapping[int, tuple[str, ...]] | None

    def refusal(
        self, uid: int | None, profile: str, owner: int | None,
        name_of: Callable[[int], str | None] = account_name,
    ) -> str | None:
        """Why the account `uid` may not write with `profile` (`owner` owns the
        profile file), or None when it may."""
        if uid is None:
            return "could not tell which account connected; nothing was written"
        name = name_of(uid)
        who = f"account {name} (uid {uid})" if name else f"account uid {uid}"
        may_not = f"{who} may not write with profile {profile!r}"
        if self.table is None:
            if uid == owner:
                return None
            return (f"{may_not}: with no [write.accounts] only the owner of the profile "
                    f"file (uid {owner}) writes; name this account in [write.accounts]")
        given = self.table.get(uid)
        if given is None:
            return f"{may_not}: it is not named in [write.accounts]: it only reads"
        if ALL in given or profile in given:
            return None
        if not given:
            return f"{may_not}: [write.accounts] gives it no profile: it only reads"
        return f"{may_not}; [write.accounts] gives it: {', '.join(map(repr, given))}"


def resolve(
    table: Mapping[str, tuple[str, ...]] | None, where: str,
    getpwnam: Callable[[str], pwd.struct_passwd] = pwd.getpwnam,
) -> Accounts:
    """`[write.accounts]` with its names turned into uids; ConfigInvalid for a
    name the system does not know, or two names of one uid."""
    if table is None:
        return Accounts(None)
    by_uid: dict[int, tuple[str, ...]] = {}
    named: dict[int, str] = {}
    for name, profiles in table.items():
        try:
            uid = getpwnam(name).pw_uid
        except KeyError:
            raise ConfigInvalid(where, f"[write.accounts] names no account {name!r} "
                                "this system knows") from None
        if uid in named:
            raise ConfigInvalid(where, f"[write.accounts] names one account twice: "
                                f"{named[uid]} and {name} are both uid {uid}")
        named[uid] = name
        by_uid[uid] = profiles
    return Accounts(MappingProxyType(by_uid))
