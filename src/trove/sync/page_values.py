"""What a write reads in the properties of a page, and what it says of them: which
changed since a version, which came cut, what of theirs it loses, what its row
keeps. Nothing here asks Notion or the database: a page, a row and the plan of a
write are given.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from functools import cache
from typing import Any, NamedTuple

from trove.api_limits import REQUEST_BYTES_MAX, check_size
from trove.errors import UnknownType
from trove.flatten import (
    READ_ONLY_TYPES,
    PageMeta,
    capped,
    flatten_page,
    flatten_value,
    hosted,
    page_url,
    path_hash,
    strip_file,
    strip_volatile,
)
from trove.settings import bare
from trove.sync.pages import by_id, flagged_gone, names_by_id, props_as_read
from trove.sync.write_journal import Failed, before_of
from trove.tool_names import LIST_WRITES
from trove.version import (
    CAPPED,
    canonical_json,
    normalize_whole,
    normalize_writable,
    page_version,
)
from trove.write_base import (
    TEXT_MAX,
    Refused,
    kept_text,
    left_out,
    line_breaks,
    option_key,
)
from trove.write_values import (
    LINES,
    RELATION_MAX,
    Planned,
    given_option,
    hosted_names,
    is_option,
    landed,
    plain,
    plan,
    resolve,
    restore,
    with_kept,
)

# The icon of an update not written: absent from its rows, left alone by its PATCH.
KEEP = object()
# What of a page no version of it tells, its trash flag aside, by the keys of Notion's answer.
LOOKS = ("icon", "cover")
# The way out of a version_conflict when no other is named.
READ_AGAIN = "read it again"


def changed(read: Read, held: Mapping[str, Any], held_cut: Mapping[str, Any] | None,
            names: Mapping[str, str]) -> list[str]:
    """The properties whose writable value differs between the page as `read` now,
    its lists whole, and `held`: what the caller did not see. `held_cut`: the
    lists of `held` that could not be read whole, as `page_version` takes them;
    None for `held` as a page object gives it, its lists of 25 or more cut. A list
    not whole on either side cannot be told apart and is left out, unless it is
    longer than Trove reads on one side alone."""
    live, cut_now = read
    over = over_limit(cut_now) ^ over_limit(held_cut or {})
    changed = []
    for pid in set(live) | set(held):
        now, was = live.get(pid) or {}, held.get(pid) or {}
        if (now.get("type") or was.get("type")) in READ_ONLY_TYPES:
            continue
        both = (normalize_whole(pid, now, cut_now), normalize_whole(pid, was, held_cut))
        # Longer than Trove reads on one side alone: not the same list.
        if pid in over or (CAPPED not in both and both[0] != both[1]):
            changed.append(names.get(pid, pid))
    return sorted(changed)


def held_cut(stored: sqlite3.Row) -> dict[str, Any]:
    """The lists of a stored page that the sync could not read whole."""
    return json.loads(stored["incomplete_json"]) if stored["incomplete_json"] else {}


def held_unread(stored: sqlite3.Row, names: Mapping[str, str]) -> list[str]:
    """The names of the lists a stored page holds cut by a reading that failed:
    not one longer than Trove reads (`not_read`)."""
    cut = held_cut(stored)
    return not_read(((pid, names.get(pid, pid)) for pid in cut), cut)


def shown(page_id: str, page: dict, names: Mapping[str, str], version: str) -> tuple[dict, str]:
    """A page object as `query` shows it, and its `version` (`PageWrites.version`):
    the answer of a write."""
    props = props_as_read(page)
    meta = PageMeta(
        id=page_id, url=page_url(page_id), created_time=page.get("created_time", ""),
        last_edited_time=page.get("last_edited_time", ""), in_trash=flagged_gone(page),
        version=version,
    )
    return flatten_page(readable(props), meta, dict(names)), version


def readable(props: dict) -> dict:
    """The properties the flattener has a rule for; a type it lacks is left out of
    the answer, as `query` leaves it out."""
    readable = {}
    for pid, prop in props.items():
        try:
            flatten_value(prop)
        except UnknownType:
            continue
        readable[pid] = prop
    return readable


# A page's properties by id with its lists of 25 or more read whole, and the ids of
# those that could not be, with why (`relations.complete`): `PageWrites.read_whole`.
Read = tuple[dict[str, Any], dict[str, dict[str, Any]]]
# Of such a list, the words of what stopped its reading, where that was the deadline of the call.
OUT_OF_TIME = "out_of_time"


def version_of(read: Read) -> str:
    whole, incomplete = read
    return page_version(strip_volatile(whole), incomplete)


# The mark of a list a reading failed on (`unread_in`), apart from that of one longer than
# Trove reads, which a version takes for the same (CAPPED).
UNREAD = "unread"


def fields_of(read: Read) -> dict[str, str]:
    """Each property the version of the page as `read` is of, by id, as a mark of its value:
    what the row of a write keeps (`fields`), for the version tells a property that came to
    the page or left it since from no edit, nor a list that was not read (`UNREAD`)."""
    whole, incomplete = read
    unread = unread_in(incomplete)
    return {
        pid: UNREAD if pid in unread else _mark(normalize_whole(pid, prop, incomplete))
        for pid, prop in strip_volatile(whole).items() if prop.get("type") not in READ_ONLY_TYPES
    }


def _mark(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()[:16]


_CUT = _mark(CAPPED)


def _by_version(mark: str) -> str:
    """`mark` as a version tells it from another."""
    return _CUT if mark == UNREAD else mark


@dataclass(frozen=True)
class Left:
    """The page as the write being reverted left it: `fields`, those its row keeps
    (`fields_of`), None for a row of an older version. `trash`: the revert sends the page to
    the trash, and what came to it since with it. `made`: the write made the page, and sent
    no list longer than Trove reads: a request reads as many as a write sends. `icon`, `cover`:
    those its row keeps (`looks_of`), `KEEP` where it keeps none."""

    fields: Mapping[str, str] | None
    trash: bool = False
    made: bool = False
    icon: Any = KEEP
    cover: Any = KEEP

    def came(self, read: Read) -> dict[str, Any]:
        """The properties of the page as `read` that came to it since."""
        return {} if self.fields is None else {
            pid: read[0][pid] for pid in fields_of(read) if pid not in self.fields}

    def stopping(self, read: Read, schema: Mapping[str, Any]) -> set[str]:
        """The ids of the properties that stop the revert, the page as `read`: one of another
        value than the write left. One that came or left since stops none that puts values
        back or takes the page out of the trash: neither the write nor the revert touches it.
        One that sends the page there takes along what the write did not see: only a property
        that came empty lets it."""
        if self.fields is None:
            return set()
        now = fields_of(read)
        stopping = {pid for pid in now if pid in self.fields
                    and _by_version(now[pid]) != _by_version(self.fields[pid])}
        if self.trash:
            stopping |= set(self.fields) - set(now)
            stopping |= {pid for pid, prop in self.came(read).items()
                         if not _empty(prop, _by_id(schema).get(pid) or {})}
        return stopping

    def untold(self, read: Read) -> set[str]:
        """The ids of the lists that do not tell whether they were edited since the write, the
        page as `read`: one a reading failed on now or after the write, whatever is read of it
        now, or one longer than Trove read then and whole now. A row without `fields` does not
        say of one longer than Trove reads now whether it was read then: on a page the write
        `made` it is such a one."""
        if self.fields is None:
            return set(read[1]) if self.made else unread_in(read[1])
        return {pid for pid, now in fields_of(read).items()
                if UNREAD in (now, was := self.fields.get(pid)) or was == _CUT != now}

    def looks(self, page: dict) -> tuple[list[str], list[str]]:
        """Which of the icon and the cover stop a revert that sends `page` to the trash
        (`_as_left`): those changed since the write, and those that do not tell, a file Notion
        hosts then and now."""
        changed: list[str] = []
        untold: list[str] = []
        for key, left in zip(LOOKS, (self.icon, self.cover), strict=True):
            if self.trash and not _as_left(page, key, left):
                (untold if look_untold(page.get(key), left) else changed).append(key)
        return changed, untold

    def held_to(self, read: Read, expected: str, schema: Mapping[str, Any]) -> str:
        """The version the revert holds the page to, the page as `read` now: `expected`, the
        one the write left, or where nothing stops it (`stopping`) the one it is at."""
        if self.fields is None or self.stopping(read, schema):
            return expected
        return version_of(read)


def _by_id(schema: Mapping[str, Any]) -> dict[str, Any]:
    return by_id(schema.get("properties") or {})


def status_unknown(props: Mapping[str, Mapping[str, Any]], schema: Mapping[str, Any]) -> bool:
    """Whether one of `props`, by id, is a status `schema` lacks: which of its options Notion
    gives by itself is told by the schema alone."""
    known = _by_id(schema)
    return any(prop.get("type") == "status" and pid not in known for pid, prop in props.items())


def named(pids: Iterable[str], names: Mapping[str, str], page: dict) -> list[str]:
    """The names of properties by id, for a refusal: as the `page` calls them, for the schema
    `names` is of may lack one that came since."""
    called = {**names, **names_by_id(page)}
    return sorted(called.get(pid, pid) for pid in pids)


def _empty(prop: Mapping[str, Any], known: Mapping[str, Any]) -> bool:
    """Whether a page property holds what Notion gives one nobody filled in; `known`: the
    property in the schema. A status is given an option then (`given_option`). A verification,
    which each page of a wiki database has, is given the state "unverified", with no date and
    nobody who verified."""
    kind = prop.get("type")
    value = prop.get(kind) if isinstance(kind, str) else None
    if value is None or value is False or value in ("", []):
        return True
    if kind not in ("verification", "status") or not isinstance(value, Mapping):
        return False  # one that is no object is not what Notion sends: somebody's value
    if kind == "verification":
        return (value.get("state") == "unverified" and not value.get("date")
                and not value.get("verified_by"))
    given = given_option(known)
    return given is not None and is_option(value, given)


def filled(props: Mapping[str, Mapping[str, Any]], schema: Mapping[str, Any]) -> list[str]:
    """The ids of those of `props`, by id, that a person filled in, of a page made without
    them: not one Notion fills by itself (`_empty`), nor one no write sets."""
    known = _by_id(schema)
    return [pid for pid, prop in props.items() if prop.get("type") not in READ_ONLY_TYPES
            and not _empty(prop, known.get(pid) or {})]


def over_limit(incomplete: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """The ids of the lists longer than Trove reads."""
    return {pid for pid, why in incomplete.items() if "limit" in why}


def unread_in(incomplete: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """The ids of the lists a reading failed on: not those longer than Trove reads
    (`over_limit`), which is no failure. What such a list held is not known, and a version
    marks it alike whatever it holds: two readings that both failed on it do not tell that
    nobody edited it in between."""
    return set(incomplete) - over_limit(incomplete)


@dataclass(frozen=True)
class Beside:
    """The page as Trove holds it, for a write that checks it against the version a
    caller read there: `props` and `cut` of its row, `version` the one `query` shows
    for it."""

    props: Mapping[str, Any]
    cut: Mapping[str, Any]
    version: str

    def moved(self, read: Read, expected: str) -> bool | None:
        """Whether the page `read` now, with lists that could not be read whole,
        is at another version than `expected` beside them; None where the caller
        read another version than the row's, which cannot be told. Each such list
        is taken as cut on both sides; a write that sends one is refused by
        `check_cut`, which needs it whole."""
        unread = unread_in(read[1])
        if self.version != expected:
            return None
        held = page_version(self.props, {**self.cut, **{pid: read[1][pid] for pid in unread}})
        return held != version_of(read)


def moved(page: dict, read: Read, expected: str, beside: Beside | None = None) -> bool:
    """Whether `page`, `read` whole, is at another version than `expected`: every
    check of a page against a version a caller or a row holds. Not at it with a
    list that could not be read whole (but for one longer than Trove reads, which
    is CAPPED on both sides) tells no edit: failed `notion_error`, unless the write
    leaves every such list as it is and `beside` tells the rest (`Beside.moved`)."""
    if version_of(read) == expected:
        return False
    unread = not_read(((prop.get("id"), name) for name, prop in page["properties"].items()),
                      read[1])
    if unread:
        told = None if beside is None else beside.moved(read, expected)
        if told is None:
            raise Failed("notion_error", unread_text(unread, read[1].values()))
        return told
    return True


def not_read(fields: Iterable[tuple[str | None, str]],
             incomplete: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """The names of `fields` (id, name) that could not be read whole, by
    `incomplete` (`unread_in`)."""
    unread = unread_in(incomplete)
    return [name for pid, name in fields if pid in unread]


def at_version(page: dict, read: Read, expected: str, conflict: Callable[[], str],
               error: Callable[[str, str], Exception], beside: Beside | None = None) -> None:
    """Raise `error` `version_conflict` (in the words of `conflict`) when `page`,
    `read` whole, is not at `expected` (`moved`)."""
    if moved(page, read, expected, beside):
        raise error("version_conflict", conflict())


def check_cut(page: dict, planned: list[Planned], read: Read) -> dict[str, Any]:
    """The values of `planned` that may come cut in the page (`cut`), as the page
    at its version read them whole (`read`), by property id. The one check that a
    write sends no value it could not read whole, whatever `Beside` let by. One longer than
    Trove reads is not covered by the version, which is CAPPED for it on both
    sides: `version_conflict`; one that could not be read is no edit:
    `notion_error`."""
    cut_now = cut(by_id(page["properties"]), planned)
    if not cut_now:
        return {}
    whole, incomplete = read
    over = over_limit(incomplete)
    moved = [p for p in planned if p.pid in cut_now and p.pid in over]
    if moved:
        what = sorted({"a text of 25 mentions or more" if p.kind in ("title", "rich_text")
                       else "a list of 25 or more" for p in moved})
        raise Refused(
            "version_conflict",
            conflict(sorted(p.name for p in moved))
            + f" ({' or '.join(what)}, longer than Trove reads)",
        )
    unread = not_read(((p.pid, p.name) for p in planned if p.pid in cut_now), incomplete)
    if unread:
        raise Failed("notion_error", unread_text(
            unread, (incomplete[pid] for pid in cut_now if pid in incomplete)))
    return {pid: whole[pid] for pid in cut_now}


def cut(properties: Mapping[str, Any], planned: list[Planned]) -> set[str]:
    """The ids of the values of a write that may come cut in the page (`properties`
    by id), by the rule the sync reads them whole by (`capped`): a relation or
    people list of 25 or more, a title or text with 25 page or user mentions."""
    return {p.pid for p in planned if capped(properties.get(p.pid) or {})}


def flat(prop: Any) -> Any:
    return flatten_value(prop) if isinstance(prop, dict) else None


def icon_lost(icon: Any, icon_now: Any) -> list[str]:
    """What writing `icon` (None clears it, `KEEP` leaves it) over `icon_now`
    loses: an icon Notion hosts, which no link puts back."""
    return ["the icon"] if icon is not KEEP and hosted(icon_now) else []


def refuse_lost(replaced: list[str], *, files: bool = False) -> None:
    """Refused if the write replaces files Notion hosts, named in `replaced`; `files`: one
    of a files property is among them, which its list may keep."""
    if replaced:
        raise Refused(
            "invalid_value",
            f"the write replaces files Notion hosts ({'; '.join(replaced)}), which no "
            "link puts back: they are lost, with no revert. "
            + ("To keep a file, name it in the list as query shows it, {name, url: null}. "
               if files else "")
            + "To lose them is a write of update_page_destructive, which a person confirms",
        )


def unread_text(names: list[str], whys: Iterable[Mapping[str, Any]] = ()) -> str:
    """`whys`: what is known of each reading that failed (`Read`): one the deadline of the call
    stopped is said in its own words, which say that this call wrote nothing."""
    stopped = [why[OUT_OF_TIME] for why in whys if OUT_OF_TIME in why]
    return "; ".join(["a list of 25 or more, or a text of 25 mentions or more, could not be read "
                      "whole: " + ", ".join(sorted(names)), *stopped[:1]])


def of_another_write(read: Read) -> Read:
    """`read` for words about a write before this call: that this one wrote nothing would be
    taken for that one (`OUT_OF_TIME`)."""
    whole, incomplete = read
    return whole, {pid: {key: value for key, value in why.items() if key != OUT_OF_TIME}
                   for pid, why in incomplete.items()}


def untold_text(names: list[str], then: str) -> str:
    """The words of a revert refused for lists that do not tell of an edit (`Left.untold`).
    The way out, `then`, asks for the version of the row, and a row whose list was read otherwise
    than Notion gives it now is at another one until a full pass has read the page again."""
    return ("cannot tell whether the page changed since the write: a list of 25 or more, or a "
            "text of 25 mentions or more, was not read whole after the write, or is not now: "
            f"{', '.join(sorted(names))}; {then}; where that is refused too, call it after the "
            "next full pass of trove-sync (full_interval_s), with the version query gives then")


def look_untold_text(names: list[str], then: str) -> str:
    """The words of a revert refused for an icon or a cover that does not tell (`Left.looks`)."""
    return (f"cannot tell whether the {' and the '.join(names)} changed since the write: a file "
            "Notion hosts comes under another link each time it is read; nothing was written; "
            f"{then}")


def unchanged(before: Any, now: Any) -> bool:
    """Whether a property as read now holds what it held `before` a write, by what a
    person edits. A list of 25 or more, read whole on both sides, by its members: the
    version has no more than a mark for it."""
    if not isinstance(before, Mapping) or not isinstance(now, Mapping):
        return before is None and now is None
    if before.get("type") != now.get("type"):
        return False
    if now.get("type") in ("relation", "people"):
        was, held = (sorted(bare(i) for i in flatten_value(prop)) for prop in (before, now))
        return bool(was == held)
    return bool(normalize_writable(before) == normalize_writable(now))


def look_told(look: Any) -> Any:
    """What tells an icon or a cover from another, the one rule of both: an emoji with its
    variation selector or without; else the id or the link in it, with its type, for Notion
    gives a custom emoji its name and link of now; a file it hosts without its signed link
    (`strip_file`)."""
    look = strip_file(look)
    kind = look.get("type") if isinstance(look, dict) else None
    held = look.get(kind) if isinstance(kind, str) else None
    if kind == "emoji":
        return kind, unicodedata.normalize("NFC", held or "").replace("\ufe0f", "")
    told = (held.get("id") or held.get("url")) if isinstance(held, dict) else None
    if kind == "custom_emoji" and isinstance(told, str):
        told = bare(told)
    return (kind, told) if told else look


def look_untold(look: Any, left: Any) -> bool:
    """Whether nothing tells if `look`, an icon or a cover as read now, is `left`, the one
    there before: Notion hosts both, and they are not of one link (`path_hash`), as those of a
    row never are, which keeps none."""
    return hosted(left) and hosted(look) and (
        (path := path_hash(look)) is None or path != path_hash(left))


def hosted_text(names: Iterable[str]) -> str:
    """Why a target that has not what was sent does not tell whether it is as before: `names`,
    of its icon and its cover those of which `look_untold` holds."""
    return (f"Notion hosts the image of its {' and its '.join(names)}, as before the write: "
            "nothing tells whether it is the same one, so look in Notion")


def looks_of(page: dict) -> dict[str, Any]:
    """The icon and the cover of `page` as the row of a write keeps them."""
    return {key: strip_file(page.get(key)) for key in LOOKS}


def icon_as(page: dict, icon: Any) -> bool:
    """Whether the page's icon is `icon`, as asked or as it was (`look_told`)."""
    return bool(look_told(page.get("icon")) == look_told(icon))


