"""Values of a write, in the form `query` answers with, turned into the API's,
and told apart from what a page holds.

The type of each property comes from the schema the sync keeps
(`data_sources.schema_json`); the code knows no collection and no property.
A name that matches an option of the schema but for case and the spaces around
it is written as the schema spells it. A name the schema lacks is refused, unless
the write may make options of that select or multi_select (`create_options` of
the profile): then it goes to Notion as given, which makes the option. A status
option is never made by a page write; Notion makes none.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any

from trove.api_limits import refused
from trove.body import same_text
from trove.domain import WEEK_ALONE
from trove.flatten import READ_ONLY_TYPES, file_url, flatten_value, hosted
from trove.schema_map import with_name
from trove.settings import bare, canonical_id, named_zone
from trove.upload_files import FIELD_NAME_MAX
from trove.version import verification_state
from trove.write_base import (
    LINK_MAX,
    Refused,
    as_compared,
    chunks,
    in_one_write,
    kept_text,
    line_breaks,
    named_by,
    option_key,
    rich_text,
    units,
)
from trove.write_protocol import takes_no

# The kinds whose options a page write makes (page-property-values: "A new option
# name adds an option to the schema"); a status option it never makes.
MADE_BY_A_WRITE = ("select", "multi_select")
# The kinds whose value is one string, which Notion keeps without some characters, each with
# the longest it takes, in UTF-16 units.
LINES = {"url": LINK_MAX, "email": 100, "phone_number": 100}
# The options one property holds at most.
OPTIONS_MAX = 100
# The keys not taken that one refusal names at most.
EXTRA_KEYS_SHOWN = 10

# The keys of a date as a write sends it.
DATE_KEYS = ("start", "end", "time_zone")
# A day of a year past those Python holds, which Notion may give.
_FAR_DAY = re.compile(r"\d{5,}-\d{2}-\d{2}")
# A relation write takes at most 100 pages.
RELATION_MAX = 100
# A files write: at most 100 links, each https and at most LINK_MAX long, under a name of
# at most FIELD_NAME_MAX.
# Notion-Version 2026-12-01 refuses more than one file in a write to a files
# property limited to one file (changelog of 2026-11-30); one not limited keeps
# FILES_MAX. Look again when settings.py sends that version.
FILES_MAX = 100
# An icon is sent as an emoji. Which emoji there are is Notion's to judge; refused
# here is only what is plainly none: a space, a link, a word, a number, or
# more than the longest emoji sequence takes. A keycap starts with an ASCII
# digit, # or *.
ICON_MAX = 64
_KEYCAP = re.compile("[0-9#*]\ufe0f?\u20e3")
_NO_PART_OF_AN_EMOJI = re.compile(r"\s|://|[0-9A-Za-z]")
# The states a write may ask of `verification`; Notion alone makes it `expired`.
VERIFICATION_STATES = ("verified", "unverified")
_VERIFICATION_READ = (*VERIFICATION_STATES, "expired")
# A place: the coordinates a write needs (each with its limit) and its optional
# strings. Notion looks nothing up from a name or an address.
PLACE_LIMITS = {"lat": 90, "lon": 180}
PLACE_STRINGS = ("name", "address", "aws_place_id", "google_place_id")


def page_id_of(value: Any, refusal: str | None = None) -> str:
    """A page id the caller gave, read once by `canonical_id` (with dashes or
    without, any case, in braces, after `urn:uuid:`) and given on as the API and
    the database spell it; else refused `invalid_value` with `refusal`, by
    default `<value> is not a page id`. The one reading of a page id for the read
    tools and the write tools alike."""
    found = canonical_id(value) if isinstance(value, str) else None
    if found is None:
        raise Refused("invalid_value", refusal or f"{value!r} is not a page id")
    return found


def emoji_icon(value: Any) -> dict[str, str]:
    """The icon object of a write from the emoji the caller gave."""
    if (not isinstance(value, str) or not 0 < len(value) <= ICON_MAX
            or _NO_PART_OF_AN_EMOJI.search(_KEYCAP.sub("", value))):
        raise Refused("invalid_value",
                      "icon takes one emoji; a file or a link is not supported here")
    return {"type": "emoji", "emoji": value}


def only(what: str, keys: Iterable[str], allowed: Collection[str]) -> None:
    """Refused `invalid_value` naming the keys of `keys` not in `allowed`: the
    first `EXTRA_KEYS_SHOWN` of them in order, and how many are left."""
    extra = sorted(set(keys) - set(allowed))
    if extra:
        more = len(extra) - EXTRA_KEYS_SHOWN
        raise Refused("invalid_value",
                      f"{takes_no(what)}{', '.join(extra[:EXTRA_KEYS_SHOWN])}"
                      + (f" and {more} more" if more > 0 else ""))


@dataclass(frozen=True)
class Planned:
    """One property of a write: its schema entry, the API value and the flat value
    the page should have after it."""

    pid: str
    name: str
    kind: str
    api: Any
    flat: Any
    # The names of the options the write makes, as sent.
    created: tuple[str, ...] = ()
    # The option Notion gives a status written null (`given_option`).
    given: Mapping[str, Any] | None = None
    # A list of files as asked for, each `Kept` in it: what `with_kept` makes `api` of.
    asked: tuple[Any, ...] | None = None


def resolve(schema: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    """The schema entry of a property named by name or by id."""
    properties = schema.get("properties") or {}
    found = named_by(properties, key)
    if found is None:
        raise Refused("unknown_property",
                      f"no property {key!r}; known: {', '.join(sorted(properties))}")
    return with_name(*found)


def plan(prop: Mapping[str, Any], value: Any, *, create: bool = False) -> Planned:
    """The API value of `value` for the schema entry `prop`; Refused if it cannot be.
    With `create`, an option name the schema lacks is made (`_option`)."""
    name, kind = prop["name"], prop.get("type")
    if not isinstance(kind, str):
        raise Refused("unsupported_type", f"{name} has no type in the schema")
    if kind in READ_ONLY_TYPES:
        raise Refused("read_only_property", f"{name} is a {kind}: Notion computes it")
    choose = _CHOOSE.get(kind)
    if choose is not None:
        created: list[str] = []
        api, flat = choose(prop, value, (create, created))
        return Planned(pid=prop["id"], name=name, kind=kind, api=api, flat=flat,
                       created=tuple(created), given=given_option(prop))
    convert = _CONVERT.get(kind)
    if convert is None:
        raise Refused("unsupported_type", f"{name} is of type {kind}: not written by Trove")
    api, flat = convert(prop, value)
    return Planned(pid=prop["id"], name=name, kind=kind, api=api, flat=flat)


def restore(pid: str, name: str, raw: Mapping[str, Any],
            known: Mapping[str, Any] | None = None) -> Planned:
    """The write of a raw property object as a page held it: what a revert sends
    to put it back. Text keeps its annotations, links and
    mentions; an option goes by its id, which survives a rename. `known`: the property in
    the schema."""
    kind = raw["type"]
    value = raw.get(kind)
    if kind in ("title", "rich_text"):
        api: Any = in_one_write(name, [one for item in value or [] for one in _rich_items(item)])
    elif kind in ("number", "checkbox", "url", "email", "phone_number"):
        api = value
    elif kind in ("select", "status"):
        api = None if value is None else _option_ref(value)
    elif kind == "multi_select":
        api = [_option_ref(v) for v in value or []]
    elif kind == "date":
        api = None if value is None else _one_offset(_present(value, DATE_KEYS))
    elif kind == "place":
        api = None if value is None else _present(value, (*PLACE_LIMITS, *PLACE_STRINGS))
    elif kind == "verification":
        # Who verified is not put back: Notion names whoever writes.
        if value is None or value.get("state") == "unverified":
            api = {"state": "unverified"}
        else:
            api = {"state": "verified"}
            if value.get("date"):
                api["date"] = _one_offset(_present(value["date"], DATE_KEYS))
    elif kind == "files":
        api = [_link(f) for f in value or []]
    elif kind in ("relation", "people"):
        api = [{"id": i} for i in dict.fromkeys(v["id"] for v in value or [])]
        if kind == "relation" and len(api) > RELATION_MAX:
            raise Refused(
                "invalid_value",
                f"{name}: {len(api)} pages to put back; a relation takes at most {RELATION_MAX}",
            )
    else:
        raise Refused("unsupported_type", f"{name} is of type {kind}: not written by Trove")
    return Planned(pid=pid, name=name, kind=kind, api=api, flat=flatten_value(raw),
                   given=given_option(known or {}))


# -- the form of a raw value a row of the journal holds ---------------------------------------
#
# What `restore` reads of it, and the compare with the page after: a value of another form was
# spoiled in the database, for Notion gives none so.


def each(held: Any, whole: Callable[[Any], bool]) -> bool:
    """Whether `held` is a list with every one of it `whole`."""
    return isinstance(held, list) and all(map(whole, held))


def text_or_none(held: Any) -> bool:
    return isinstance(held, str | None)


def _object_or_none(held: Any) -> bool:
    return held is None or isinstance(held, dict)


def is_rich(held: Any) -> bool:
    """Whether `held` is a rich text as a read gives it, or as a write sent it: that one has no
    `plain_text`."""
    return each(held, _is_rich_item)


def _is_rich_item(item: Any) -> bool:
    if (not isinstance(item, dict) or not isinstance(kind := item.get("type"), str)
            or not isinstance(item.get("plain_text", ""), str)
            or not _object_or_none(item.get("annotations"))):
        return False
    said = item.get(kind)
    if kind == "text":
        return isinstance(said, dict) and isinstance(said.get("content"), str) \
            and _is_link(said.get("link"))
    if kind == "mention":
        return isinstance(said, dict) and isinstance(of := said.get("type"), str) \
            and _object_or_none(said.get(of))
    return True


def _is_link(link: Any) -> bool:
    return link is None or (isinstance(link, dict) and isinstance(link.get("url"), str))


def is_file(held: Any) -> bool:
    """Whether `held` is a file object, an icon and a cover too: by its type, where it has one,
    a link or a file is an object."""
    if not isinstance(held, dict) or not text_or_none(kind := held.get("type")):
        return False
    return _object_or_none(held.get(kind)) if kind in ("external", "file", "file_upload") else True


def is_image(held: Any) -> bool:
    """Whether `held` is an icon or a cover, None where there was none."""
    return held is None or is_file(held)


def _is_option(held: Any) -> bool:
    return isinstance(held, dict) and all(text_or_none(held.get(k)) for k in ("id", "name")) \
        and bool(held.get("id") or held.get("name"))


def _is_named_file(held: Any) -> bool:
    return is_file(held) and text_or_none(held.get("name"))


def _is_ref(held: Any) -> bool:
    return isinstance(held, dict) and isinstance(held.get("id"), str) and bool(held["id"])


def _is_date(held: Any) -> bool:
    return isinstance(held, dict) and isinstance(held.get("start"), str) \
        and all(text_or_none(held.get(key)) for key in DATE_KEYS)


def _is_number(held: Any) -> bool:
    return isinstance(held, int | float) and not isinstance(held, bool)


def _is_place(held: Any) -> bool:
    return isinstance(held, dict) and all(_is_number(held.get(key)) for key in PLACE_LIMITS) \
        and all(text_or_none(held.get(key)) for key in PLACE_STRINGS)


def _is_verification(held: Any) -> bool:
    return isinstance(held, dict) and held.get("state") in _VERIFICATION_READ \
        and (held.get("date") is None or _is_date(held["date"]))


# The form of the value of each type `restore` puts back, and those of them that hold None
# where the page has none: a list is an empty one then.
_FORMS: Mapping[str, Callable[[Any], bool]] = {
    "title": is_rich, "rich_text": is_rich,
    "number": _is_number, "checkbox": lambda held: isinstance(held, bool),
    **dict.fromkeys(LINES, text_or_none),
    "select": _is_option, "status": _is_option,
    "multi_select": lambda held: each(held, _is_option),
    "date": _is_date, "place": _is_place, "verification": _is_verification,
    "files": lambda held: each(held, _is_named_file),
    "relation": lambda held: each(held, _is_ref), "people": lambda held: each(held, _is_ref),
}
_MAY_BE_NONE = frozenset({"number", "select", "status", "date", "place", "verification"})


def is_value(held: Any) -> bool:
    """Whether `held` is a raw property object with a value of its type. Of a type `restore`
    does not put back, which it refuses by its name, the value is not looked at."""
    if not isinstance(held, dict) or not isinstance(kind := held.get("type"), str):
        return False
    if (form := _FORMS.get(kind)) is None:
        return True
    if kind not in held:
        return False
    return form(held[kind]) or (held[kind] is None and kind in _MAY_BE_NONE)


def _link(element: Mapping[str, Any]) -> dict[str, Any] | Kept:
    """A file element as a page held it, in the write form: a link stays one; a
    file Notion hosts, whose link lives an hour, is the one the property holds now."""
    if hosted(element):
        return Kept(element.get("name") or "")
    url = file_url(element)
    return {"name": element.get("name"), "type": "external", "external": {"url": url}}


@dataclass(frozen=True)
class Kept:
    """A file Notion hosts that a write of its property leaves there, in its place of the
    list: known by the name `query` shows, for no more of it is given out. It has no JSON,
    so one that no file was put in place of (`with_kept`) never goes to Notion."""

    name: str


def with_kept(planned: Planned, held: Mapping[str, Any] | None) -> tuple[Planned, list[Any]]:
    """`planned` with each `Kept` of a list of files as the property holds it in the page just
    read (`held`), its link too: Notion takes the file back in no other form. And the names of
    the files Notion hosts there that the write loses. Nothing given out tells files of one
    name apart, so all of them are kept, in the order they have, or none."""
    if planned.kind != "files":
        return planned, []
    asked = tuple(planned.api) if planned.asked is None else planned.asked
    there: dict[str, list[Mapping[str, Any]]] = {}
    for one in (held or {}).get("files") or []:
        if hosted(one):
            there.setdefault(as_compared(one.get("name") or ""), []).append(one)
    named = Counter(as_compared(one.name) for one in asked if isinstance(one, Kept))
    for name, times in named.items():
        found = len(there.get(name, ()))
        holds = (f"{planned.name} holds {found or 'no'} file{'s' * (found > 1)} named {name!r} "
                 f"that Notion hosts, and the list names {times}")
        if times > found:
            raise refused("hosted_file", holds)
        if times < found:
            raise Refused("invalid_value", f"{holds}: which to keep cannot be told; name it "
                          f"{found} times to keep them all, or take one out in Notion")
    api = [there[as_compared(one.name)].pop(0) if isinstance(one, Kept) else one
           for one in asked]
    lost = [one.get("name") for left in there.values() for one in left]
    return replace(planned, api=api, asked=asked,
                   flat=flatten_value({"type": "files", "files": api})), lost


def hosted_names(raw: Any) -> list[Any]:
    """The names of the files Notion hosts in a raw files property: what no
    link writes back."""
    if not isinstance(raw, dict):
        return []
    return [f.get("name") for f in raw.get("files") or []
            if hosted(f)]


def _present(value: Mapping[str, Any], keys: Iterable[str]) -> dict[str, Any]:
    return {k: value[k] for k in keys if value.get(k) is not None}


# What Notion takes of a person mentioned in a text: the name and the type it gives in
# a read are refused in a write (`should be not present`).
_PERSON_SENT = ("object", "id")


def _rich_items(item: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A rich text object as a page holds it, without what only a read carries
    (`plain_text`, `href`, more of a mentioned person than `_PERSON_SENT`). A text longer
    than an object of a write may be goes in several (`chunks`), each with its marks and its
    link: the title of a page and a rich text property were seen to hold one, and Notion
    refuses it in a write of either."""
    kind = item.get("type")
    out: dict[str, Any] = {"type": kind}
    if isinstance(kind, str):
        out[kind] = item.get(kind)
    if kind == "mention" and isinstance(user := (item.get("mention") or {}).get("user"), Mapping):
        out["mention"] = {**item["mention"], "user": _present(user, _PERSON_SENT)}
    if item.get("annotations"):
        out["annotations"] = item["annotations"]
    if kind != "text":
        return [out]
    text = item.get("text") or {}
    return [{**out, "text": {"content": piece, "link": text.get("link")}}
            for piece in chunks(text.get("content", ""))]


