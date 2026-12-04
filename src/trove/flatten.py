"""Property objects from the Notion API, laid out in the flat form the readers use.

`query.py` and `aggregate.py` read that form. A type it does not know raises
`UnknownType`, so the sync can degrade that one property rather than fail.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from trove.errors import UnknownType

# Types a writer cannot set; they are left out of `page_version`.
READ_ONLY_TYPES = frozenset(
    {
        "formula",
        "rollup",
        "created_time",
        "created_by",
        "last_edited_time",
        "last_edited_by",
        "unique_id",
        "button",
    }
)


# Keys the page itself owns; a property with one of these names cannot replace it
# (the earlier export's `_RESERVED_FIELDS`, plus `version`).
_SYSTEM_KEYS = frozenset({"id", "url", "created_time", "last_edited_time", "archived", "version"})


@dataclass(frozen=True)
class PageMeta:
    id: str
    url: str
    created_time: str
    last_edited_time: str
    in_trash: bool
    version: str


def _file_url(f: Mapping[str, Any]) -> Any:
    t = f.get("type")
    if t == "external":
        return (f.get("external") or {}).get("url")
    if t == "file":
        return (f.get("file") or {}).get("url")
    return f.get("url")


def _rollup(prop: Mapping[str, Any]) -> Any:
    r = prop.get("rollup") or {}
    rt = r.get("type")
    if rt == "number":
        return r.get("number")
    if rt == "date":
        return r.get("date")
    if rt == "array":
        return [flatten_value(x) for x in (r.get("array") or [])]
    if rt == "incomplete":
        return None
    return r.get(rt)


def _formula(prop: Mapping[str, Any]) -> Any:
    f = prop.get("formula") or {}
    return f.get(f.get("type"))


def _name_of(prop: Mapping[str, Any], key: str) -> Any:
    value = prop.get(key)
    return value.get("name") if value else None


def _text(prop: Mapping[str, Any], key: str) -> str:
    return "".join(x.get("plain_text", "") for x in (prop.get(key) or []))


# relation, multi_select and people are unordered sets in Notion; they are sorted
# so the same members in another order flatten to the same value.
_EXTRACTORS: dict[str, Callable[[Mapping[str, Any]], Any]] = {
    "title": lambda p: _text(p, "title"),
    "rich_text": lambda p: _text(p, "rich_text"),
    "number": lambda p: p.get("number"),
    "select": lambda p: _name_of(p, "select"),
    "multi_select": lambda p: sorted(
        x.get("name") for x in (p.get("multi_select") or []) if x.get("name") is not None
    ),
    "status": lambda p: _name_of(p, "status"),
    "date": lambda p: p.get("date"),
    "checkbox": lambda p: p.get("checkbox", False),
    "url": lambda p: p.get("url"),
    "email": lambda p: p.get("email"),
    "phone_number": lambda p: p.get("phone_number"),
    "relation": lambda p: sorted(x.get("id") for x in (p.get("relation") or []) if x.get("id")),
    "people": lambda p: sorted(x.get("id") for x in (p.get("people") or []) if x.get("id")),
    "files": lambda p: [
        {"name": f.get("name"), "url": _file_url(f)} for f in (p.get("files") or [])
    ],
    "created_time": lambda p: p.get("created_time"),
    "last_edited_time": lambda p: p.get("last_edited_time"),
    "created_by": lambda p: (p.get("created_by") or {}).get("id"),
    "last_edited_by": lambda p: (p.get("last_edited_by") or {}).get("id"),
    "formula": _formula,
    "rollup": _rollup,
    "unique_id": lambda p: p.get("unique_id"),
    "verification": lambda p: p.get("verification"),
    "place": lambda p: p.get("place"),
    "button": lambda _p: None,
}


def flatten_value(prop: Mapping[str, Any]) -> Any:
    kind = prop.get("type")
    extractor = _EXTRACTORS.get(kind) if isinstance(kind, str) else None
    if extractor is None:
        raise UnknownType(kind)
    return extractor(prop)


def page_url(page_id: str) -> str:
    """The page's address, made from its id: the database does not keep the API's
    `url` (`https://app.notion.com/<title slug>-<id hex>`).

    `https://app.notion.com/p/<id hex>` is the form Notion itself hands out for a
    page (the Notion MCP's create-pages answer); a bare
    `/<hex>` is a 404.
    """
    return "https://app.notion.com/p/" + page_id.replace("-", "")


def flatten_page(
    row_props: Mapping[str, Mapping[str, Any]],
    meta: PageMeta,
    names: Mapping[str, str],
) -> dict[str, Any]:
    """Flat row for one page. `row_props` is keyed by property id; ids not in
    `names` (the collection's schema) are dropped."""
    flat: dict[str, Any] = {
        "id": meta.id,
        "url": meta.url,
        "created_time": meta.created_time,
        "last_edited_time": meta.last_edited_time,
        "archived": meta.in_trash,
        "version": meta.version,
    }
    for pid, prop in row_props.items():
        if pid in names and names[pid] not in _SYSTEM_KEYS:
            flat[names[pid]] = flatten_value(prop)
    return flat



def strip_volatile(properties: Mapping[str, Mapping[str, Any] | None]) -> dict[str, Any]:
    """Copy of `properties` without what changes between reads of the same page.

    A `file` element carries a signed link that lives an hour: `file.url` and
    `file.expiry_time` are dropped; `name`, `type` and an `external` url stay.
    The sync stores this form as `props_json` and hashes it for `page_version`;
    a write keeps it in its answer and its journal, which give no signed link
    out. A value that is no property object (None: the page has none) stays.
    """
    out: dict[str, Any] = {}
    for pid, prop in properties.items():
        if not isinstance(prop, Mapping):
            out[pid] = prop
            continue
        prop = dict(prop)
        if prop.get("type") == "files" and isinstance(prop.get("files"), list):
            prop["files"] = [strip_file(f) for f in prop["files"]]
        out[pid] = prop
    return out


def hosted(element: Any) -> bool:
    """Whether a file object — an element of a files property, an icon, a cover —
    is a file Notion hosts: its link is signed and lives an hour, and no link
    writes it back."""
    return isinstance(element, Mapping) and element.get("type") == "file"


def strip_file(element: Any) -> Any:
    """A file object without the signed link of a file Notion hosts (`file.url`,
    `file.expiry_time`); any other value as it is. What a read, an answer and
    the journal of writes keep of it."""
    if not hosted(element):
        return element
    element = dict(element)
    element["file"] = {
        k: v for k, v in (element.get("file") or {}).items() if k not in ("url", "expiry_time")
    }
    return element


# Notion cuts a relation, a people list and the mentions of a text at 25.
CAP = 25


def capped(prop: Mapping[str, Any]) -> bool:
    """Whether the value in a page response may be a slice of the full one.

    relation has an explicit `has_more`; people and text have no flag, so they are
    judged by count: 25 people, or 25 page/user mentions, may be a cut.
    """
    kind = prop.get("type")
    if kind == "relation":
        if "has_more" in prop:
            return bool(prop["has_more"])
        return len(prop.get("relation") or []) >= CAP
    if kind == "people":
        return len(prop.get("people") or []) >= CAP
    if kind in ("title", "rich_text"):
        mentions = [
            x for x in (prop.get(kind) or [])
            if x.get("type") == "mention"
            and (x.get("mention") or {}).get("type") in ("page", "user")
        ]
        return len(mentions) >= CAP
    return False
