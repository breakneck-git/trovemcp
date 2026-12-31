"""What a page read from Notion says of itself, as the passes and the other side
of a relation both read it: its properties by id, its deletion flags, its date
against a window, when it was last edited.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime, tzinfo
from typing import Any

from trove.flatten import page_parent, strip_volatile
from trove.notion import NotionHTTPError
from trove.sync.write import RunCounters, start_of
from trove.version import object_of

log = logging.getLogger("trove.sync")

GONE_FLAGS = ("in_trash", "is_archived", "archived")


def by_id(properties: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """A page's properties re-keyed from name to property id."""
    return {prop["id"]: prop for prop in properties.values()}


def names_by_id(schema: Mapping[str, Any]) -> dict[str, str]:
    """The names of the properties of a collection's schema by property id."""
    return {prop["id"]: name for name, prop in (schema.get("properties") or {}).items()}


def props_as_read(page: Mapping[str, Any]) -> dict[str, Any]:
    """The properties of a page object as the API gave them, keyed by property id,
    through `strip_volatile`: a list of 25 or more stays the slice it came as."""
    return strip_volatile(by_id(page["properties"]))


def flagged_gone(page: dict) -> bool:
    """Whether Notion serves the page as trashed or archived."""
    return any(page.get(flag) is True for flag in GONE_FLAGS)


def is_database(block: Mapping[str, Any]) -> bool:
    """Whether what Notion gives for an id read as a block is a database: a page
    turned into a wiki database is one, its id the same."""
    return block.get("type") == "child_database"


def database_now(read_block: Callable[[str], dict], page_id: str,
                 exc: NotionHTTPError) -> dict | None:
    """The block of a page that is a database now, turned into a wiki one with its id
    kept, where Notion refused the read of the page by id with `exc`; None when that
    does not tell so.

    Notion refuses to give a database as a page with a 400 `validation_error`, which
    may as well be for another reason: only after such a refusal is the id read as a
    block, one request by `read_block`, whose failure is its own, and only a block of
    that id that is a database is one. Its `parent` is the database's."""
    if exc.status != 400 or exc.code != "validation_error":
        return None
    block = read_block(page_id)
    return block if block.get("id") == page_id and is_database(block) else None


def seen_of(page: dict) -> dict:
    """What tells whether a page is in the trash, or under one: its deletion
    flags and its parent."""
    return {key: page[key] for key in (*GONE_FLAGS, "parent") if key in page}


def parent_page(page: dict) -> str | None:
    """The id of the page the page stands under; None under anything else (a data
    source, a block, the workspace) or a parent that cannot be read."""
    parent = page.get("parent")
    if not isinstance(parent, dict) or parent.get("type") != "page_id":
        return None
    found = parent.get("page_id")
    return found if isinstance(found, str) and found else None


def parent_database(page: dict) -> str | None:
    """The id of the database the page is a row of, a wiki too; None for a page that is
    no row, or where Notion does not name the database."""
    parent = page.get("parent")
    if not isinstance(parent, dict) or parent.get("type") not in ("data_source_id",
                                                                  "database_id"):
        return None
    found = parent.get("database_id")
    return found if isinstance(found, str) and found else None


def same_parent(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Whether two parents, both as `page_parent` gives them, are one place: of the same
    type and id. False where they do not tell the id, but of the workspace, which has
    none. The database of a data source is not compared: an answer may name it, the parent
    a move asks for does not."""
    kind, named = one.get("type"), one.get("id")
    return (kind, named) == (other.get("type"), other.get("id")) and (
        kind == "workspace" or named is not None)


def under_held(page: dict, parent_json: str | None) -> bool:
    """Whether Notion names, for the page as read, the very parent Trove holds it under
    (`pages.parent_json`). False where either does not tell it, or what is held cannot be
    read."""
    held = object_of(parent_json)
    return held is not None and same_parent(held, page_parent(page.get("parent")))


def before_window(page: dict, field_id: str, start: datetime, tz: tzinfo) -> bool:
    """Whether a page read by id has left the window.

    A Start that is empty or cannot be read has no age, so the page has not left:
    `write.prune_window` keeps such a row too.
    """
    properties = page.get("properties")
    if not isinstance(properties, dict):
        return False
    moment = start_of(by_id(properties), field_id, tz)
    return moment is not None and moment < start


class EditTimeRefused(ValueError):
    """A page whose `last_edited_time` is no time with a zone: the sync writes
    none of it, neither its row nor its `synced_at`."""

    def __init__(self, page_id: Any, raw: Any) -> None:
        super().__init__(f"page {page_id}: last_edited_time {raw!r} is no time with a zone; "
                         "the page is not written")


def edited_at(page: Mapping[str, Any]) -> datetime:
    """When the page was last edited, by its `last_edited_time` as Notion gave
    it; EditTimeRefused when that is no time with a zone. The one reading of it
    in the sync: the text itself is what is stored, once it passed here."""
    raw = page.get("last_edited_time")
    try:
        moment = datetime.fromisoformat(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise EditTimeRefused(page.get("id"), raw) from None
    if moment.tzinfo is None:
        raise EditTimeRefused(page.get("id"), raw)
    return moment


def edited_since(answered: dict, now: dict) -> bool:
    """Whether the page, live as Notion `answered` a write of it, was edited by the time it was
    read `now`, or that cannot be told. Notion dates an edit to the minute: one of the same
    minute is told by who made it. Not seen: a block another program deleted through the API,
    which moves neither (seen live; one a person deletes moves both), and an edit of that
    minute by the same connection, with any a person made before it."""
    def edit(page: dict) -> tuple[Any, Any]:
        return (page.get("last_edited_by") or {}).get("id"), page.get("last_edited_time")

    return flagged_gone(now) or None in edit(answered) or edit(answered) != edit(now)


def refused(exc: EditTimeRefused, counters: RunCounters | None) -> None:
    """A page refused for its edit time: the warning, and the run's
    `pages_refused` where there is a run to count it in."""
    log.warning("%s", exc)
    if counters is not None:
        counters.pages_refused += 1