def stand(page: dict, read: Read, held: Mapping[str, Any], icon: Any) -> bool:
    """Whether `page`, `read` now, holds the properties `held` by id, and the `icon` but for
    `KEEP`, as a row of the journal does (`record`): not where one could not be read whole."""
    whole, incomplete = read
    return all(pid not in incomplete and unchanged(prop, whole.get(pid))
               for pid, prop in held.items()) and (icon is KEEP or icon_as(page, icon))


def _as_left(page: dict, key: str, left: Any) -> bool:
    """Whether the icon or the cover of `page`, by `key`, is `left`, the one a write left
    (`KEEP`: its row keeps none). One Notion hosts never is: no write puts one there, and
    nothing Trove keeps tells it from another."""
    return left is KEEP or (not hosted(page.get(key))
                            and bool(look_told(page.get(key)) == look_told(left)))


def icon_as_left(page: dict, left: Any, write_id: int | None, beside: str = "") -> None:
    """`version_conflict` where the page's icon is not `left`, the one write `write_id` being
    reverted put there (`KEEP`: it wrote none): someone changed it since. So is one Notion
    hosts, whatever `left` says: no write puts one there, and no link puts it back. `beside`:
    what the way by hand needs beside the values before."""
    if not _as_left(page, "icon", left):
        raise Refused("version_conflict", f"the icon was changed after write {write_id}, and the "
                      "revert does not write over it; nothing was written; undo the write by "
                      "hand" + (f": the values before it are in 'before' of write {write_id} "
                                f"(tool {LIST_WRITES}){beside}" if beside else ""))


