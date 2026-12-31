"""The form of what a row of the journal holds, looked at before a revert goes by it.

A row whose JSON cannot be read says nothing, and each revert has its words for that. One spoiled
inside is an object still: what a revert reads of it would break the call, or go to Notion as it
is. `check` refuses it before the first request, by the number of the row and the key.

The table has the keys a revert reads, by what the row did (`PageReverts._done_op`); a key it
does not have is not looked at. None is right only where a write keeps it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple

from trove import db
from trove.sync.write_journal import after_of, before_of
from trove.sync.writes_admin import DATABASE_FIELDS
from trove.write_base import Refused
from trove.write_values import is_image, is_rich, is_value

Form = Callable[[Any], bool]


class _ById(NamedTuple):
    """An object with a value of one form under each key: the key at fault is named."""

    form: Form


class _Holds(NamedTuple):
    """The form of each key of `before` and of `after`; `alone`: `before` goes to Notion whole,
    so a key without a form is refused."""

    before: Mapping[str, Form | _ById]
    after: Mapping[str, Form | _ById]
    alone: bool = False


def _is_flag(held: Any) -> bool:
    return isinstance(held, bool)


# None: the page had no such property, or has none since.
_VALUES = _ById(lambda held: held is None or is_value(held))
_PAGE: Mapping[str, Form | _ById] = {"properties": _VALUES, "icon": is_image}
_FIELDS: Mapping[str, Form] = {
    "title": is_rich, "description": is_rich, "icon": is_image, "cover": is_image,
    "is_inline": _is_flag, "is_locked": _is_flag}
_SOURCE = {key: _FIELDS[key] for key in ("title", "icon")}
_DATABASE = {key: _FIELDS[key] for key in DATABASE_FIELDS}
_HOLDS: Mapping[str, _Holds] = {
    "update_page": _Holds(_PAGE, _PAGE),
    "update_page_destructive": _Holds(_PAGE, _PAGE),
    "update_schema": _Holds(_SOURCE, _SOURCE),
    "update_database": _Holds(_DATABASE, _DATABASE, alone=True),
}

# The row, those it undoes up to the write, and every revert below that one: what a revert goes
# by is in no other.
_CHAIN = """
WITH RECURSIVE undone(id) AS (
    SELECT ?
    UNION SELECT one.reverts FROM writes AS one JOIN undone ON one.id = undone.id
    WHERE one.op = 'revert' AND one.reverts IS NOT NULL),
chain(id) AS (
    SELECT id FROM undone
    UNION SELECT one.id FROM writes AS one JOIN chain ON one.reverts = chain.id
    WHERE one.op = 'revert')
SELECT * FROM writes WHERE id IN (SELECT id FROM chain) ORDER BY id
"""


def check(conn: sqlite3.Connection, asked: sqlite3.Row,
          done: Callable[[sqlite3.Row], str]) -> None:
    """`invalid_value` where the row `asked` to be reverted, or another of its chain, holds a
    value of no form its write keeps. `done`: what a row did."""
    for row in db.rows_read(conn, _CHAIN, (asked["id"],)):
        if (holds := _HOLDS.get(done(row))) is None:
            continue
        before = before_of(row)
        for column, held, forms, alone in (
                ("before", before if isinstance(before, dict) else {}, holds.before, holds.alone),
                ("after", after_of(row), holds.after, False)):
            if (key := _spoiled(held, forms, alone=alone)) is not None:
                raise Refused(
                    "invalid_value",
                    f"write {asked['id']} cannot be reverted: {key!r} in `{column}` of the "
                    f"journal row of write {row['id']} is not what a write keeps there; nothing "
                    f"was written: look at what write {asked['id']} wrote and put it back by hand")


def _spoiled(held: Mapping[str, Any], forms: Mapping[str, Form | _ById], *,
             alone: bool) -> str | None:
    """The first key of `held` whose value is not of its form, None where each is."""
    for key, value in held.items():
        form = forms.get(key)
        if form is None:
            if alone:
                return key
        elif not isinstance(form, _ById):
            if not form(value):
                return key
        elif not isinstance(value, dict):
            return key
        else:
            for one, inner in value.items():
                if not form.form(inner):
                    return f"{key}.{one}"
    return None
