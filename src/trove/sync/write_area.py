"""Whether a profile's area holds a page outside databases.

`pages` and `*` hold every such page. `page:<id>` holds that page and every page
under it, at any depth: the chain of parents is followed up from the page —
through pages, blocks, and a row with its data source and database — no
deeper than `MAX_DEPTH` levels. A collection's area holds its rows only, never a
page under a row. A link of the chain the integration cannot read ends it.
"""

from __future__ import annotations

from collections.abc import Callable

from trove import db
from trove.profiles import ALL, PAGE_PREFIX, Profile

MAX_DEPTH = 16

# kind ("page", "block", "data_source", "database"), id → the object, or None when
# the integration cannot read it.
Reader = Callable[[str, str], dict | None]


def bare(object_id: str) -> str:
    return object_id.replace("-", "").lower()


def refusal(
    profile: Profile, level: str, page_id: str, read: Reader, *, every: str = db.PAGES
) -> str | None:
    """None when the profile holds `level` on the page outside databases `page_id`;
    otherwise why not, for a `forbidden` refusal. `every` is the collection whose
    area holds every page besides `*`: `pages`, or `*` alone for what is no page
    outside databases (a new database)."""
    if profile.covers(level, every):
        return None
    roots = {
        bare(scope[len(PAGE_PREFIX):])
        for scope in profile.scopes(level)
        if scope.startswith(PAGE_PREFIX)
    }
    head = f"profile {profile.name!r} has no {level} on page {page_id}"
    if not roots:
        wide = "'*'" if every == ALL else f"{every!r}, '*'"
        return f"{head}: it names neither {wide} nor a page:<id> above it"
    named = ", ".join(sorted(s for s in profile.scopes(level) if s.startswith(PAGE_PREFIX)))
    kind, oid = "page", page_id
    for depth in range(MAX_DEPTH + 1):
        if kind == "page" and bare(oid) in roots:
            return None
        if depth == MAX_DEPTH:
            return (f"{head}: none of {named} is within {MAX_DEPTH} parents above it, "
                    "and the chain is followed no deeper")
        seen = read(kind, oid)
        if seen is None:
            return (f"{head}: {kind} {oid} up its chain of parents cannot be read by the "
                    f"integration, so it is not known to be under {named}")
        step = _parent(seen.get("parent") or {})
        if step is None:
            return f"{head}: it is not under {named}"
        kind, oid = step
    raise AssertionError("unreachable")


def _parent(parent: dict) -> tuple[str, str] | None:
    """The next link up: a page, a block, a database; a row's data source by its
    database when the parent gives one. None at the workspace or an agent."""
    kind = parent.get("type")
    if kind == "page_id":
        return "page", parent["page_id"]
    if kind == "block_id":
        return "block", parent["block_id"]
    if kind == "database_id":
        return "database", parent["database_id"]
    if kind == "data_source_id":
        if parent.get("database_id"):
            return "database", parent["database_id"]
        return "data_source", parent["data_source_id"]
    return None