def found_as(planned: Planned, prop: dict | None) -> bool:
    """`landed` for a page found after a lost answer: a text is compared composed
    (NFC) and without the blanks at its ends, those beside a character Notion leaves out
    too."""
    if planned.kind not in ("title", "rich_text") or not prop:
        return landed(planned, prop)
    return landed(
        replace(planned, api=_compared_runs(planned.api)),
        {**prop, planned.kind: _compared_runs(prop.get(planned.kind) or [])},
    )


def otherwise(planned: Iterable[Planned], read: Read, gone: Callable[[str], bool]
              ) -> tuple[list[str], dict[str, list[str]]]:
    """The names of those of `planned` the page as `read` holds not as asked (`found_as`), and
    by property id the pages in the trash that a relation as asked does not show: Notion keeps
    its link to them, until a list without them is written. Of a list that could not be read
    whole nothing is told, but one longer than Trove reads is longer than a write sends.
    `gone`: whether a page is in the trash, asked of those lacking, up to the first that is not,
    once of a page that two relations lack.
    A page whose database, or a page above it, is in the trash reads the same and yet is shown
    in the relation (seen live): one of these that a person took out in between is not told, for
    that needs one more request."""
    whole, incomplete = read
    unread, over = unread_in(incomplete), over_limit(incomplete)
    names, hidden = [], {}
    gone = cache(gone)
    for p in planned:
        if p.pid in unread or p.pid not in over and found_as(p, whole.get(p.pid)):
            continue
        lacks = [] if p.pid in over else lacking(p, whole.get(p.pid))
        if lacks and all(map(gone, lacks)):
            hidden[p.pid] = lacks
        else:
            names.append(p.name)
    return names, hidden