def _option_ref(option: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": option["id"]} if option.get("id") else {"name": option["name"]}


def default_option(known: Mapping[str, Any]) -> str | None:
    """The name of the option a status gives a page that has none of its own:
    its `default_option`; None where the schema read names none."""
    default = (known.get("status") or {}).get("default_option")
    return default if isinstance(default, str) else None


def given_option(known: Mapping[str, Any]) -> dict[str, Any] | None:
    """The option Notion gives a status, `known` in the schema, that nobody set or that was
    written null, as a write names one: its default, else the first of its group "To-do"."""
    if (default := default_option(known)) is not None:
        return {"name": default}
    for group in (known.get("status") or {}).get("groups") or []:
        if group.get("name") == "To-do" and group.get("option_ids"):
            return {"id": group["option_ids"][0]}
    return None


def is_option(held: Mapping[str, Any], named: Mapping[str, Any]) -> bool:
    """Whether the option a page holds is the one `named` as a write names it: by its id, for
    it may have another name since, or by its name."""
    return all(held.get(k) == v for k, v in named.items())


def _same_options(planned: Planned, held: Any) -> bool:
    """Whether a select, a status or a multi_select holds the options `planned` writes."""
    if planned.kind == "multi_select":
        there, asked = held or [], planned.api
    else:
        there, asked = ([] if one is None else [one] for one in (held, planned.api))
        if there and not asked and planned.given is not None:
            asked = [planned.given]
    return len(there) == len(asked) and all(any(is_option(h, a) for h in there) for a in asked)


def landed(planned: Planned, prop: Mapping[str, Any] | None) -> bool:
    """Whether a property as read from a page holds what `planned` writes."""
    if not isinstance(prop, Mapping) or prop.get("type") != planned.kind:
        return False
    if planned.kind in ("title", "rich_text"):
        return same_text(planned.api, prop.get(planned.kind) or [])
    now = flatten_value(prop)
    if planned.kind == "date":
        return _same_date(now, planned.flat)
    if planned.kind == "verification":
        return _same_verification(now, planned.flat)
    if planned.kind == "place":
        return _place(now) == _place(planned.flat)
    if planned.kind in ("select", "status", "multi_select"):
        return _same_options(planned, prop.get(planned.kind))
    if planned.kind in ("relation", "people"):
        # As sets: a page written twice is shown once, but twice in a list read whole.
        return {bare(i) for i in now} == {bare(i) for i in planned.flat}
    if planned.kind == "number":
        # Notion keeps a double: a whole number past 2**53 may come back as another.
        if now is None or planned.flat is None:
            return now is planned.flat
        return float(now) == float(planned.flat)
    if planned.kind == "files":
        return _names_kept(now) == _names_kept(planned.flat)
    if planned.kind in LINES:
        return _line_kept(now) == _line_kept(planned.flat)
    return now == planned.flat


def _line_kept(value: str | None) -> str | None:
    """A value of one of `LINES` without what Notion leaves out of it (`kept_text`)."""
    return value and kept_text(value)


def _names_kept(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A list of files, each name without what Notion leaves out of it (`kept_text`)."""
    return [{**one, "name": one["name"] and kept_text(one["name"])} for one in files]


def plain(prop: Mapping[str, Any]) -> bool:
    """Whether a title or rich text holds nothing but plain text: no link, no
    mention, no equation, no style. Writing a string over anything else loses it."""
    kind = prop.get("type")
    if not isinstance(kind, str):
        return True
    for item in prop.get(kind) or []:
        if item.get("type") != "text" or (item.get("text") or {}).get("link"):
            return False
        annotations = item.get("annotations") or {}
        if any(annotations.get(k) for k in ("bold", "italic", "strikethrough", "underline", "code")):
            return False
        if annotations.get("color", "default") != "default":
            return False
    return True


def _expect(ok: bool, prop: Mapping[str, Any], wanted: str) -> None:
    if not ok:
        raise Refused(
            "invalid_value", f"{prop['name']} ({prop.get('type')}) takes {wanted}"
        )


def _text(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    _expect(isinstance(value, str), prop, "a string")
    return rich_text(prop["name"], value), line_breaks(value)


def _number(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    if value is not None:
        _expect(isinstance(value, (int, float)) and not isinstance(value, bool), prop,
                "a number or null")
        try:
            finite = math.isfinite(value)
        except OverflowError:  # a whole number of more than 308 digits
            finite = False
        _expect(finite, prop, "a number a double holds, or null")
    return value, value


def _checkbox(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    _expect(isinstance(value, bool), prop, "true or false")
    return value, value


def _line(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    """The value of one of `LINES`, no longer than Notion takes. That an emoji counts as two
    was seen live of a link and of a phone number; an email was seen in Latin letters alone,
    100 of them taken and 101 refused."""
    longest = LINES[prop["type"]]
    _expect(value is None or isinstance(value, str) and units(value) <= longest, prop,
            f"a string of at most {longest} characters, an emoji counted as two, or null")
    return value, value


# Whether a write may make options, and the names it made so far.
_Making = tuple[bool, list[str]]


def _option(prop: Mapping[str, Any], name: Any, making: _Making) -> str:
    """The option's name as the schema spells it. One the schema lacks is
    Refused, unless `making` allows it: then the name stripped, as Notion will
    make it, kept in the names made."""
    _expect(isinstance(name, str), prop, "an option name")
    wanted = option_key(name)
    options = ((prop.get(prop["type"]) or {}).get("options")) or []
    create, created = making
    for known_name in (*(str(o.get("name", "")) for o in options if isinstance(o, dict)),
                       *created):
        if option_key(known_name) == wanted:
            return known_name
    if not create or prop["type"] not in MADE_BY_A_WRITE:
        known = ", ".join(str(o.get("name")) for o in options if isinstance(o, dict))
        how = ("a status option is made only by update_schema (add_options)"
               if prop["type"] not in MADE_BY_A_WRITE
               else "a new option is a change of the schema")
        raise Refused(
            "unknown_option",
            f"{prop['name']} has no option {name!r}; known: {known or 'none'} ({how})",
        )
    made = name.strip()
    if not made:
        raise Refused("invalid_value", f"{prop['name']}: an option name is empty")
    if "," in made:
        raise Refused("invalid_value",
                      f"{prop['name']}: option {made!r} has a comma, which Notion "
                      "does not take in an option name")
    if len(options) + len(created) + 1 > OPTIONS_MAX:
        raise Refused("invalid_value",
                      f"{prop['name']} would hold {len(options) + len(created) + 1} "
                      f"options; Notion takes at most {OPTIONS_MAX}")
    created.append(made)
    return made


def _select(prop: Mapping[str, Any], value: Any, making: _Making) -> tuple[Any, Any]:
    if value is None:
        return None, None
    name = _option(prop, value, making)
    return {"name": name}, name


def _multi_select(prop: Mapping[str, Any], value: Any, making: _Making) -> tuple[Any, Any]:
    _expect(isinstance(value, list), prop, "a list of option names")
    names: list[str] = []
    for v in value:
        name = _option(prop, v, making)
        if name not in names:
            names.append(name)
    return [{"name": n} for n in names], sorted(names)


def _moment(text: Any) -> bool:
    if not isinstance(text, str) or WEEK_ALONE.match(text):
        return False
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return False
    return True


def _bound(text: str | None) -> str | None:
    """The start or the end of a date as it is sent: a day as `YYYY-MM-DD`, however it is
    spelled, for Notion keeps `20260115` as the midnight of that day (seen live); one with
    a time as given."""
    day = None if text is None else _day(text)
    return text if day is None else day.isoformat()


def _one_offset(said: dict[str, Any]) -> dict[str, Any]:
    """A date with the end of a range of times at the offset of its start. Notion keeps that
    one for both, with the hours of the end as sent, which would be another moment (seen
    live); yet it reads with two offsets a range written in a zone whose clocks change
    between them. An end without an offset is at that of the start; a start without one is
    in UTC."""
    start, end = said.get("start"), said.get("end")
    if said.get("time_zone") or start is None or end is None or _day(start) or _day(end):
        return said
    try:
        opens, ends = datetime.fromisoformat(start), datetime.fromisoformat(end)
        offset = opens.utcoffset()
        if offset == ends.utcoffset():
            return said
        zone = timezone(offset or timedelta())
        ends = ends.replace(tzinfo=zone) if ends.tzinfo is None else ends.astimezone(zone)
        return {**said, "end": ends.isoformat()}
    except (ValueError, OverflowError):  # past what Python holds: sent as it is
        return said


def _date(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    if value is None:
        return None, None
    form = ("{start, end?, time_zone?} or null, start and end each an ISO 8601 date, "
            "not a week with no day")
    _expect(isinstance(value, dict) and set(value) <= set(DATE_KEYS), prop, form)
    _expect(_moment(value.get("start")), prop, form)
    _expect(value.get("end") is None or _moment(value.get("end")), prop, form)
    zone = value.get("time_zone")
    _expect(zone is None or named_zone(zone) is not None, prop, form)
    api = _one_offset({key: said if key == "time_zone" else _bound(said)
                       for key, said in value.items()})
    return api, {key: api.get(key) for key in DATE_KEYS}


def _verification(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    form = (
        '{state: "verified", date?} or {state: "unverified"} (which clears it); '
        "Notion sets verified_by itself"
    )
    _expect(isinstance(value, dict), prop, form)
    only(prop["name"], value, ("state", "date"))
    _expect(value.get("state") in VERIFICATION_STATES, prop, form)
    state, date = value["state"], value.get("date")
    if date is None:
        return {"state": state}, {"state": state, "date": None}
    _expect(state == "verified", prop, 'no date with state "unverified"')
    api, flat = _date(prop, date)
    _expect(all(b is None or "T" in b for b in (flat["start"], flat["end"])), prop,
            "a date whose start and end carry a time (2026-01-15T09:00:00Z)")
    return {"state": state, "date": api}, {"state": state, "date": flat}


def _place_value(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    if value is None:
        return None, None
    form = f"{{lat, lon, {', '.join(k + '?' for k in PLACE_STRINGS)}}} or null"
    _expect(isinstance(value, dict), prop, f"{form}, with lat and lon")
    only(prop["name"], value, (*PLACE_LIMITS, *PLACE_STRINGS))
    for key, limit in PLACE_LIMITS.items():
        number = value.get(key)
        _expect(isinstance(number, (int, float)) and not isinstance(number, bool)
                and -limit <= number <= limit, prop,
                f"{form}; {key} a number from -{limit} to {limit}")
    for key in PLACE_STRINGS:
        _expect(value.get(key) is None or isinstance(value[key], str), prop,
                f"{form}; {key} a string or null")
    return dict(value), _place(value)


def _place(value: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """A place with every key a read may give, absent ones None."""
    if value is None:
        return None
    return {k: value.get(k) for k in (*PLACE_LIMITS, *PLACE_STRINGS)}


def _ids(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    _expect(
        isinstance(value, list) and all(isinstance(v, str) and v for v in value),
        prop, "a list of ids" if prop["type"] == "relation" else "a list of user ids or names",
    )
    what = "page" if prop["type"] == "relation" else "user"
    ids = [page_id_of(v, f"{prop['name']} ({prop['type']}) takes {what} ids; "
                         f"{v!r} is not a {what} id") for v in value]
    # Notion keeps an id given twice once, so it is sent once, where it first came,
    # and counted once against the limit.
    ids = list(dict.fromkeys(ids))
    if prop["type"] == "relation" and len(ids) > RELATION_MAX:
        raise Refused(
            "invalid_value", f"{prop['name']}: a relation takes at most {RELATION_MAX} pages"
        )
    return [{"id": v} for v in ids], sorted(ids)


def _files(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    """A list of {name, url} as links (external files), in its order; a url of
    null, as query shows a file Notion hosts, is that file, left there (`Kept`). Notion keeps
    a link given twice by one name once (seen live), so it is sent once, where it first came."""
    form = ("a list of {name, url}, each url an https link, or null for a file Notion hosts "
            "that the property holds")
    _expect(isinstance(value, list), prop, form)
    if len(value) > FILES_MAX:
        raise Refused(
            "invalid_value", f"{prop['name']}: {len(value)} files; a write takes at most {FILES_MAX}"
        )
    api: list[dict[str, Any] | Kept] = []
    flat = []
    for item in value:
        _expect(isinstance(item, dict), prop, form)
        only(prop["name"], item, ("name", "url"))
        name, url = item.get("name"), item.get("url")
        if "url" in item and url is None and (name is None or isinstance(name, str)):
            api.append(Kept(name or ""))
            flat.append({"name": name, "url": None})
            continue
        _expect(isinstance(name, str) and name != "", prop, f"{form}, and a name to each")
        _expect(isinstance(url, str) and url.startswith("https://"), prop, form)
        _expect(units(url) <= LINK_MAX, prop, f"{form} of at most {LINK_MAX} characters")
        _expect(units(name) <= FIELD_NAME_MAX, prop,
                f"{form}, and a name of at most {FIELD_NAME_MAX} characters, an emoji "
                "counted as two, to each link")
        if {"name": name, "url": url} not in flat:
            api.append({"name": name, "type": "external", "external": {"url": url}})
            flat.append({"name": name, "url": url})
    return api, flat


_CONVERT = {
    "title": _text,
    "rich_text": _text,
    "number": _number,
    "checkbox": _checkbox,
    **dict.fromkeys(LINES, _line),
    "date": _date,
    "verification": _verification,
    "place": _place_value,
    "files": _files,
    "relation": _ids,
    "people": _ids,
}
# The kinds whose value is an option or a list of them.
_CHOOSE = {
    "select": _select,
    "status": _select,
    "multi_select": _multi_select,
}


def _same_verification(now: Any, wanted: Any) -> bool:
    """Whether a verification as read holds what was written. Who verified is
    Notion's; a verified page past its end reads `expired`. A write without a
    date asks for no expiration, so only an end read back differs from it."""
    state = (now or {}).get("state") or "unverified"
    wanted_state = (wanted or {}).get("state") or "unverified"
    # `expired` is wanted by a revert alone, which puts back what a page past its end held.
    if verification_state(state) != verification_state(wanted_state):
        return False
    date, wanted_date = (now or {}).get("date"), (wanted or {}).get("date")
    if wanted_date is None:
        return not (date or {}).get("end")
    return _same_date(date, wanted_date)


def _same_date(now: Any, wanted: Any) -> bool:
    """Two dates by meaning, not by their strings: Notion reads back a time
    written with `time_zone` as the local time there with its offset, and no
    time_zone. Each side's own zone places its times without an offset; a
    read that names another zone than the one written is another date. A day written beside a
    time reads back as its midnight, at the offset of that time."""
    if now is None or wanted is None:
        return now is None and wanted is None
    read_zone = now.get("time_zone") or None
    written_zone = wanted.get("time_zone") or None
    if read_zone is not None and read_zone != written_zone:
        return False
    written = [wanted[k] for k in ("start", "end") if wanted.get(k) is not None]
    beside_time = any(_day(one) is None and not _FAR_DAY.fullmatch(one) for one in written)
    return all(
        now[k][:16] == f"{day}T00:00"
        if beside_time and wanted.get(k) and now.get(k) and (day := _day(wanted[k])) is not None
        else _same_bound(now.get(k), read_zone, wanted.get(k), written_zone)
        for k in ("start", "end")
    )


def _same_bound(a: str | None, a_zone: str | None, b: str | None, b_zone: str | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if (day := _day(a)) is not None or _day(b) is not None:
        # A date without a time is equal only to the same date without a time.
        return day == _day(b)
    moment, other = _instant(a, a_zone), _instant(b, b_zone)
    if moment is None or other is None:
        # Of a date with no moment here, only its own spelling is known to be the same.
        return a == b
    return moment == other


def _day(text: str) -> date | None:
    """The day of a date without a time, in any ISO 8601 spelling; None with a time."""
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _instant(text: str, zone: str | None) -> datetime | None:
    """The moment of a date with a time: by its offset; without one, local time in
    `zone`, or UTC with no zone. Its seconds are dropped: Notion keeps none. None for one
    that Python has no moment for: Notion may hold a year past 9999."""
    try:
        moment = datetime.fromisoformat(text).replace(second=0, microsecond=0)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=named_zone(zone) or UTC)
        return moment.astimezone(UTC)
    except (ValueError, OverflowError):
        return None
