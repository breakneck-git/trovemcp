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
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

from trove.errors import TroveError
from trove.flatten import READ_ONLY_TYPES, file_url, flatten_value, hosted
from trove.schema_map import with_name
from trove.settings import bare, canonical_id, named_zone
from trove.version import verification_state

# The property types that carry a list of options.
OPTION_KINDS = ("select", "multi_select", "status")
# The kinds whose options a page write makes (page-property-values: "A new option
# name adds an option to the schema"); a status option it never makes.
MADE_BY_A_WRITE = ("select", "multi_select")
# The options one property holds at most.
OPTIONS_MAX = 100
# The keys not taken that one refusal names at most.
EXTRA_KEYS_SHOWN = 10

# A text object holds at most 2000 characters, and a property or a
# block at most 100 of them: 200 000 characters is the most one write
# carries. Notion does not say in what it counts a character; a chunk is cut by
# the strictest count, UTF-16 units, which holds under any other.
TEXT_CHUNK = 2000
TEXT_OBJECTS_MAX = 100
TEXT_MAX = TEXT_CHUNK * TEXT_OBJECTS_MAX
# A request is at most 500 KB, counted as 500 000 bytes of its JSON, the
# stricter reading.
REQUEST_BYTES_MAX = 500_000
# The keys of a date as a write sends it.
DATE_KEYS = ("start", "end", "time_zone")
# A relation write takes at most 100 pages.
RELATION_MAX = 100
# A files write: at most 100 links, each https and at most 2000 characters.
# Notion-Version 2026-12-01 refuses more than one file in a write to a files
# property limited to one file (changelog of 2026-11-30); one not limited keeps
# FILES_MAX. Look again when settings.py sends that version.
FILES_MAX = 100
URL_MAX = 2000
# An icon is sent as an emoji. Which emoji there are is Notion's to judge; refused
# here is only what is plainly none: a space, a link, a word, a number, or
# more than the longest emoji sequence takes. A keycap starts with an ASCII
# digit, # or *.
ICON_MAX = 64
_KEYCAP = re.compile("[0-9#*]\ufe0f?\u20e3")
_NO_PART_OF_AN_EMOJI = re.compile(r"\s|://|[0-9A-Za-z]")
# The states a write may ask of `verification`; Notion alone makes it `expired`.
VERIFICATION_STATES = ("verified", "unverified")
# A place: the coordinates a write needs (each with its limit) and its optional
# strings. Notion looks nothing up from a name or an address.
PLACE_LIMITS = {"lat": 90, "lon": 180}
PLACE_STRINGS = ("name", "address", "aws_place_id", "google_place_id")


