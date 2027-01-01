"""The forms of what a row of the journal holds, and the words for what is of none.

A row whose JSON cannot be read says nothing, and each who reads it has words for that. One
spoiled inside is an object still: each value read off it is held to its form first. Which keys
are looked at, and what is said of one spoiled, is of the one who reads: a revert has a table of
them (`held_row`), a call with the key of a write the few it goes by (`write_journal.kept_by_key`).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from trove.settings import bare, is_id

Form = Callable[[Any], bool]


def is_flag(held: Any) -> bool:
    return isinstance(held, bool)


def is_text(held: Any) -> bool:
    return isinstance(held, str)


def is_text_or_none(held: Any) -> bool:
    return held is None or is_text(held)


def is_id_or_none(held: Any) -> bool:
    return held is None or is_id(held)


def is_count(held: Any) -> bool:
    return isinstance(held, int) and not isinstance(held, bool)


def is_texts(held: Any) -> bool:
    return isinstance(held, list) and all(map(is_text, held))


def are_ids(held: Any) -> bool:
    return isinstance(held, list) and all(map(is_id, held))


def are_blocks(held: Any) -> bool:
    """The ids of blocks, each named once: of one named twice the second request would be of a
    block already gone, or back, by the first."""
    return are_ids(held) and len(set(map(bare, held))) == len(held)


def is_place(held: Any) -> bool:
    """A parent as Notion names one, its id under the name of its type; {} where it named none."""
    if not isinstance(held, dict):
        return False
    kind = held.get("type")
    return not held or kind == "workspace" or (is_text(kind) and is_text(held.get(kind)))


def spoiled(what: str, column: str | None, write_id: int) -> str:
    """What a refusal says of `what` in the row of a write, of no form a write keeps; `column`:
    None where `what` is one itself."""
    where = "" if column is None else f" in `{column}`"
    return (f"{what}{where} of the journal row of write {write_id} is not what a write "
            "keeps there")


def missing(what: str, column: str, write_id: int) -> str:
    """And of `what` that every such write keeps, and is not there."""
    return (f"{what} in `{column}` of the journal row of write {write_id} is missing, and a write "
            "keeps it there")
