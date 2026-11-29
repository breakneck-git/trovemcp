"""What a page read from Notion says of itself, as the passes and the other side
of a relation both read it: its properties by id, its deletion flags, its date
against a window.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, tzinfo
from typing import Any

from trove.sync.write import start_of

GONE_FLAGS = ("in_trash", "is_archived", "archived")


def by_id(properties: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """A page's properties re-keyed from name to property id."""
    return {prop["id"]: prop for prop in properties.values()}


def flagged_gone(page: dict) -> bool:
    """Whether Notion serves the page as trashed or archived."""
    return any(page.get(flag) is True for flag in GONE_FLAGS)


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
