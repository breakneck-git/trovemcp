"""A page moved under a page or into a collection: where it may go, the POST, the
look after an answer that was lost, and what the move does to the collection it enters
and to the page's values.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any

from trove.flatten import page_parent
from trove.notion import NotionClient, WriteUncertain
from trove.profiles import OP_LEVEL, Profile
from trove.settings import Source, bare, hyphenated
from trove.sync import body_write, page_values, passes, write, write_place, writes_admin
from trove.sync.page_write import PageWrites
from trove.sync.pages import flagged_gone, names_by_id, same_parent
from trove.sync.write_journal import (
    Failed,
    Journal,
    Unknown,
    as_failures,
    before_repeat,
    in_trash,
    look_failed,
    once_sent,
    whether_landed,
)
from trove.sync.write_place import Places
from trove.version import canonical_json
from trove.write_base import OPTION_KINDS, Refused
from trove.write_values import default_option

log = logging.getLogger("trove.sync.write")


class PageMoves:
    """The moves of pages: of `move_page`, and of the revert of one."""

    def __init__(self, conn: sqlite3.Connection, client: NotionClient, places: Places,
                 page_writes: PageWrites) -> None:
        self._conn = conn
        self._client = client
        self._places = places
        self._page_writes = page_writes

    def move(
        self, journal: Journal, profile: Profile, page_id: str, parent: Any, *,
        missing: str | None, expected: dict | None, dry_run: bool, arrived: float,
    ) -> dict:
        """The page moved to `parent` ({"collection"} or {"page_id"}), with level
        admin where Trove holds it and where it goes; the parent it leaves is in
        the row before the POST. `expected` is the Notion parent a revert finds it
        under; otherwise it must be where Trove holds it. A revert takes the level
        where Notion has the page: Trove may hold it where it was before. Both
        places are looked at again before the POST is sent again after a 429, or sent
        the first time once the client paused since, the page under the very parent it
        was found under. `arrived`: when the call came."""
        level = OP_LEVEL["move_page"]
        since = self._client.pauses()
        source, stored = self._places.stored(page_id)
        journal.note(collection=source.name)

        def places(under: dict | None) -> tuple[dict, Source, dict]:
            """The page, under the parent `under` where one is given, and where it goes
            (`_move_target`), both within the rights. The page is read last: where it goes may
            take reads up from there."""
            page = self._places.allow_held(profile, level, source, page_id) if under is None \
                else self._places.at_place(profile, level, page_id, source, under=under)
            asked = self._client.asked()
            target, to = self._move_target(profile, parent, missing, level)
            if self._client.asked() != asked:
                page = self._places.read_again(profile, level, page_id, source, page,
                                               under=write_place.parent_of(page))
            if flagged_gone(page):
                raise in_trash(page_id)
            return page, target, to

        page, target, to = places(expected)
        journal.note(collection=target.name)
        journal.open("pending")
        was = write_place.parent_of(page)
        if same_parent(page_parent(was), page_parent(to)):
            raise Refused("invalid_value", f"page {page_id} is already "
                          f"{write_place.place_text(self._places.named(to))}")
        body: dict[str, Any] = {"parent": to}
        if missing is not None:
            body["missing_properties"] = missing
        journal.update(before_json=canonical_json({"parent": was}),
                       version_before=self._page_writes.version(page))
        moved = {"from": self._places.named(was), "to": self._places.named(to)}
        if dry_run:
            planned = journal.dry_run(
                moved=moved, notion_request={"method": "POST",
                                             "path": f"/v1/pages/{page_id}/move", "body": body})
            if to["type"] == "data_source_id":
                planned["adds_to_schema"], planned["values_lost"] = _move_effects(
                    page, write.stored_schema(self._conn, source),
                    write.stored_schema(self._conn, target), add=missing != "omit")
            return planned
        # Said once: each look holds the page to the very parent it was found under.
        journal.under(to)
        self._places.above(journal, arrived).at(was)

        try:
            with as_failures(), before_repeat(self._client, lambda: places(was), since=since):
                self._client.move_page(page_id, body)
        except WriteUncertain as exc:
            self._move_landed(page_id, was, to, exc.reason)
        with journal.failed_once_sent():
            after, fetched_at = self._page_writes.read_after(journal, page_id)
            answer: dict[str, Any] = {"ok": True, "write_id": journal.id, "moved": moved,
                                      "db_fresh": False}
            version_after = None
            if to["type"] == "data_source_id" and missing != "omit":
                # Notion added to the schema what the page held and it lacked.
                with body_write.in_time(self._client, journal):
                    passes.schema_read_again(self._conn, self._client, target)
            if after is not None:
                schema = write.stored_schema(self._conn, target)
                names = names_by_id(schema)
                written = self._page_writes.write_through(
                    journal, target, schema, after, fetched_at, stored)
                answer["db_fresh"] = written is not None
                answer["page"], version_after = page_values.shown(
                    page_id, after, names,
                    page_values.version_of(
                        self._page_writes.as_written(journal, after, written)))
                answer["version"] = version_after
            journal.end("done", after_json=canonical_json({"parent": to}),
                        version_after=version_after)
            return answer

    def _move_target(
        self, profile: Profile, parent: Any, missing: str | None, level: str
    ) -> tuple[Source, dict]:
        """The collection the page goes to and the parent of the POST."""
        if not isinstance(parent, dict) or len(parent) != 1 \
                or not set(parent) <= {"collection", "page_id"}:
            raise Refused("invalid_value",
                          'parent must be {"collection": "<name>"} or {"page_id": "<id>"}')
        if "collection" in parent:
            source = self._places.in_collection(None, profile, parent, level=level)
            return source, {"type": "data_source_id",
                            "data_source_id": hyphenated(source.data_source_id)}
        if missing is not None:
            raise Refused("invalid_value", "missing_properties is for a move into a "
                          "collection: under a page a page keeps its title alone")
        source, under = self._places.under_page(None, profile, {}, parent["page_id"], level=level)
        return source, {"type": "page_id", "page_id": under["page_id"]}

    def _move_landed(self, page_id: str, was: dict, to: dict, lost: str) -> None:
        """After a lost answer: the page read to see where it is. Where it went, the
        move is done; where it was, it did not land when read; anywhere else, someone
        moved it meanwhile and nobody can tell (`whether_landed`). It is not sent
        again. A bug of ours in the look leaves it unknown too (`once_sent`,
        `look_failed`): the move may have landed."""
        try:
            with once_sent():
                try:
                    now = write_place.parent_of(self._places.get(page_id))
                except Failed as exc:
                    raise Unknown(f"the answer to the move was lost ({lost}) and the page "
                                  f"could not be read to see where it is ({exc.message})"
                                  ) from None
                there = page_parent(now)
                landed = whether_landed(same_parent(there, page_parent(to)),
                                        same_parent(there, page_parent(was)),
                                        f"the answer to the move was lost ({lost})",
                                        "the page, now "
                                        f"{write_place.place_text(self._places.named(now))},")
        except Failed as exc:
            raise look_failed(exc, lost) from None
        if landed:
            log.info("%s: the move landed though its answer was lost (%s)", page_id, lost)
            return
        raise Failed("notion_error", f"the answer to the move was lost ({lost}) and the "
                     "page is where it was: the move did not land when last read; call again")


# A formula is not carried: seen live. A unique id and a verification: not seen live,
# Notion's documentation of the move says so.
_NOT_CARRIED = frozenset({"formula", "unique_id", "verification"})


def _move_effects(
    page: dict, left: dict, entered: dict, *, add: bool
) -> tuple[list[dict], list[dict]]:
    """What a move into a collection does to it and to the page's values: the
    properties it adds to the schema, and the values it loses — of the page as
    read, its properties with a value alone, for Notion adds a property only
    for a value the page has.

    Added, with `add` (missing_properties "add", Notion's default): a property
    the collection has no property of the name of, with the options the page's
    collection gives it, chosen or not; one whose name it has with another type
    as well, `as_new_property`, for Notion adds it under a new name and leaves the
    property there empty. A rollup is listed: whether Notion adds one is not
    known, and a list that says too much warns where one that says too little
    does not.

    Lost, `reason`: "not_carried", a formula (unless the collection has a formula
    of the name: it computes its own), a unique id, a verification;
    "relation_unpaired", a relation but into a one-way relation of the name that
    points where it points, from a one-way one; "option_missing", with `options`,
    the chosen options a property of the name and type has not, for Notion does
    not add them to it; "option_replaced", of a status, with `options` and
    `becomes`, the option the page takes instead: the status's default option
    (seen live), None where the schema names none (what Notion gives then was not
    seen live); "omitted", without `add`, what the collection has no property of the
    name and type of. The title is always kept."""
    have = entered.get("properties") or {}
    known = left.get("properties") or {}
    added: list[dict] = []
    lost: list[dict] = []
    for name, prop in (page.get("properties") or {}).items():
        kind = prop.get("type")
        if kind == "title" or not _has_value(prop):
            continue
        there: dict = have.get(name) or {}
        same = there.get("type") == kind
        if kind in _NOT_CARRIED:
            if not (kind == "formula" and same):
                lost.append({"name": name, "reason": "not_carried"})
        elif kind == "relation":
            if not (same and _one_way_pair(known.get(name), there)):
                lost.append({"name": name, "reason": "relation_unpaired"})
        elif same:
            missing = _options_missing(prop, there)
            if missing and kind == "status":
                lost.append({"name": name, "reason": "option_replaced", "options": missing,
                             "becomes": default_option(there)})
            elif missing:
                lost.append({"name": name, "reason": "option_missing", "options": missing})
        elif not add:
            lost.append({"name": name, "reason": "omitted"})
        else:
            entry: dict[str, Any] = {"name": name, "type": kind}
            # Every option of the collection it leaves, under a new name as well:
            # seen live.
            options = ((known.get(name) or {}).get(kind) or {}).get("options")
            if kind in OPTION_KINDS and options:
                entry["options"] = [o["name"] for o in options]
            if there:
                entry["as_new_property"] = True
            added.append(entry)
    return added, lost


def _has_value(prop: dict) -> bool:
    """Whether a page property as Notion reads it holds a value: of a formula
    or a rollup, its result. A checkbox always does, unchecked too: seen live,
    Notion adds an unchecked one."""
    kind = prop.get("type")
    value = prop.get(kind) if isinstance(kind, str) else None
    if kind in ("formula", "rollup") and isinstance(value, dict):
        inner = value.get("type")
        value = value.get(inner) if isinstance(inner, str) else None
    return value not in (None, [], "", {})


def _one_way_pair(left: dict | None, entered: dict | None) -> bool:
    """Two relation properties, both one-way, that point to one collection."""
    a, b = ((p or {}).get("relation") for p in (left, entered))
    if not (isinstance(a, dict) and isinstance(b, dict)) \
            or writes_admin.two_way(a) or writes_admin.two_way(b):
        return False
    return bare(str(a.get("data_source_id"))) == bare(str(b.get("data_source_id")))


def _options_missing(prop: dict, there: dict) -> list[str]:
    """The options chosen on the page that the collection's property has not."""
    kind = prop["type"]
    if kind not in OPTION_KINDS:
        return []
    value = prop.get(kind)
    chosen = value if isinstance(value, list) else [value]
    offered = {o.get("name") for o in ((there.get(kind) or {}).get("options") or [])}
    return [c["name"] for c in chosen if isinstance(c, dict) and c.get("name") not in offered]
