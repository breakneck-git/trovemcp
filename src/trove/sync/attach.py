"""`attach_file`: a file of the user's disk put at the end of a page.

The daemon may read none of the user's files and asks for no path: the MCP server reads
the file (`upload_files`) and describes it by its name, its size and its sha256. Here
the description is held to its form, and the profile to a folder in `upload_from`: which
folder it was, only the server knows.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, NamedTuple

from trove.profiles import OP_LEVEL, UPLOAD_FROM, Profile
from trove.sync.write_journal import Journal
from trove.sync.write_place import Places
from trove.upload_files import block_of
from trove.version import canonical_json
from trove.write_base import Refused
from trove.write_protocol import UPLOAD_MAX

_SHA256 = re.compile(r"[0-9a-f]{64}")


class Described(NamedTuple):
    """The file as the server describes it, and the kind of block that shows it."""

    name: str
    size: int
    sha256: str
    block: str

    @classmethod
    def of(cls, request: Mapping[str, Any]) -> Described:
        """Off the request, which any program that may write to the socket can send."""
        name, size, sha256 = (request.get(key) for key in ("name", "size", "sha256"))
        if not isinstance(name, str) or not name or "/" in name:
            raise Refused("invalid_value", "name must be the name of a file, without its folder")
        if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= UPLOAD_MAX:
            raise Refused("invalid_value", f"size must be the bytes of the file, 1 to {UPLOAD_MAX}")
        if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
            raise Refused("invalid_value", "sha256 must be that of the file, in 64 hex digits")
        return cls(name, size, sha256, block_of(name, (name,)))


def attach_file(places: Places, journal: Journal, profile: Profile, page_id: str,
                request: Mapping[str, Any]) -> dict:
    """The file described by `request` put at the end of the body of the page."""
    if not profile.upload_from:
        raise Refused("forbidden", f"profile {profile.name!r} names no folder in {UPLOAD_FROM}: "
                                   "it sends no file")
    file = Described.of(request)
    journal.note(after_json=canonical_json({"name": file.name, "size": file.size}))
    source, _stored = places.stored(page_id)
    journal.note(collection=source.name)
    places.allow_held(profile, OP_LEVEL["attach_file"], source, page_id)
    if not request.get("dry_run"):
        raise Refused("api_unsupported", "this version checks a file and sends none: "
                                         "call with dry_run")
    return journal.dry_run(page_id=page_id, name=file.name, size=file.size, block=file.block)