def lacking(planned: Planned, prop: Mapping[str, Any] | None) -> list[str]:
    """The pages `planned` writes that a relation does not show, where it shows no other;
    none where it does, or is no relation."""
    if planned.kind != "relation" or not prop or prop.get("type") != "relation":
        return []
    held, asked = ({bare(i): i for i in ids} for ids in (flatten_value(prop), planned.flat))
    return [asked[key] for key in asked if key not in held] if held.keys() <= asked.keys() else []


def hidden_said(planned: Iterable[Planned], hidden: Mapping[str, list[str]]) -> dict[str, str]:
    """The `warning` of an answer on the pages in the trash that a relation keeps and does not
    show (`otherwise`), when there are any."""
    said = "; ".join(f"{p.name}: {', '.join(hidden[p.pid])}" for p in planned if p.pid in hidden)
    return {"warning": "Notion keeps in the relation, and does not show, its pages in the trash "
            f"({said}): a list written without them takes them out, and they are not there when "
            "restored"} if said else {}


# How many pages at most one write asks Notion for, to tell whether it takes out a link to one
# in the trash.
LINKS_ASKED_MAX = 10


class LostLinks(NamedTuple):
    """The links to pages in the trash that the lists of a write leave out, which Notion does not
    show in them. By property id, the pages it said hold the link yet (`lost`), and those it is
    not known of: Notion did not tell (`untold`), it was not asked, for want of time or after a
    request that failed (`unasked`), or they are past `LINKS_ASKED_MAX` (`rest`)."""

    lost: dict[str, list[str]]
    untold: dict[str, list[str]]
    unasked: dict[str, list[str]]
    rest: dict[str, list[str]]


