"""Whether a profile's area holds a page outside databases, and whose body a block is in.

`pages` and `*` hold every such page. `page:<id>` holds that page and every page
under it, at any depth: the chain of parents is followed up from the page —
through pages, blocks, and a row with its data source and database — no
deeper than `MAX_DEPTH` levels. A collection's area holds its rows only, never a
page under a row. A link of the chain the integration cannot read ends it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from trove import db
from trove.body import DEPTH_MAX
from trove.profiles import ALL, PAGE_PREFIX, Profile
from trove.settings import bare

MAX_DEPTH = 16

# kind ("page", "block", "data_source", "database"), id → the object, or None when
# the integration cannot read it.
Reader = Callable[[str, str], dict | None]


def nowhere(profile: Profile, level: str, page_id: str, *, every: str = db.PAGES) -> str | None:
    """Why the profile holds `level` on no page outside databases at all — it names
    neither `every`, `*` nor a page:<id> — known without a read; None when some
    page may be in its area."""
    scopes = profile.scopes(level)
    if profile.covers(level, every) or any(s.startswith(PAGE_PREFIX) for s in scopes):
        return None
    wide = "'*'" if every == ALL else f"{every!r}, '*'"
    return (f"profile {profile.name!r} has no {level} on page {page_id}: it names "
            f"neither {wide} nor a page:<id> above it")


def refusal(
    profile: Profile, level: str, page_id: str, read: Reader, *, every: str = db.PAGES
) -> str | None:
    """None when the profile holds `level` on the page outside databases `page_id`;
    otherwise why not, for a `forbidden` refusal. `every` is the collection whose
    area holds every page besides `*`: `pages`, or `*` alone for what is no page
    outside databases (a new database)."""
    if profile.covers(level, every):
        return None
    why = nowhere(profile, level, page_id, every=every)
    if why is not None:
        return why
    roots = {
        bare(scope[len(PAGE_PREFIX):])
        for scope in profile.scopes(level)
        if scope.startswith(PAGE_PREFIX)
    }
    head = f"profile {profile.name!r} has no {level} on page {page_id}"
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
        step = _parent(seen.get("parent"))
        if step is None:
            return f"{head}: it is not under {named}"
        kind, oid = step
    raise AssertionError("unreachable")


def page_of(block_id: str, read: Callable[[str], dict | None], most: int) -> str | None:
    """The page the block is in the body of: followed up its parents, one read each and no
    more than `most`, to what is no block. None where that is no page, where a block on the
    way is in the trash, or where `read` gives None for one."""
    step: tuple[str, str] | None = ("block", block_id)
    for _ in range(most):
        assert step is not None
        seen = read(step[1])
        if seen is None or seen.get("in_trash"):
            return None
        step = _parent(seen.get("parent"))
        if step is None or step[0] != "block":
            return step[1] if step is not None and step[0] == "page" else None
    return None


def in_body(page_id: str, block_id: str, read: Callable[[str], dict | None]) -> bool:
    """Whether the block is in the body of the page (`page_of`), at any depth Notion holds.
    One in the trash is not, nor one `read` gives None for: the integration cannot read it
    there."""
    page = page_of(block_id, read, DEPTH_MAX)
    return page is not None and bare(page) == bare(page_id)


_LINKS = {"page_id": "page", "block_id": "block", "database_id": "database",
          "data_source_id": "data_source"}


def _parent(parent: Any) -> tuple[str, str] | None:
    """The next link up, `parent` as Notion gave it: a page, a block, a database; a row's data
    source by its database when the parent gives one. None at the workspace or an agent, and
    where it names no id, or is no object."""
    if not isinstance(parent, Mapping):
        return None
    kind = parent.get("type")
    if kind == "data_source_id" and parent.get("database_id"):
        kind = "database_id"
    if not isinstance(kind, str) or kind not in _LINKS:
        return None
    oid = parent.get(kind)
    return (_LINKS[kind], oid) if isinstance(oid, str) else None
