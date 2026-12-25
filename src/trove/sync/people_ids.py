"""The ids of the people a write names: in a people property a name may stand in place of
an id, and Notion takes ids alone.

A name is looked for among the users Notion lists (`GET /v1/users`, which leaves guests and
groups out) and the people, bots and groups in the pages Trove holds, the two put together
by id. It is matched as Notion matches an option's (`option_key`), and only where one
alone bears it: any other count is refused with those who may be meant.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping
from typing import Any

from trove.flatten import Person, person_of, persons, strip_people
from trove.notion import (
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    NotionUnavailable,
    RateLimited,
    Stopped,
    next_cursor,
)
from trove.settings import canonical_id
from trove.sync.write_journal import Failed, failure
from trove.write_base import Refused, option_key
from trove.write_values import resolve

# The requests one look for names makes at most: 2,000 users. Past them it is not known
# that a name has one bearer alone.
GETS_MAX = 20
# Of those who may be meant, how many a refusal lists.
SHOWN = 10
# The rows of `pages` taken at a time: the other threads use the connection between.
_BATCH = 500


def found(conn: sqlite3.Connection, client: NotionClient, properties: Mapping[str, Any],
          schema: Mapping[str, Any], kept: Mapping[str, str] | None = None) -> dict[str, str]:
    """The id of each name in the people properties of a write, by the name's `option_key`;
    {} where all are ids. One in `kept`, what an earlier call found, is not looked for
    again. Notion is asked only for a name that is not there, once for all of them."""
    asked: dict[str, tuple[str, str]] = {}
    for field, given in _people(properties, schema).values():
        for name in given:
            if canonical_id(name) is not None:
                continue
            if not name.strip():
                raise Refused("invalid_value", f"{field}: a name is blank")
            asked.setdefault(option_key(name), (field, name))
    ids = {key: kept[key] for key in asked if key in kept} if kept else {}
    if len(ids) < len(asked):
        known = _known(conn, client)
        for key, (field, name) in asked.items():
            if key not in ids:
                ids[key] = _bearer(field, name, known)
    return ids


def put_in(properties: Mapping[str, Any], schema: Mapping[str, Any],
           ids: Mapping[str, str]) -> dict[str, Any]:
    """A copy of `properties` with the names in its people properties as the `ids` that
    `found` gave for them."""
    return {**properties, **{
        key: [value if canonical_id(value) is not None else ids[option_key(value)]
              for value in given]
        for key, (_field, given) in _people(properties, schema).items()}}


def lacked(properties: Mapping[str, Any], schema: Mapping[str, Any]) -> Refused | None:
    """The refusal of the first property the schema lacks that a write gives texts other
    than ids: they may be names, once the schema is read again; None where there is none."""
    for key, value in properties.items():
        if _texts(value) and any(canonical_id(text) is None for text in value):
            try:
                resolve(schema, key)
            except Refused as exc:
                return exc
    return None


def _texts(value: Any) -> bool:
    """Whether it is a list of texts, none of them empty: one that may name people."""
    return isinstance(value, list) and all(isinstance(v, str) and v for v in value)


def _people(properties: Mapping[str, Any],
            schema: Mapping[str, Any]) -> dict[str, tuple[str, list[str]]]:
    """The people properties of a write that hold a list of texts, by the key it gives
    them: the property's name and the list. What else a write may hold, `plan_values`
    refuses in its own words."""
    lists: dict[str, tuple[str, list[str]]] = {}
    for key, value in properties.items():
        if not _texts(value):
            continue
        try:
            prop = resolve(schema, key)
        except Refused:
            continue
        if prop.get("type") == "people":
            lists[key] = (prop["name"], value)
    return lists


def _known(conn: sqlite3.Connection, client: NotionClient) -> dict[str, Person]:
    """Everyone a name may be of, by id. The name in the list of users is the one now: it
    stands over that of a page, which may be of before a rename."""
    listed = _users(client)
    known: dict[str, Person] = {}
    for given, read_at in _on_pages(conn):
        known[given["id"]] = person_of(given, read_at).over(known.get(given["id"]))
    for user in listed:
        person = person_of(user, None)
        if person.name is not None or user["id"] not in known:
            known[user["id"]] = person
    return known


def _users(client: NotionClient) -> list[dict]:
    """Every user Notion lists, no more of each than Trove keeps of a person; refused past
    `GETS_MAX` requests."""
    users: list[dict] = []
    cursor: str | None = None
    for _ in range(GETS_MAX):
        try:
            answer = client.list_users(cursor)
            cursor = next_cursor(answer, cursor)
        except NotionHTTPError as exc:
            if exc.status == 403:
                raise Refused(
                    "invalid_value",
                    "a person is found by name only with the right to read the users of the "
                    "workspace, which this integration does not have: give it *Read user "
                    "information without email addresses* in Notion, or give the id of each "
                    "person",
                ) from None
            raise failure(exc) from None
        except (RateLimited, NotionUnavailable, NotionIncomplete, Stopped) as exc:
            raise failure(exc) from None
        listed = strip_people(answer.get("results"))
        if not isinstance(listed, list) or not all(
                isinstance(user, dict) and isinstance(user.get("id"), str)
                and isinstance(user.get("name"), str | None) for user in listed):
            raise Failed("notion_error", "the users answer holds no list of users")
        users += listed
        if cursor is None:
            return users
    raise Refused(
        "invalid_value",
        f"the workspace has more users than the {GETS_MAX} requests a look for a name takes "
        "can list, so it is not known who alone bears it: give the id of each person",
    )


def _on_pages(conn: sqlite3.Connection) -> Iterator[tuple[Mapping[str, Any], str | None]]:
    """The people, bots and groups in the pages Trove holds, those gone left out, each with
    when its page was read."""
    after = 0
    while True:
        rows = conn.execute(
            "SELECT rowid, props_json, fetched_at FROM pages WHERE rowid > ? "
            "AND gone_at IS NULL AND (instr(props_json, '\"user\"') "
            "OR instr(props_json, '\"group\"')) ORDER BY rowid LIMIT ?",
            (after, _BATCH)).fetchall()
        for _rowid, props_json, read_at in rows:
            for prop in json.loads(props_json).values():
                if isinstance(prop, dict):
                    for given in persons(prop):
                        yield given, read_at
        if len(rows) < _BATCH:
            return
        after = rows[-1][0]


def _bearer(field: str, name: str, known: Mapping[str, Person]) -> str:
    """The id of the one who bears `name`; refused with those who do, or with those whose
    name has it in it."""
    wanted = option_key(name)
    names = {uid: option_key(person.name) for uid, person in known.items()
             if person.name is not None}
    bearers = [uid for uid, held in names.items() if held == wanted]
    if len(bearers) == 1:
        return bearers[0]
    if bearers:
        raise Refused("invalid_value", f"{field}: {len(bearers)} are named {name!r}, give the "
                      f"id of the one meant: {_shown(bearers, known)}")
    alike = [uid for uid, held in names.items() if wanted in held]
    raise Refused(
        "invalid_value",
        f"{field}: no one is named {name!r} among the users Notion lists and the people and "
        "groups in the pages Trove holds; give the whole name, or the id"
        + (f". The names that have it: {_shown(alike, known)}" if alike else ""))


def _shown(uids: list[str], known: Mapping[str, Person]) -> str:
    """`'<name>' (<type>, <id>)` of the first `SHOWN` by name, and how many are left."""
    ordered = sorted(uids, key=lambda uid: (option_key(known[uid].name or ""), uid))
    more = len(ordered) - SHOWN
    return ", ".join(f"{known[uid].name!r} ({known[uid].type or 'type not told'}, {uid})"
                     for uid in ordered[:SHOWN]) + (f" and {more} more" if more > 0 else "")