class Unshown(NamedTuple):
    """The pages in the trash when a write was done that the revert may link again in the relation
    `pid`, named `name`, which points to the data source `target`: those it held and did not show
    (`kept`), and those whose link the list of the write took out (`lost`). `room`: how many pages
    the relation takes beside those the revert puts back in any case."""

    pid: str
    name: str
    target: str
    kept: list[str]
    lost: list[str]
    room: int

    def room_beside(self, kept: Collection[str]) -> int:
        """How many of `lost` the relation takes beside those of `kept` that go back."""
        return max(0, self.room - len(kept))


def files_came(raw: Any, now: Any) -> list[Any]:
    """The names of the files Notion hosts that a property holds `now` and did not in `raw`."""
    return list((Counter(hosted_names(now)) - Counter(hosted_names(raw))).elements())


def planned_before(before: Mapping[str, Any], schema: dict, live: dict,
                   hidden: Mapping[str, list[str]], lost: Mapping[str, list[str]],
                   linked_again: Callable[[Unshown], list[str]], way: str) -> list[Planned]:
    """The values a revert writes: the raw objects a row holds from before its write, each
    in its type's write form, the files Notion hosts as the page holds them now (`live`).
    `hidden`: by property id, the pages in the trash that a relation held after the write and
    did not show (`otherwise`). Whether it held them before is not known, and a list
    without them would lose the link for good. `lost`: those whose link the write took out
    (`LostLinks`). Of both, those `linked_again` go with the list.
    `version_conflict` where the page has no such property now, or one of another type. `way`:
    the one by hand (`by_hand`), for values that no request puts back."""
    names, known = names_by_id(schema), by_id(schema.get("properties") or {})
    planned = []
    for pid, raw in before.items():
        if not isinstance(raw, dict) or not isinstance(raw.get("type"), str):
            raise Refused("invalid_value", f"the journal holds no value of {pid} to put back")
        name, now = names.get(pid, f"property {pid}"), live.get(pid)
        if now is None:
            raise Refused("version_conflict", f"{name} is not among the properties of the page "
                          "now: it was deleted, or it links to a database the integration has no "
                          "access to; nothing was written")
        if now["type"] != raw["type"]:
            raise Refused("version_conflict", f"{name} was of type {raw['type']} and is of type "
                          f"{now['type']} now; nothing was written")
        # The version a write left is of the page read after it: a file put there as the
        # write landed is in it, and does not stop the revert by that.
        if came := files_came(raw, now):
            raise Refused("version_conflict", f"{name} holds files Notion hosts that it did not "
                          f"before the write ({', '.join(map(repr, came))}): the revert would "
                          "lose them; undo the write by hand")
        shown = {bare(one["id"]) for one in raw.get("relation") or []}
        kept, taken = ([one for one in held.get(pid) or [] if bare(one) not in shown]
                       for held in (hidden, lost))
        if (kept or taken) and (again := linked_again(Unshown(
                pid, name,
                str(((known.get(pid) or {}).get("relation") or {}).get("data_source_id")),
                kept, taken, RELATION_MAX - len(shown)))):
            raw = {**raw, "relation": [*(raw.get("relation") or []), *({"id": i} for i in again)]}
            if (count := len({one["id"] for one in raw["relation"]})) > RELATION_MAX:
                raise Refused("invalid_value", f"{name}: {count} pages to put back with those in "
                              f"the trash that Notion does not show ({', '.join(again)}), and a "
                              f"relation takes at most {RELATION_MAX}; nothing was written; {way}")
        try:
            back = restore(pid, name, raw, known.get(pid))
        except Refused as exc:
            raise Refused(exc.code, f"{exc.message}; nothing was written; {way}") from None
        planned.append(with_kept(back, now)[0])
    return planned


