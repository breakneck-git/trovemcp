"""`version`: a hash of what a writer could change on a page.

A write sends back the `version` it read; if the page was edited meanwhile, the
hash differs and the write is refused. Read-only properties are left out so a
formula recomputing or `last_edited_time` moving does not count as an edit.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from trove.flatten import CAP, READ_ONLY_TYPES, capped, file_url, hosted

CAPPED = {"capped": True}


def verification_state(state: Any) -> Any:
    """A verification's state as a version and a write compare it: `expired` is
    a verified page past its end, which Notion turns by the clock alone."""
    return "verified" if state == "expired" else state


def _option_key(option: Mapping[str, Any]) -> Any:
    # The id survives a rename or a recolour; the name is the fallback.
    return option.get("id") or option.get("name")


def _rich_text_item(item: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"type": item.get("type"), "annotations": item.get("annotations")}
    kind = item.get("type")
    if kind == "text":
        text = item.get("text") or {}
        out["text"] = {"content": text.get("content"), "link": text.get("link")}
    elif kind == "equation":
        out["equation"] = item.get("equation")
    elif kind == "mention":
        mention = item.get("mention") or {}
        mkind = mention.get("type")
        if mkind == "date":
            out["mention"] = {"type": "date", "date": mention.get("date")}
        elif mkind == "template_mention":
            # today / now / me: the value is the whole content, there is no id.
            out["mention"] = {"type": mkind, "template_mention": mention.get(mkind)}
        else:
            target = mention.get(mkind) or {}
            out["mention"] = {"type": mkind, "id": target.get("id") or target.get("url")}
    return out


def normalize_writable(prop: Mapping[str, Any]) -> Any:
    """The form of a property that goes into the hash: what a person edits.

    Left out is whatever Notion changes or derives on its own: names and avatars of
    people, the text and link of a mention, an option's name and colour under the
    same id, `expired` for `verified`, signed file links, and the members of a
    slice of 25 (those collapse to a marker, since any slice would do).
    """
    kind = prop.get("type")
    value = prop.get(kind) if isinstance(kind, str) else None
    if kind in ("title", "rich_text"):
        return [_rich_text_item(x) for x in (value or [])]
    if kind in ("relation", "people"):
        if capped(prop):
            return CAPPED
        return sorted(x.get("id") for x in (value or []) if x.get("id"))
    if kind in ("select", "status"):
        return _option_key(value) if value else None
    if kind == "multi_select":
        return sorted(_option_key(x) for x in (value or []))
    if kind == "files":
        files = []
        for f in value or []:
            entry: dict[str, Any] = {"name": f.get("name"), "type": f.get("type")}
            if not hosted(f):
                entry["external"] = {"url": file_url(f)}
            files.append(entry)
        return files
    if kind == "verification":
        if not value:
            return None
        state = value.get("state")
        return {
            "state": verification_state(state),
            "date": value.get("date"),
            "verified_by": (value.get("verified_by") or {}).get("id"),
        }
    if kind == "date":
        if not value:
            return None
        return {k: value.get(k) for k in ("start", "end", "time_zone")}
    return value


def canonical_json(value: Any) -> str:
    """`value` as JSON in one spelling: keys sorted, no spaces, text as it is.
    The one form Trove hashes and keeps, so an unchanged value is the same text."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


# A surrogate as JSON escapes it, a pair too, which is one whole character.
_SURROGATE = re.compile(r"\\u[dD][89a-fA-F]")


def read_json(text: str | bytes) -> Any:
    """What the database keeps as the JSON `text`; ValueError where it cannot be read: no
    JSON, nested too deep, with half of a character (a lone surrogate), or no text at all (a
    BLOB, as bytes). Trove writes no such text (`notion._parsed`), and no database could take
    it back."""
    if not isinstance(text, str):
        raise ValueError("bytes, not a text")  # noqa: TRY004
    try:
        value = json.loads(text)
        if _SURROGATE.search(text):
            canonical_json(value).encode()  # UnicodeEncodeError is a ValueError
    except RecursionError:
        raise ValueError("nested too deep to be read") from None
    return value


def object_of(text: str | None) -> dict[str, Any] | None:
    """The object the database keeps as the JSON `text`; None where there is none, or it
    cannot be read (`read_json`), or is no object. A pass of the sync reads what
    it holds by this alone: a text spoiled in the file says nothing, and stops no pass."""
    try:
        held = read_json(text) if text else None
    except ValueError:
        return None
    return held if isinstance(held, dict) else None


def page_version(
    properties: Mapping[str, Mapping[str, Any]],
    incomplete: Mapping[str, Any] | None = None,
) -> str:
    """sha256 hex of the writable properties, keyed by property id.

    `incomplete`: None for the properties as a page object gives them, where a
    relation or people list of 25 or more may be a slice and hashes as CAPPED. A
    mapping for properties read whole (`relations.complete`): every such list is
    hashed in full, but those it names, which could not be read whole (CAPPED, a
    text cut at its mentions too).
    The two agree on a page with no such list; the version a caller reads and a
    write checks is the whole one, so an edit past the 25th member is seen."""
    writable = {
        pid: normalize_whole(pid, prop, incomplete)
        for pid, prop in properties.items()
        if prop.get("type") not in READ_ONLY_TYPES
    }
    blob = canonical_json(writable)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def normalize_whole(
    pid: str, prop: Mapping[str, Any], incomplete: Mapping[str, Any] | None
) -> Any:
    """`normalize_writable` of a property with id `pid`, its list hashed whole by
    `incomplete` as `page_version` says."""
    kind = prop.get("type")
    if incomplete is not None and pid in incomplete:
        return CAPPED  # a slice, of a list or of a text's mentions
    if incomplete is None or kind not in ("relation", "people"):
        return normalize_writable(prop)
    return sorted(x.get("id") for x in (prop.get(kind) or []) if x.get("id"))


def stored_version(props: Mapping[str, Mapping[str, Any]], incomplete_json: str | None,
                   column: str) -> str:
    """The version of a page as Trove holds it: its `props_json`, read whole, and
    its `incomplete_json`; what `query` and the other reads show. `column` is the
    row's `version`, the sync's mark of the page as listed: on a page with no value
    a page object cuts (`_long`) it is the same, and is taken as it is."""
    if not incomplete_json and not any(_long(prop) for prop in props.values()):
        return column
    return page_version(props, json.loads(incomplete_json) if incomplete_json else {})


def _long(prop: Mapping[str, Any]) -> bool:
    """Whether a property held whole comes cut in a page object (`capped`), where
    the column hashed its slice: a relation by its length, the rest as `capped`
    tells (people by theirs, text by its mentions)."""
    if prop.get("type") == "relation":
        return len(prop.get("relation") or []) >= CAP
    return capped(prop)


def schema_hash(properties: Mapping[str, Any]) -> str:
    """sha256 hex of a data source's `properties` as the API gives them, keys
    sorted: the `schema_hash` of `describe` and the `expected_schema_hash` of a
    change of the schema. The properties alone: a title
    or an icon changed meanwhile does not undo a change of a property."""
    blob = canonical_json(properties)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
