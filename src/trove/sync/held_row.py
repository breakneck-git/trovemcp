"""The form of what a row of the journal holds, looked at before a revert goes by it.

A row whose JSON cannot be read says nothing, and each revert has its words for that. One spoiled
inside is an object still: what a revert reads of it would break the call, or go to Notion as it
is. `check` refuses it before anything is written, by the number of the row and the key: one of the
table, for any other is text of the row itself, which the refusal does not repeat.

The table has the keys a revert reads, by what the row did (`PageReverts._done_op`); a key it
does not have is not looked at. None is right only where a write keeps it. A key that is not
there is right too, but for one a revert cannot go without (`_Needs`).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

from trove.profiles import TRASH_LEVEL
from trove.settings import bare, is_id
from trove.sync.attach_revert import TAKE_OFF
from trove.sync.row_form import (
    Form,
    are_ids,
    is_count,
    is_flag,
    is_id_or_none,
    is_place,
    is_text,
    is_texts,
    missing,
    spoiled,
)
from trove.sync.write_journal import (
    UNKNOWN,
    UNSENT,
    after_of,
    before_of,
    broke_once_sent,
    chain_of,
    past_keep,
)
from trove.sync.writes_admin import DATABASE_FIELDS, VIEW_CLEARED
from trove.version import canonical_json
from trove.write_base import Refused
from trove.write_values import is_image, is_rich, is_value


class _ById(NamedTuple):
    """An object with a value of one form under each key, which is an id; `key`: the form of
    that, where it is one of a page or a block."""

    form: Form
    key: Form = is_text


class _Needs(NamedTuple):
    """Keys of `after`, one of which at least is in every row that is as `where` says."""

    where: Callable[[sqlite3.Row], bool]
    one_of: tuple[str, ...]


class _Agree(NamedTuple):
    """Two keys of `after` that tell of the same blocks: a row that has both, and where what they
    hold does not `agree`, is spoiled in one, and nothing tells which."""

    one: str
    other: str
    agree: Callable[[Any, Any], bool]


class _Short(NamedTuple):
    """A key of `after`, a list that names fewer blocks than the rest of the row says it does
    where the row is as `where` says."""

    key: str
    where: Callable[[sqlite3.Row], bool]


class _Holds(NamedTuple):
    """The form of each key of `before` and of `after`; `alone`: `before` goes to Notion whole,
    so a key without a form is refused, and so, of a write done, is a `before` without a key
    `after` has: the write keeps the same keys in both, and that one would not be put back."""

    before: Mapping[str, Form | _ById]
    after: Mapping[str, Form | _ById]
    alone: bool = False
    needs: tuple[_Needs, ...] = ()
    agree: tuple[_Agree, ...] = ()
    short: tuple[_Short, ...] = ()


def _are_kinds(held: Any) -> bool:
    """The types of the pages and databases a delete_blocks found in its blocks."""
    return is_texts(held) and all(kind in TRASH_LEVEL for kind in held)


def _are_blocks(held: Any) -> bool:
    """The ids of blocks, each named once: of one named twice the second request would be of a
    block already gone, or back, by the first."""
    return are_ids(held) and len(set(map(bare, held))) == len(held)


def _one_or_two(held: Any) -> bool:
    """What tells the body after a trash with no answer: as it did not land, and as it did."""
    return is_texts(held) and len(held) in (1, 2)


def _by_lost_trash(row: sqlite3.Row) -> bool:
    """Whether the row is of a replace_body whose revert goes by how many of the blocks before it
    went to the trash: the answer to one was lost, and it is still to be found whether it did
    (`body_revert.Reverts.replaced`), or was found to have, the first of them."""
    after = after_of(row)
    return row["op"] == "replace_body" and (
        (row["state"] == UNKNOWN and "versions" in after) or after.get("first_lost") is True)


def _wrote_unnamed(row: sqlite3.Row) -> bool:
    """Whether the row of a write that names the blocks it made says that it wrote some, and
    names none. One whose answer did not tell which it made (`made_whole`) has its own refusal."""
    after = after_of(row)
    return bool(after.get("written")) and after.get("made") == [] \
        and after.get("made_whole") is not False


def _left_unnamed(row: sqlite3.Row) -> bool:
    """Whether a revert that ended at a trash names fewer blocks left than it had still to trash
    itself: it may leave more, for the next call."""
    after = after_of(row)
    return {"versions", "left", "trashed", "of_old"} <= after.keys() \
        and len(after["left"]) < after["of_old"] - after["trashed"]


def _trashed_unnamed(row: sqlite3.Row) -> bool:
    """Whether a delete_blocks that is done names no block it trashed."""
    return row["op"] == "delete_blocks" and row["state"] == "done" \
        and not after_of(row).get("trashed_ids")


def _stood(block_ids: list[str], siblings: Mapping[str, list[str]]) -> bool:
    """Whether a delete_blocks kept where each of its blocks stood."""
    return set(block_ids) <= {block_id for stood in siblings.values() for block_id in stood}


def _is_view_name(held: Any) -> bool:
    return is_text(held) and held != ""


def _is_null_or(kind: type) -> Form:
    return lambda held: held is None or isinstance(held, kind)


def _is_file_put(row: sqlite3.Row) -> bool:
    """Whether the row is of an attach_file that ended done, and says of which file: any other
    has the refusals of its own revert (`attach_repeat.kept_by`), and its place once it is done."""
    return row["state"] == "done" and is_text(after_of(row).get("name"))


# None: the page had no such property, or has none since.
_VALUES = _ById(lambda held: held is None or is_value(held))
_PAGE: Mapping[str, Form | _ById] = {"properties": _VALUES, "icon": is_image}
_FIELDS: Mapping[str, Form] = {
    "title": is_rich, "description": is_rich, "icon": is_image, "cover": is_image,
    "is_inline": is_flag, "is_locked": is_flag}
_SOURCE = {key: _FIELDS[key] for key in ("title", "icon")}
_DATABASE = {key: _FIELDS[key] for key in DATABASE_FIELDS}
# Of any write of blocks, and of the revert of one: what it made, wrote, trashed and left. The
# lists of its blocks agree with one another where each names one by the same text that is no id:
# only the form of it keeps that out of a request.
_BLOCKS: Mapping[str, Form | _ById] = {
    **dict.fromkeys(("made", "left", "trashed_ids", "restored_ids"), _are_blocks),
    "versions": _one_or_two,
    **dict.fromkeys(("written", "of", "trashed", "of_old", "at_start"), is_count),
    **dict.fromkeys(("made_whole", "copied", "first_lost", UNSENT), is_flag),
    "left_as": is_text, "may_go": is_id,
    "own": _are_kinds, "siblings": _ById(are_ids, key=is_id),
    "stood_after": _ById(is_id_or_none, key=is_id), "reads": _ById(is_count)}
# A revert that wrote the body before back (`copied`) says which blocks it had still to trash.
_BODY = _Holds({}, _BLOCKS, needs=(
    _Needs(lambda row: after_of(row).get("copied") is True, ("left",)),
    # Kept together: an append of before either was kept says neither.
    _Needs(lambda row: "made_whole" in after_of(row), ("made",)),
    _Needs(_by_lost_trash, ("trashed",)), _Needs(_by_lost_trash, ("of_old",))),
    agree=(
        _Agree("siblings", "stood_after",  # of the same parents
               lambda stood, before: set(map(bare, stood)) == set(map(bare, before))),
        _Agree("may_go", "left", lambda block_id, left: block_id in left),
        _Agree("left", "siblings", _stood), _Agree("trashed_ids", "siblings", _stood),
        _Agree("trashed_ids", "left", lambda trashed, left: _are_blocks([*trashed, *left])),
        # It ended at the trash of the first of them.
        _Agree("versions", "left", lambda _versions, left: bool(left))),
    short=(_Short("made", _wrote_unnamed), _Short("left", _left_unnamed),
           _Short("trashed_ids", _trashed_unnamed)))
_PLACE = {"parent": is_place}
_TRASHED = {"in_trash": is_flag}
# `path_hash` is not in every row that is done: Notion may give no link of the file.
_FILE = _Holds({}, {
    **dict.fromkeys(("block_id", "upload_id"), is_id),
    **dict.fromkeys(("property", "path_hash"), is_text),
    "namesakes": is_texts}, needs=(_Needs(_is_file_put, ("block_id", "property")),))
# What tells the page as the write left it (`page_values.Left`).
_LEFT: Mapping[str, Form | _ById] = {
    "fields": _ById(is_text), "icon": is_image, "cover": is_image}
# By property, pages in the trash: `in_trash`, those a relation kept and did not show;
# `lost_links`, those whose link the list written took out.
_WRITTEN: Mapping[str, Form | _ById] = {
    **_PAGE, "fields": _LEFT["fields"], "in_trash": _ById(are_ids),
    "lost_links": _ById(are_ids), "not_as_asked": is_texts}
_VIEW = {"name": _is_view_name,
         **{key: _is_null_or(kind) for key, kind in VIEW_CLEARED.items()}}
_HOLDS: Mapping[str, _Holds] = {
    "append_body": _BODY,
    "replace_body": _BODY,
    "delete_blocks": _BODY,
    # One stopped before it read the body names none yet.
    "update_block": _Holds({}, {"block_id": is_id}, needs=(
        _Needs(lambda row: row["state"] == "done", ("block_id",)),)),
    "move_page": _Holds(_PLACE, _PLACE),
    "create_page": _Holds({}, {
        **_LEFT, "body_version": is_text, "left_as": is_text, "properties": _VALUES}),
    "trash_page": _Holds(_TRASHED, _LEFT),
    "restore_page": _Holds(_TRASHED, {**_LEFT, "body_version": is_text}),
    "update_page": _Holds(_PAGE, _WRITTEN),
    "update_page_destructive": _Holds(_PAGE, _WRITTEN),
    "update_schema": _Holds(_SOURCE, _SOURCE),
    "update_database": _Holds(_DATABASE, _DATABASE, alone=True),
    "trash_database": _Holds(_TRASHED, {}),
    "restore_database": _Holds(_TRASHED, {}),
    "update_view": _Holds(_VIEW, {}, alone=True),
    "attach_file": _FILE,
    TAKE_OFF: _Holds({}, {"namesakes": is_texts}),
}

# What a write of a body says it moved, where it moved nothing.
_MOVED_NONE: Mapping[str, Any] = {"written": 0, "trashed": 0, "trashed_ids": [], "restored_ids": []}
# What a revert that goes on from another, not done, takes from its `after_json`; and what is said
# there of these where nothing is to go on from.
_GOES_ON_BY = {*_BLOCKS, "namesakes"}
_SAYS_NONE = (canonical_json({}), canonical_json({UNSENT: True}))


def _wrote_nothing(row: sqlite3.Row) -> bool:
    """Whether Notion took nothing of the write, as its row says: it was refused or only shown, or
    failed with no request landed and no block moved. It has nothing to undo, and is told so
    whatever the rows it was to undo hold."""
    if row["state"] in ("refused", "dry_run"):
        return True
    after = after_of(row)
    return row["state"] == "failed" and not broke_once_sent(row) and all(
        canonical_json(after.get(key, none)) == canonical_json(none)
        for key, none in _MOVED_NONE.items())


def _gone_by(row: sqlite3.Row, asked: sqlite3.Row) -> bool:
    """Whether the revert of `asked` may go by what `row` of its chain holds. By its own it does,
    and by one done. Another tells it only where to go on from: nothing where it left no version of
    a body and says no more of it than that no request went (`_GOES_ON_BY`), or wrote nothing.
    Each call that failed leaves one more such row: told by the row alone, so that they cost the
    next call no read."""
    if row["id"] == asked["id"] or row["state"] == "done" or row["version_after"] is not None:
        return True
    says = {key: held for key, held in after_of(row).items() if key in _GOES_ON_BY}
    return canonical_json(says) not in _SAYS_NONE and not _wrote_nothing(row)


def check(conn: sqlite3.Connection, asked: sqlite3.Row,
          done: Callable[[sqlite3.Row], str]) -> None:
    """`invalid_value` where the row `asked` to be reverted, or another of its chain, holds a
    value of no form its write keeps, or lacks a key it always does. `done`: what a row did.
    One past the keep of the journal has no revert, and is told so whatever is left in it."""
    if _wrote_nothing(asked):
        return
    for row in chain_of(conn, asked["id"]):
        if not _gone_by(row, asked) or past_keep(row) or (holds := _HOLDS.get(done(row))) is None:
            continue
        before, after = before_of(row), after_of(row)
        for column, held, forms, alone in (
                ("before", before if isinstance(before, dict) else {}, holds.before, holds.alone),
                ("after", after, holds.after, False)):
            if (what := _spoiled(held, forms, alone=alone)) is not None:
                raise _refused(asked, spoiled(what, column, row["id"]))
        if holds.alone and row["state"] == "done" and isinstance(before, dict) \
                and (lost := after.keys() - before.keys()):
            key = min(lost)
            raise _refused(asked, missing(
                repr(key) if key in holds.before else "a key", "before", row["id"]))
        for one, other, agree in holds.agree:
            if one in after and other in after and not agree(after[one], after[other]):
                raise _refused(asked, spoiled(f"{one!r}, or {other!r}", "after", row["id"]))
        for short in holds.short:
            if short.where(row):
                raise _refused(asked, spoiled(repr(short.key), "after", row["id"]))
        for needs in holds.needs:
            if needs.where(row) and not any(key in after for key in needs.one_of):
                raise _refused(asked, missing(repr(needs.one_of[0]), "after", row["id"]))


def _refused(asked: sqlite3.Row, why: str) -> Refused:
    return Refused(
        "invalid_value",
        f"write {asked['id']} cannot be reverted: {why}; nothing was written: look at what write "
        f"{asked['id']} wrote and put it back by hand")


def _spoiled(held: Mapping[str, Any], forms: Mapping[str, Form | _ById], *,
             alone: bool) -> str | None:
    """What of `held` is not of its form first, as the refusal names it; None where all is."""
    for key, value in held.items():
        form = forms.get(key)
        if form is None:
            if alone:
                return "a key"
        elif not isinstance(form, _ById):
            if not form(value):
                return repr(key)
        elif not isinstance(value, dict):
            return repr(key)
        elif not all(map(form.form, value.values())):
            return f"a value of {key!r}"
        elif not all(map(form.key, value)):
            return f"a key of {key!r}"
    return None