def request_of(planned: Iterable[Planned], icon: Any) -> dict[str, Any]:
    """The body of the PATCH that writes `planned` and, but for `KEEP`, the `icon`."""
    properties = {p.pid: {p.kind: p.api} for p in planned}
    return {**({"properties": properties} if properties else {}),
            **({} if icon is KEEP else {"icon": icon})}


def goes_back(before: Mapping[str, Any], icon: Any, schema: dict, live: dict,
              lost: Mapping[str, list[str]], hidden: Mapping[str, list[str]]) -> bool:
    """Whether the revert of a write may put back the values `before` it and the `icon`
    (`KEEP`: the write sets none), with the links it takes out (`lost`) and those to pages in the
    trash the relations hold after it (`hidden`): what refuses them in the revert is asked here.
    `live`: the properties of the page before the write."""
    def all_there(pages: Unshown) -> list[str]:
        return [*pages.kept, *pages.lost[:pages.room_beside(pages.kept)]]

    try:
        planned = planned_before(before, schema, live, hidden, lost, all_there, way="")
        check_size("", request_of(planned, icon))
    except Refused:
        return False
    return True


def by_hand(page_id: str, write_id: int, beside: str) -> str:
    """The way by hand back to the values before write `write_id`, where they are more than one
    request or one value of it takes, and what does not go back so. `beside`: what of the links the
    write took out the values before do not show."""
    return (f"put the values back by hand: update_page page_id={page_id} with those in 'before' "
            f"of write {write_id} (tool {LIST_WRITES}){beside}, in several calls where one is too "
            f"large; a call takes at most {REQUEST_BYTES_MAX} bytes, {RELATION_MAX} pages in a "
            f"relation and {TEXT_MAX} characters in a text, with no formatting: what is past that "
            "goes back only in Notion")


