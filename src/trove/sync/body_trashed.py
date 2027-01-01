"""What went to the trash with a block of a body whose trash had no outcome known.

An answer to the DELETE of a block is lost, or the daemon stops as it goes: the request may land
at any time after, and take with the block what someone did to it meanwhile. Notion gives that
block by its id from the trash still, with its text, its parent and whether it has blocks in it,
and lists none of those. So it is told from how it was read before (`as_read`), which the row of
the write keeps, by one rule (`fate_of`), wherever a call finds such a block in the trash; and the
answer of that call says it (`Gone`), and each after it, by its row (`told_in`). They are words
alone: no revert goes another way for them, and a key that is not of its form is no key.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from trove import body
from trove.settings import bare, is_id

# The keys of `after_json`. `as_read`: how the one block was read whose trash may land yet; and
# where that one is no more among those left, whether someone edited it first is not known.
# `edit_trashed`: the blocks someone edited first, or moved.
AS_READ = "as_read"
EDIT_TRASHED = "edit_trashed"

_HISTORY = "the page history in Notion"
# What the refusal says of a write that kept no block it sent to the trash.
MAY_HAVE_GONE = ("an edit someone made of a block as the write ran may have gone to the trash with "
                 f"it: {_HISTORY} has it")


class Fate(Enum):
    """What came of such a block, in the words an answer says it in."""

    EDITED = ("someone edited {} before its trash landed: the edit went to the trash with it, and "
              f"{_HISTORY} has it")
    MOVED = ("someone moved {} to another place before its trash landed: it went to the trash "
             f"there, and {_HISTORY} has it")
    AWAY = ("someone moved {} to another place, and its trash may land there yet: "
            f"{_HISTORY} has it then")
    EITHER = ("someone edited or moved {} before its trash landed: that went to the trash with "
              f"it, and {_HISTORY} has it")
    NOT_KNOWN = ("whether someone edited {}, or a block in it, before its trash landed is not "
                 f"known: {_HISTORY} tells")


def parent_of(block: Mapping[str, Any]) -> tuple[str, str]:
    """The type and the id of the parent Notion names for a block; "" where it names none."""
    parent = block.get("parent") or {}
    kind = str(parent.get("type") or "")
    return kind, str(parent.get(kind) or "")


def as_read(block: Mapping[str, Any]) -> dict[str, Any]:
    """How a block is read, for `fate_of`: its own content, and whether there are blocks in it."""
    return {"id": block["id"], "own": body.own_version(block),
            **({"inside": True} if block.get("has_children") else {})}


def held_as_read(progress: Any) -> dict[str, Any] | None:
    """What a row, `progress` in it, keeps as `as_read`; None for nothing, or another form."""
    held = progress.get(AS_READ) if isinstance(progress, dict) else None
    return held if isinstance(held, dict) and is_id(held.get("id")) \
        and isinstance(held.get("own"), str) and held.get("inside", True) is True else None


def _held_edited(progress: Mapping[str, Any]) -> list[str]:
    held = progress.get(EDIT_TRASHED)
    return [block_id for block_id in held if is_id(block_id)] if isinstance(held, list) else []


def fate_of(now: Mapping[str, Any] | None, was: Mapping[str, Any] | None,
            page_id: str) -> Fate | None:
    """What came of a block of the top level of page `page_id` that is no more in its body:
    `now`, as Notion gives it by its id (None: it could not be read), and `was`, how it was read
    before (`as_read`; None: not kept). None: it went to the trash as it was."""
    if now is None:
        return Fate.NOT_KNOWN
    if not now.get("in_trash"):
        return Fate.AWAY
    parent_id = parent_of(now)[1]
    if parent_id and bare(parent_id) != bare(page_id):
        return Fate.MOVED
    if was is None:
        return Fate.NOT_KNOWN
    found = as_read(now)
    if found["own"] != was["own"] or ("inside" in found) != ("inside" in was):
        return Fate.EDITED
    return Fate.NOT_KNOWN if "inside" in was else None


@dataclass
class Gone:
    """What a call found of such blocks: by id, what came of each (`fates`; None: a block its
    row does not name), and how the last of those not known was read (`unsure`)."""

    fates: dict[str | None, Fate] = field(default_factory=dict)
    unsure: dict[str, Any] | None = None

    def seen(self, block_id: str | None, now: Mapping[str, Any] | None,
             was: dict[str, Any] | None, page_id: str, *, just_read: bool = False) -> bool:
        """The block found gone (`fate_of`); whether there is something to say of it.
        `just_read`: a request of this call took it, sent once the body was read with all in
        the block: that nobody edited that meanwhile is not put in doubt, as it is not of any
        other block."""
        fate = fate_of(now, was, page_id)
        if fate is None or fate is Fate.NOT_KNOWN and just_read:
            return False
        self.fates[block_id] = fate
        if fate is Fate.NOT_KNOWN:
            self.unsure = was if now is None else as_read(now)
        return True

    def kept(self, progress: Mapping[str, Any]) -> dict[str, Any]:
        """`progress`, the `after_json` of a row, with what tells it to the calls after. One
        `as_read` is kept: that of a block not known, else the one `progress` has."""
        edited = [*_held_edited(progress), *(
            block_id for block_id, fate in self.fates.items()
            if block_id is not None and fate is not Fate.NOT_KNOWN)]
        return {**progress, **({EDIT_TRASHED: [*dict.fromkeys(edited)]} if edited else {}),
                **({AS_READ: self.unsure} if self.unsure is not None else {})}

    def words(self, before: Mapping[str | None, Fate] | None = None) -> str | None:
        """What an answer says of them, with what the rows `before` tell of others; None: there
        is nothing to say."""
        return "; ".join(
            fate.value.format("the block that write sent to the trash last" if block_id is None
                              else f"block {block_id}")
            for block_id, fate in {**(before or {}), **self.fates}.items()) or None


def patched(kept: dict[str, Any]) -> dict[str, Any]:
    """`kept` as it is merged into the object of a row (`Journal.sending`), which would leave of
    the `as_read` there what this one does not say."""
    held = kept.get(AS_READ)
    return kept if held is None else {**kept, AS_READ: {"inside": None, **held}}


def told_in(progress: Any, *, ended: bool) -> dict[str | None, Fate]:
    """What a row, `progress` in it, tells of such blocks. `ended`: the call closed it itself, or
    one after it did; else the block it says was read may not have gone."""
    if not isinstance(progress, dict):
        return {}
    told: dict[str | None, Fate] = dict.fromkeys(_held_edited(progress), Fate.EITHER)
    unsure, left = held_as_read(progress), progress.get("left")
    # With `versions` the trash of the first left may land yet.
    yet = "versions" in progress and (
        not isinstance(left, list) or unsure is not None and unsure["id"] in left)
    if ended and unsure is not None and not yet:
        told.setdefault(unsure["id"], Fate.NOT_KNOWN)
    return told


def told_by_stopped(own: Mapping[str, Any], keeps: dict[str, Any],
                    blocks: Collection[str]) -> dict[str, Any]:
    """`keeps`, what the row of a call whose daemon stopped is closed with, and what `own`, its
    `after_json` till then, tells of blocks gone before those it was to trash (`blocks`): how one
    of these was read is asked of `own` as it is closed, and tells nothing after."""
    unsure = held_as_read(own)
    edited = [*dict.fromkeys([*_held_edited(keeps), *_held_edited(own)])]
    return {**{key: held for key, held in keeps.items() if key != AS_READ},
            **({EDIT_TRASHED: edited} if edited else {}),
            **({AS_READ: unsure} if unsure is not None and unsure["id"] not in blocks else {})}
