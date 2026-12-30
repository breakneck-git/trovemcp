"""What the Notion API cannot do, whatever the profile allows (Notion-Version
2026-03-11): the one list of it, which `describe` shows, and the refusal
`api_unsupported` of a write that asks for it, made before Notion is asked. And how
much one request carries: its bytes as they are sent (`wire`), which all that send or
count them take from here.

From the API reference: update-data-source-properties, property-object,
move-page, page-property-values and update-database (its icon and cover take an
object, never null). The order of properties is in none of
them: taken as not possible.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Any

from trove.write_base import OPTION_KINDS, Refused, named_by, option_key

LIMITS: Mapping[str, str] = MappingProxyType({
    "option_rename": "an option of a select, multi_select or status is not renamed",
    "status_groups": (
        "the groups of a status are not made, renamed or reordered; an option goes "
        "into one the status has (a new status: To-do, In progress, Complete)"
    ),
    "title": "the title property is not removed or converted, and no other becomes a title",
    "place_conversion": "a place property is not converted to or from another type",
    "property_order": "the order of the properties of a data source is not set",
    "move": "a database or a block is not moved",
    "database_icon_cover": "the icon or the cover of a database is not removed",
    "hosted_file": (
        "a file Notion hosts is not written by a link to it: {name, url: null} keeps one "
        "the property holds, and attach_file puts a new one there by a file upload"
    ),
})
# The limits whose text says what the API does instead; any other is done, where
# Notion allows it, only in the Notion interface.
_SAYS_INSTEAD = frozenset({"hosted_file"})
# The groups of a status the API makes.
_NEW_GROUPS = ("To-do", "In progress", "Complete")
# A request is at most 500 KB, counted as 500 000 bytes, the stricter reading: Notion was
# seen to take 512 000 and to refuse 513 234 (HTTP 413).
REQUEST_BYTES_MAX = 500_000


def wire(body: Mapping[str, Any]) -> bytes:
    """The body of a request as it goes to Notion: JSON in UTF-8. Notion counts the bytes
    that come, and a letter written as `\\uXXXX` would be six of them."""
    return json.dumps(body, ensure_ascii=False).encode()


def too_long(what: str, size: int, *, block: bool = False, around: int = 0) -> Refused:
    """The refusal of `what`, `size` bytes of a request, more than one carries. A `block` of
    a body is `body_too_large`: no way of cutting the body into requests takes it. `around`:
    the bytes of the request kept for what goes around it."""
    return Refused("body_too_large" if block else "invalid_value",
                   f"{what} is {size} bytes; Notion takes at most 500 KB ({REQUEST_BYTES_MAX} "
                   "bytes) in one request"
                   + (f", at most {REQUEST_BYTES_MAX - around} for a block"
                      if around else "")
                   + (": split the block into shorter ones" if block else "")
                   + "; nothing was written")


def check_size(what: str, body: Mapping[str, Any]) -> None:
    """Refused (`too_long`) if `body`, the whole of a request, is more than one carries."""
    if (size := len(wire(body))) > REQUEST_BYTES_MAX:
        raise too_long(what, size)


def refused(limit: str, subject: str) -> Refused:
    """The refusal `api_unsupported` of `subject` by one of LIMITS."""
    instead = "" if limit in _SAYS_INSTEAD else (
        " through the Notion API; where Notion allows it, it is done only in the "
        "Notion interface")
    return Refused("api_unsupported", f"{subject}: {LIMITS[limit]}{instead}")


def check_change(change: Mapping[str, Any], properties: Mapping[str, Any]) -> None:
    """Refused `api_unsupported` if one change of a schema that holds
    `properties` asks for what the API cannot do. Anything else, a change that
    is wrong in another way too, passes: its own check refuses it, but for a key that
    names two properties, refused `invalid_value` here as everywhere."""
    op, kind = change.get("op"), change.get("type")
    if op == "add_property":
        subject = str(change.get("name"))
        if kind == "title":
            raise refused("title", subject)
        if kind == "status":
            check_new_status(subject, change.get("config"))
        return
    found = named_by(properties, change.get("property"))
    if found is None:
        return
    name, prop = found
    held = prop.get("type")
    if op == "delete_property" and held == "title":
        raise refused("title", name)
    if op == "change_type":
        if "title" in (kind, held):
            raise refused("title", name)
        if kind != held and "place" in (kind, held):
            raise refused("place_conversion", name)
        if kind == "status" and held != "status":
            check_new_status(name, change.get("config"))
    config = change.get("config") if op == "set_config" else None
    if held == "status" and isinstance(config, dict) and "groups" in config:
        raise refused("status_groups", name)
    if held not in OPTION_KINDS:
        return
    if op == "remove_options":
        return
    if op in ("add_options", "update_options"):
        options = change.get("options")
        if held == "status":
            groups = (prop.get("status") or {}).get("groups") or []
            _check_groups(name, options, [g.get("name") for g in groups])
    else:
        options = config.get("options") if isinstance(config, dict) else None
    if op == "add_options":
        # It adds: an option it names by id is a key it does not take, its own refusal.
        return
    names = {o.get("id"): o.get("name") for o in (prop.get(held) or {}).get("options") or []}
    for option in _objects(options):
        named, new = option.get("id"), option.get("name")
        old = names.get(named) if isinstance(named, str) else None
        # Notion matches names without regard to case and the spaces around.
        if old is not None and isinstance(new, str) and option_key(new) != option_key(old):
            raise refused("option_rename", f"{name}, option {old!r}")


def check_new_status(subject: str, config: Any) -> None:
    """The configuration of a status property being made: no groups of its own,
    its options only in the groups the API makes."""
    if not isinstance(config, dict):
        return
    if "groups" in config:
        raise refused("status_groups", subject)
    _check_groups(subject, config.get("options"), _NEW_GROUPS)


def _check_groups(subject: str, options: Any, groups: Sequence[Any]) -> None:
    """Each option's group, where it is given, one of `groups`: the API's own for a new
    status, those the status holds for one that is. Notion takes none that is null or
    empty either (seen live): an option is in a group always."""
    known = {option_key(g) for g in groups if isinstance(g, str)}
    for option in _objects(options):
        if "group" not in option:
            continue
        group = option["group"]
        if not isinstance(group, str) or not group.strip():
            raise Refused("invalid_value", f"{subject}, group {group!r}: it must be the name of "
                          "a group; leave it out and an option held stays in its own, a new one "
                          "goes where Notion puts it")
        if option_key(group) not in known:
            raise refused("status_groups", f"{subject}, group {group!r}")


def _objects(options: Any) -> list[Mapping[str, Any]]:
    return [o for o in options if isinstance(o, dict)] if isinstance(options, list) else []