class Refused(TroveError):
    """A write refused before it reached Notion: `code` names the reason."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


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
                      f"{what} takes no {', '.join(extra[:EXTRA_KEYS_SHOWN])}"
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


def named_by(properties: Mapping[str, Any], key: Any) -> tuple[str, Mapping[str, Any]] | None:
    """The property `key` names, by name or by id, as (its key in `properties`, its
    entry); None where it names none. Refused where it is the name of one and the
    id of another: no one of them is taken for it."""
    by_name = properties.get(key) if isinstance(key, str) else None
    by_id = next(((n, p) for n, p in properties.items()
                  if isinstance(p, dict) and p.get("id") == key), None)
    if isinstance(by_name, dict) and by_id is not None and by_id[0] != key:
        raise Refused(
            "invalid_value",
            f"{key!r} is the name of one property (its id {by_name.get('id')!r}) and the "
            f"id of another, {by_id[0]!r}: give the one meant by its other key",
        )
    if isinstance(by_name, dict):
        return key, by_name
    return by_id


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
                       created=tuple(created))
    convert = _CONVERT.get(kind)
    if convert is None:
        raise Refused("unsupported_type", f"{name} is of type {kind}: not written by Trove")
    api, flat = convert(prop, value)
    return Planned(pid=prop["id"], name=name, kind=kind, api=api, flat=flat)


def restore(pid: str, name: str, raw: Mapping[str, Any]) -> Planned:
    """The write of a raw property object as a page held it: what a revert sends
    to put it back. Text keeps its annotations, links and
    mentions; an option goes by its id, which survives a rename."""
    kind = raw["type"]
    value = raw.get(kind)
    if kind in ("title", "rich_text"):
        api: Any = [_rich_item(item) for item in value or []]
        if len(api) > TEXT_OBJECTS_MAX:
            raise Refused(
                "invalid_value", f"{name}: {len(api)} text objects to put back; "
                f"one write carries at most {TEXT_OBJECTS_MAX}",
            )
    elif kind in ("number", "checkbox", "url", "email", "phone_number"):
        api = value
    elif kind in ("select", "status"):
        api = None if value is None else _option_ref(value)
    elif kind == "multi_select":
        api = [_option_ref(v) for v in value or []]
    elif kind == "date":
        api = None if value is None else _present(value, DATE_KEYS)
    elif kind == "place":
        api = None if value is None else _present(value, (*PLACE_LIMITS, *PLACE_STRINGS))
    elif kind == "verification":
        # Who verified is not put back: Notion names whoever writes.
        if value is None or value.get("state") == "unverified":
            api = {"state": "unverified"}
        else:
            api = {"state": "verified"}
            if value.get("date"):
                api["date"] = _present(value["date"], DATE_KEYS)
    elif kind == "files":
        api = [_link(name, f) for f in value or []]
    elif kind in ("relation", "people"):
        api = [{"id": v["id"]} for v in value or []]
        if kind == "relation" and len(api) > RELATION_MAX:
            raise Refused(
                "invalid_value",
                f"{name}: {len(api)} pages to put back; a relation takes at most {RELATION_MAX}",
            )
    else:
        raise Refused("unsupported_type", f"{name} is of type {kind}: not written by Trove")
    return Planned(pid=pid, name=name, kind=kind, api=api, flat=flatten_value(raw))


def _link(name: str, element: Mapping[str, Any]) -> dict[str, Any]:
    """A file element as a page held it, in the write form: a link stays one; a
    file Notion hosts is refused, its link lives an hour."""
    if hosted(element):
        raise _hosted(name, element.get("name"))
    url = file_url(element)
    return {"name": element.get("name"), "type": "external", "external": {"url": url}}


def hosted_names(raw: Any) -> list[Any]:
    """The names of the files Notion hosts in a raw files property: what no
    link writes back."""
    if not isinstance(raw, dict):
        return []
    return [f.get("name") for f in raw.get("files") or []
            if hosted(f)]


def _hosted(name: str, file: Any) -> Refused:
    # api_limits reads this module: imported here, not at the top.
    from trove.api_limits import refused

    return refused("hosted_file", f"{name}, file {file!r}")


def _present(value: Mapping[str, Any], keys: Iterable[str]) -> dict[str, Any]:
    return {k: value[k] for k in keys if value.get(k) is not None}


def _rich_item(item: Mapping[str, Any]) -> dict[str, Any]:
    """A rich text object as a page holds it, without what only a read carries
    (`plain_text`, `href`)."""
    kind = item.get("type")
    out: dict[str, Any] = {"type": kind}
    if isinstance(kind, str):
        out[kind] = item.get(kind)
    if kind == "text":
        text = item.get("text") or {}
        out["text"] = {"content": text.get("content", ""), "link": text.get("link")}
    if item.get("annotations"):
        out["annotations"] = item["annotations"]
    return out


def _option_ref(option: Mapping[str, Any]) -> dict[str, Any]:
    return {"id": option["id"]} if option.get("id") else {"name": option["name"]}


def option_key(name: str) -> str:
    """An option's name as Notion matches it: without regard to case and the
    spaces around. How Notion folds case is not documented: `lower`."""
    return name.strip().lower()


def landed(planned: Planned, prop: Mapping[str, Any] | None) -> bool:
    """Whether a property as read from a page holds what `planned` writes."""
    if not isinstance(prop, Mapping) or prop.get("type") != planned.kind:
        return False
    if planned.kind in ("title", "rich_text"):
        # body reads this module: imported here, not at the top.
        from trove.body import same_text

        return same_text(planned.api, prop.get(planned.kind) or [])
    now = flatten_value(prop)
    if planned.kind == "date":
        return _same_date(now, planned.flat)
    if planned.kind == "verification":
        return _same_verification(now, planned.flat)
    if planned.kind == "place":
        return _place(now) == _place(planned.flat)
    if planned.kind in ("relation", "people"):
        return sorted(bare(i) for i in now) == sorted(bare(i) for i in planned.flat)
    return now == planned.flat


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


@dataclass(frozen=True)
class Span:
    """A stretch of text with its marks (`annotations` of the API, only those
    set) and its link."""

    text: str
    marks: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    href: str | None = None


def line_breaks(value: str) -> str:
    """Text with each line break as "\n": Notion keeps a "\r\n" of a rich text as
    "\n", so text sent so is the text it reads back."""
    # Notion drops a lone "\r", so the line break it stands for goes as "\n".
    return value.replace("\r\n", "\n").replace("\r", "\n")


def rich_text(name: str, value: str | Sequence[Span]) -> list[dict[str, Any]]:
    """Plain text, or spans, as the rich text of one property or one block: text
    objects of at most `TEXT_CHUNK` UTF-16 units, a code point never split, at
    most `TEXT_OBJECTS_MAX` of them in all, each line break as "\n"
    (`line_breaks`); Refused past that."""
    spans = [Span(value)] if isinstance(value, str) else value
    out: list[dict[str, Any]] = []
    for span in spans:
        for chunk in _chunks(line_breaks(span.text)):
            text: dict[str, Any] = {"content": chunk}
            if span.href is not None:
                text["link"] = {"url": span.href}
            item: dict[str, Any] = {"type": "text", "text": text}
            if span.marks:
                item["annotations"] = dict(span.marks)
            out.append(item)
    if len(out) > TEXT_OBJECTS_MAX:
        length = sum(len(line_breaks(span.text)) for span in spans)
        raise Refused(
            "invalid_value",
            f"{name}: {length} characters in {len(out)} text objects; one write carries "
            f"at most {TEXT_MAX} ({TEXT_OBJECTS_MAX} text objects of {TEXT_CHUNK}, an "
            "emoji counted as two)",
        )
    return out


def _chunks(value: str) -> list[str]:
    chunks: list[str] = []
    start = units = 0
    for i, char in enumerate(value):
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > TEXT_CHUNK:
            chunks.append(value[start:i])
            start, units = i, 0
        units += width
    if start < len(value):
        chunks.append(value[start:])
    return chunks


def _text(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    _expect(isinstance(value, str), prop, "a string")
    return rich_text(prop["name"], value), line_breaks(value)


def _number(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    _expect(
        value is None
        or (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)),
        prop, "a number or null",
    )
    return value, value


def _checkbox(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    _expect(isinstance(value, bool), prop, "true or false")
    return value, value


def _string_or_null(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    _expect(value is None or isinstance(value, str), prop, "a string or null")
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
    if not isinstance(text, str):
        return False
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return False
    return True


def _date(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    if value is None:
        return None, None
    form = "{start, end?, time_zone?} or null, start an ISO 8601 date"
    _expect(isinstance(value, dict) and set(value) <= set(DATE_KEYS), prop, form)
    _expect(_moment(value.get("start")), prop, form)
    _expect(value.get("end") is None or _moment(value.get("end")), prop, form)
    zone = value.get("time_zone")
    _expect(zone is None or named_zone(zone) is not None, prop, form)
    flat = {"start": value["start"], "end": value.get("end"), "time_zone": value.get("time_zone")}
    return dict(value), flat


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
    _expect(all(b is None or _timed(b) for b in (flat["start"], flat["end"])), prop,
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
        prop, "a list of ids",
    )
    if prop["type"] == "relation" and len(value) > RELATION_MAX:
        raise Refused(
            "invalid_value", f"{prop['name']}: a relation takes at most {RELATION_MAX} pages"
        )
    return [{"id": v} for v in value], sorted(value)


def _files(prop: Mapping[str, Any], value: Any) -> tuple[Any, Any]:
    """A list of {name, url} as links (external files), in its order; a url of
    null, as query shows a file Notion hosts, is refused api_unsupported."""
    form = "a list of {name, url}, each url an https link"
    _expect(isinstance(value, list), prop, form)
    if len(value) > FILES_MAX:
        raise Refused(
            "invalid_value", f"{prop['name']}: {len(value)} files; a write takes at most {FILES_MAX}"
        )
    api, flat = [], []
    for item in value:
        _expect(isinstance(item, dict), prop, form)
        only(prop["name"], item, ("name", "url"))
        name, url = item.get("name"), item.get("url")
        _expect(isinstance(name, str) and name != "", prop, f"{form}, and a name to each")
        if "url" in item and url is None:
            raise _hosted(prop["name"], name)
        _expect(isinstance(url, str) and url.startswith("https://"), prop, form)
        _expect(len(url) <= URL_MAX, prop, f"{form} of at most {URL_MAX} characters")
        api.append({"name": name, "type": "external", "external": {"url": url}})
        flat.append({"name": name, "url": url})
    return api, flat


_CONVERT = {
    "title": _text,
    "rich_text": _text,
    "number": _number,
    "checkbox": _checkbox,
    "url": _string_or_null,
    "email": _string_or_null,
    "phone_number": _string_or_null,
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
    # A write asks only for VERIFICATION_STATES: `expired` is never wanted.
    if verification_state(state) != wanted_state:
        return False
    date, wanted_date = (now or {}).get("date"), (wanted or {}).get("date")
    if wanted_date is None:
        return not (date or {}).get("end")
    return _same_date(date, wanted_date)


def _same_date(now: Any, wanted: Any) -> bool:
    """Two dates by meaning, not by their strings: Notion reads back a time
    written with `time_zone` as the local time there with its offset, and no
    time_zone. Each side's own zone places its times without an offset; a
    read that names another zone than the one written is another date."""
    if now is None or wanted is None:
        return now is None and wanted is None
    read_zone = now.get("time_zone") or None
    written_zone = wanted.get("time_zone") or None
    if read_zone is not None and read_zone != written_zone:
        return False
    return all(
        _same_bound(now.get(k), read_zone, wanted.get(k), written_zone)
        for k in ("start", "end")
    )


def _same_bound(a: str | None, a_zone: str | None, b: str | None, b_zone: str | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if not _timed(a) or not _timed(b):
        # A date without a time is equal only to the same date without a time.
        return not _timed(a) and not _timed(b) and a == b
    return _instant(a, a_zone) == _instant(b, b_zone)


def _timed(text: str) -> bool:
    return "T" in text


def _instant(text: str, zone: str | None) -> datetime:
    """The moment of a date with a time: by its offset; without one, local time in
    `zone`, or UTC with no zone. Fractions of a second are dropped."""
    moment = datetime.fromisoformat(text).replace(microsecond=0)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=named_zone(zone) or UTC)
    return moment.astimezone(UTC)