def lost_said(planned: list[Planned], links: LostLinks, brings_back: bool) -> list[str]:
    """What the `warning` of a write, or of its dry run, says of `links`. `brings_back`: whether
    the revert of the write puts back those `lost`; the row keeps no others."""
    def by_name(pages: Mapping[str, list[str]]) -> str:
        return ", ".join(f"{p.name}: {', '.join(pages[p.pid])}" for p in planned if p.pid in pages)

    said = []
    if links.lost:
        said.append(f"the list written takes out {'' if brings_back else 'for good '}the links to "
                    "these pages in the trash, which Notion does not show in the relation "
                    f"({by_name(links.lost)}): they are not there when restored"
                    + (". The revert of this write puts them back, but for a page deleted for good "
                       "by then" if brings_back else ", and no revert brings them back")
                    + ". To keep a link, write the list with the id of its page in it")
    unknown = "whether the list written takes out the links to {} is not known, for Notion "
    if links.untold:
        said.append(unknown.format("these pages") + f"did not tell ({by_name(links.untold)})")
    if links.unasked:
        said.append(unknown.format("these pages") + "was not asked: the call had no time left, or "
                    f"a request before failed ({by_name(links.unasked)})")
    if links.rest:
        count = len({one for pages in links.rest.values() for one in pages})
        names = ", ".join(p.name for p in planned if p.pid in links.rest)
        said.append(unknown.format(f"{count} more page{'s' if count > 1 else ''}")
                    + f"is asked about {LINKS_ASKED_MAX} pages at most in a call ({names})")
    if links.untold or links.unasked or links.rest:
        said.append("no revert brings back a link lost so: the journal does not keep it")
    return said


def _compared_runs(rich: list[dict]) -> list[dict]:
    """A rich text with each text composed, none of them empty, and no blanks at the ends
    of the whole."""
    out = []
    for item in rich:
        if (item.get("type") or "text") == "text":
            content = kept_text(
                (item.get("text") or {}).get("content", item.get("plain_text", "")))
            if not content:
                continue
            item = {**item, "text": {**(item.get("text") or {}),
                                     "content": unicodedata.normalize("NFC", content)}}
            item.pop("plain_text", None)
        out.append(item)
    for index, strip in ((0, str.lstrip), (-1, str.rstrip)):
        if out and (out[index].get("type") or "text") == "text":
            text = out[index]["text"]
            out[index] = {**out[index], "text": {**text, "content": strip(text["content"])}}
    return out


def icon_landed(page: dict, body: dict) -> bool:
    return "icon" not in body or icon_as(page, body["icon"])


def conflict(changed: list[str], then: str = READ_AGAIN, unread: Iterable[str] = ()) -> str:
    """The words of a version_conflict: what changed, if seen, and the way out
    (`then`). With nothing seen changed, the lists the row holds cut by a reading
    that failed (`held_unread`) are named: no reading of the page tells whether
    they changed, and the version `query` shows stays apart from the page's until
    a pass of the sync reads them whole."""
    if not changed:
        if cut := sorted(unread):
            return (f"the page is not at expected_version: {', '.join(cut)} held cut, "
                    "a list of 25 or more the sync could not read whole; wait for a pass "
                    f"of the sync to read it whole, then {then}")
        return f"the page is not at expected_version: {then}"
    return "the page changed after it was read: " + ", ".join(changed) + f"; {then}"


def record(
    properties: Mapping[str, Any], icon: Any = KEEP,
    options_created: Mapping[str, list[str]] | None = None,
) -> dict[str, Any]:
    """The one form of `before_json` and `after_json` of an update: the raw
    objects of the written properties by id, the page's icon object when the
    write set one (None: the page had none), and in an after the options the
    write made, by property name."""
    record: dict[str, Any] = {"properties": dict(properties)}
    if icon is not KEEP:
        record["icon"] = icon
    if options_created:
        record["options_created"] = dict(options_created)
    return record


