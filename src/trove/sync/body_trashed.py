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

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from trove import body
from trove.settings import bare, is_id

# The keys of `after_json`. `as_read` is a question: how the one block was read whose trash may
# land yet. The other two are what came of blocks gone, and stay in the row: `edit_trashed`, those
# someone edited first, or moved; `edit_unsure`, those of which that is not known.
AS_READ = "as_read"
EDIT_TRASHED = "edit_trashed"
EDIT_UNSURE = "edit_unsure"
# In the row of a delete_blocks: its blocks a DELETE of which had no answer, and is not known to
# have been carried out. It may land after the revert brought the block back.
LATE_TRASH = "late_trash"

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


def blocks_in(progress: Mapping[str, Any], key: str) -> list[str]:
    """The blocks a row, `progress` in it, names under `key`, one of the lists above; what of it is
    no id, or no list, is none."""
    held = progress.get(key)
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


def joined(told: Mapping[str | None, Fate],
           more: Mapping[str | None, Fate]) -> dict[str | None, Fate]:
    """What is `told` of blocks, with what is found of them after (`more`): that it is not known
    of one says nothing against what is told of it already."""
    return {**told, **{block_id: fate for block_id, fate in more.items()
                       if fate is not Fate.NOT_KNOWN or block_id not in told}}


@dataclass
class Gone:
    """What a call found of such blocks: by id, what came of each (None: a block its row does not
    name)."""

    fates: dict[str | None, Fate] = field(default_factory=dict)

    def seen(self, block_id: str | None, now: Mapping[str, Any] | None,
             was: dict[str, Any] | None, page_id: str, *, answered: bool = False) -> bool:
        """The block found gone (`fate_of`); whether there is something to say of it.
        `answered`: `now` is the answer to the request that took it, sent once the body was read
        with all in the block: that nobody edited that meanwhile is not put in doubt, as it is not
        of any other block. A request that lost its answer may have landed any time after."""
        fate = fate_of(now, was, page_id)
        if fate is None or fate is Fate.NOT_KNOWN and answered:
            return False
        self.fates[block_id] = fate
        return True

    def kept(self, progress: Mapping[str, Any]) -> dict[str, Any]:
        """`progress`, the `after_json` of a row, with what tells it to the calls after."""
        named = {key: [block_id for block_id, fate in self.fates.items()
                       if block_id is not None and (fate is Fate.NOT_KNOWN) is (key == EDIT_UNSURE)]
                 for key in (EDIT_TRASHED, EDIT_UNSURE)}
        return _both(progress, named)

    def words(self, before: Mapping[str | None, Fate] | None = None) -> str | None:
        """What an answer says of them, with what the rows `before` tell of others; None: there
        is nothing to say."""
        return "; ".join(
            fate.value.format("the block that write sent to the trash last" if block_id is None
                              else f"block {block_id}")
            for block_id, fate in joined(before or {}, self.fates).items()) or None


def _both(progress: Mapping[str, Any], more: Mapping[str, Any]) -> dict[str, Any]:
    """`progress`, each of the two lists in it with the blocks `more` names there too."""
    named = {key: [*dict.fromkeys([*blocks_in(progress, key), *blocks_in(more, key)])]
             for key in (EDIT_TRASHED, EDIT_UNSURE)}
    return {**progress, **{key: blocks for key, blocks in named.items() if blocks}}


def told_in(progress: Any) -> dict[str | None, Fate]:
    """What a row, `progress` in it, tells of such blocks: one in both lists was edited."""
    if not isinstance(progress, dict):
        return {}
    return {**dict.fromkeys(blocks_in(progress, EDIT_UNSURE), Fate.NOT_KNOWN),
            **dict.fromkeys(blocks_in(progress, EDIT_TRASHED), Fate.EITHER)}


def told_by_stopped(own: Mapping[str, Any], keeps: Mapping[str, Any]) -> dict[str, Any]:
    """`keeps`, what the row of a call whose daemon stopped is closed with, and what `own`, its
    `after_json` till then, tells of blocks gone. How the last it was to trash was read is asked
    of `own` as it is closed, and tells nothing after but this: a revert keeps that before its
    first request only where it has blocks to trash alone (`body_write.Writer.last_read`), and one
    that wrote some first says how many. So it wrote none, and had none to write, which the row
    says from then on."""
    none = {"written": 0, "of": 0} if held_as_read(own) and "written" not in own else {}
    return _both({**{key: held for key, held in keeps.items() if key != AS_READ}, **none}, own)