def plan_values(
    properties: Mapping[str, Any], schema: dict, live: dict,
    request: Mapping[str, Any], icon_now: Any = None, *,
    option_fields: Collection[str] = frozenset(), destructive: bool = False,
) -> list[Planned]:
    """The values of a write; `icon_now` is the page's icon as read now, which
    an icon in `request` replaces. In `option_fields`, the names of the
    properties where the profile may make an option (`create_options`);
    `destructive`: an update_page_destructive, which may replace what is lost."""
    planned: list[Planned] = []
    seen: dict[str, str] = {}
    # The files Notion hosts that the write loses: a link cannot put them back.
    replaced: list[str] = []
    for key, value in properties.items():
        prop = resolve(schema, key)
        if prop["id"] in seen:
            raise Refused(
                "invalid_value",
                f"{prop['name']} is given twice (as {seen[prop['id']]!r} and {key!r})",
            )
        seen[prop["id"]] = key
        one = plan(prop, value, create=prop["name"] in option_fields)
        current = live.get(one.pid)
        one, lost = with_kept(one, current)
        if lost:
            replaced.append(f"{one.name}: {', '.join(repr(n) for n in lost)}")
        if (
            one.kind in ("title", "rich_text")
            and isinstance(current, dict)
            and not plain(current)
            and not request.get("allow_flatten")
        ):
            raise Refused(
                "invalid_value",
                f"{one.name} holds formatting, links or mentions that a string would "
                "wipe; pass allow_flatten: true to write it as plain text",
            )
        planned.append(one)
    icon, files = request.get("icon"), bool(replaced)
    replaced += icon_lost(KEEP if icon is None else icon, icon_now)
    if not destructive:
        refuse_lost(replaced, files=files)
    if destructive and not replaced:
        raise Refused(
            "invalid_value",
            "the write loses nothing: it is a write of update_page, not of "
            "update_page_destructive",
        )
    return planned


def cut_signs(properties: Mapping[str, Any], schema: Mapping[str, Any]) -> list[str]:
    """What the `warning` of a write of `properties`, as asked, says of the characters Notion
    leaves out of its values, each by the name of its property. Nothing is refused here:
    a create done before is answered whatever became of the schema since."""
    return [said for name, prop in (schema.get("properties") or {}).items()
            for key in {name, prop.get("id")} if key in properties
            for said in left_out(name, *_texts_given(prop, properties[key]))]


def _texts_given(prop: Mapping[str, Any], value: Any) -> list[str]:
    """What of a `value`, as asked, Notion leaves such characters out of: a title or a text,
    an address, an email or a phone number, the names of the links of a list of files. A
    file Notion hosts is found by its name, not given it; an option made keeps its own."""
    kind = prop.get("type")
    given = value if isinstance(value, list) else [value]
    if kind in ("title", "rich_text"):
        return [line_breaks(value)] if isinstance(value, str) else []
    if kind in LINES:
        return [value] if isinstance(value, str) else []
    if kind == "files":
        return [one["name"] for one in given if isinstance(one, dict)
                and one.get("url") is not None and isinstance(one.get("name"), str)]
    return []


def to_make(planned: list[Planned]) -> dict[str, list[str]]:
    """The options a write makes, by property name: those its schema lacks."""
    return {p.name: list(p.created) for p in planned if p.created}


def made_key(made: Mapping[str, list[str]]) -> dict[str, Any]:
    """`options_created` of an answer, when the write makes any."""
    return {"options_created": dict(made)} if made else {}


def with_made(
    schema: dict | None, planned: list[Planned], properties: Mapping[str, Any]
) -> dict | None:
    """`schema` with the options a write made, as the page Notion answered with
    holds them (`properties` by id): id, name and colour; None when it made none
    or there is no schema. A name the page does not hold is left for the sync's
    next read of the schema."""
    making = [p for p in planned if p.created]
    if not making or schema is None:
        return None
    schema = copy.deepcopy(schema)
    for p in making:
        entry = next((e for e in (schema.get("properties") or {}).values()
                      if isinstance(e, dict) and e.get("id") == p.pid), None)
        if entry is None:
            continue
        if not isinstance(entry.get(p.kind), dict):
            entry[p.kind] = {}
        if not isinstance(entry[p.kind].get("options"), list):
            entry[p.kind]["options"] = []
        options = entry[p.kind]["options"]
        held = {o.get("id") for o in options if isinstance(o, dict)}
        wanted = {option_key(n) for n in p.created}
        value = (properties.get(p.pid) or {}).get(p.kind)
        for option in value if isinstance(value, list) else [value]:
            if (isinstance(option, dict) and option.get("id") not in held
                    and option_key(str(option.get("name", ""))) in wanted):
                options.append({k: option[k] for k in ("id", "name", "color") if k in option})
                held.add(option.get("id"))
    return schema


def read_record(row: sqlite3.Row) -> tuple[dict[str, Any], Any] | None:
    """The properties and icon (or `KEEP`) of a row written by `record`; None
    for an older row, which held the properties alone, unwrapped."""
    record = before_of(row)
    if (
        not isinstance(record, dict)
        or not isinstance(record.get("properties"), dict)
        or not set(record) <= {"properties", "icon"}
    ):
        return None
    return record["properties"], record.get("icon", KEEP)
