"""Property objects from the Notion API, laid out in the flat form the readers use.

`query.py` and `aggregate.py` read that form. A type it does not know raises
`UnknownType`, so the sync can degrade that one property rather than fail.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, NamedTuple
from urllib.parse import SplitResult, urlsplit

from trove.errors import UnknownType
from trove.settings import bare, canonical_or_same
from trove.write_base import ABOVE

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


# Keys a flat item takes from the page itself, not from a property: a property
# with one of these names cannot replace it, and a role in trove.toml may name
# one of them (`created_time` as a date field).
PAGE_KEYS = frozenset({"id", "url", "created_time", "last_edited_time", "archived", "version"})


@dataclass(frozen=True)
class PageMeta:
    id: str
    url: str
    created_time: str
    last_edited_time: str
    in_trash: bool
    version: str


# Icons that are no file object: they carry no file and stay as they are. `icon` is
# one of Notion's built-in icons, a name and a color.
_NOT_FILES = frozenset({"emoji", "custom_emoji", "icon"})


def hosted(element: Any) -> bool:
    """Whether a file object — an element of a files property, an icon, a cover,
    the file of a media block — is a file Notion hosts: its link is signed and
    lives an hour, and no link writes it back.

    A file object is a link only as `external`, or with a `url` and no type (a
    bookmark, an embed); every other type is Notion's own — `file`,
    `file_upload`, or one Notion adds later. An emoji, a custom emoji and a
    built-in icon are no file object. ValueError where the type is a list or an object:
    Notion gives none so, and what is held so in the database was spoiled there.
    """
    if not isinstance(element, Mapping):
        return False
    kind = element.get("type")
    if kind is None:
        return "url" not in element
    if type(kind) in (list, dict):
        raise ValueError("a file object whose type is no name")
    return kind != "external" and kind not in _NOT_FILES


def file_url(element: Mapping[str, Any]) -> Any:
    """The link of a file object; None for a file Notion hosts, whose link is
    signed and not given out."""
    if hosted(element):
        return None
    if element.get("type") == "external":
        return (element.get("external") or {}).get("url")
    return element.get("url")


def signed_link(element: Any) -> SplitResult | None:
    """The link of a file Notion hosts, in its parts; None for any other. Never given out."""
    kind = element.get("type") if hosted(element) else None
    held = element.get(kind) if isinstance(kind, str) else None
    url = held.get("url") if isinstance(held, Mapping) else None
    return urlsplit(url) if isinstance(url, str) else None


def link_path(element: Any) -> str | None:
    """The path of the link of a file Notion hosts; None for any other. The rest of the
    link is signed anew in every read, the path is not."""
    link = signed_link(element)
    return None if link is None else link.path


def path_hash(element: Any) -> str | None:
    """What a file Notion hosts is known by, in a files property or in a block; None for
    any other, and one without a link."""
    path = link_path(element)
    return hashlib.sha256(path.encode()).hexdigest() if path else None


# Keys of the page itself that `query` gives only when `fields` names them, from
# columns of their own (`pages.icon_json`, `pages.parent_json`), in the form
# `page_icon` and `page_parent` make. A property of the same name is read instead.
SHOWN_KEYS = ("icon", "parent")

# The kinds of parent that name one other object, by id under the kind's own key.
_PARENT_IDS = frozenset({"data_source_id", "database_id", "page_id", "block_id"})


def page_icon(icon: Any) -> dict[str, Any] | None:
    """A page's icon as Trove keeps and answers it; None: the page has none.

    An emoji is itself; a link is its url; a file Notion hosts is its type with
    `url` None (`hosted`: its link is signed, and neither the database nor the
    answer holds it); a custom emoji its id and name, its link left out alike;
    a type Notion adds later is its type alone."""
    if icon is None:
        return None
    if not isinstance(icon, Mapping):
        return {"type": None}
    kind = icon.get("type")
    if kind == "emoji":
        return {"type": "emoji", "emoji": icon.get("emoji")}
    if kind == "custom_emoji":
        custom = icon.get("custom_emoji")
        custom = custom if isinstance(custom, Mapping) else {}
        return {"type": "custom_emoji", "id": _spelled(custom.get("id")),
                "name": custom.get("name")}
    if kind == "icon":
        native = icon.get("icon")
        native = native if isinstance(native, Mapping) else {}
        return {"type": "icon", "name": native.get("name"), "color": native.get("color")}
    if hosted(icon):
        return {"type": kind, "url": None} if kind in ("file", "file_upload") else {"type": kind}
    if kind == "external":
        return {"type": "external", "url": file_url(icon)}
    return {"type": kind}


def page_parent(parent: Any) -> dict[str, Any]:
    """A page's parent as Trove keeps and answers it: its type, and the id it
    names as the API spells ids. A page under a data source also has its
    `database_id`, None when Notion does not say it."""
    if not isinstance(parent, Mapping):
        return {"type": None}
    kind = parent.get("type")
    if kind == "workspace":
        return {"type": "workspace"}
    if kind not in _PARENT_IDS:
        return {"type": kind}
    out = {"type": kind, "id": _spelled(parent.get(kind))}
    if kind == "data_source_id":
        out["database_id"] = _spelled(parent.get("database_id"))
    return out


def _spelled(value: Any) -> str | None:
    return canonical_or_same(value) if isinstance(value, str) else None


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


def shows_pages(prop: Mapping[str, Any]) -> bool:
    """Whether the value is a rollup of relations: what `flatten_value` gives is lists of
    page ids, or empty ones."""
    return prop.get("type") == "rollup" and any(
        element.get("type") == "relation" for element in _elements(prop))


def _elements(rollup: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The values a rollup lists; none where it gives one value."""
    r = rollup.get("rollup") or {}
    return (r.get("array") or []) if r.get("type") == "array" else []


# The types of a property that is people itself: ids, whose objects may give the names.
PERSON_KINDS = ("people", "created_by", "last_edited_by")


def persons(prop: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The objects of the people, bots and groups whose ids `flatten_value` gives for
    `prop`: a people property, who made or last edited a page, a rollup of these."""
    kind = prop.get("type")
    if kind == "people":
        found = prop.get("people") or []
    elif kind in PERSON_KINDS:
        found = [prop.get(kind) or {}]
    elif kind == "rollup":
        return [person for element in _elements(prop) for person in persons(element)]
    else:
        return []
    return [person for person in found if person.get("id")]


class Person(NamedTuple):
    """A person, a bot or a group as a page names it."""

    # None where Notion gave none: the integration may not read users.
    name: str | None
    # `person`, `bot` or `group`; None where Notion gave the id alone.
    type: str | None
    # When the page was read (`pages.fetched_at`), "" where that is not known.
    read_at: str

    def over(self, other: Person | None) -> Person:
        """The one of the two that stands for the same id: the name read later, for a
        person may be renamed; one with no name says nothing of the name."""
        if other is None:
            return self
        mine, others = (self.name is not None, self.read_at), (other.name is not None, other.read_at)
        return self if mine > others else other


def person_of(given: Mapping[str, Any], read_at: str | None) -> Person:
    """The person of one of the objects `persons` gives, on a page read at `read_at`."""
    kind = "group" if given.get("object") == "group" else given.get("type")
    return Person(given.get("name"), kind, read_at or "")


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
    "people": lambda p: sorted(x["id"] for x in persons(p)),
    "files": lambda p: [
        {"name": f.get("name"), "url": file_url(f)} for f in (p.get("files") or [])
    ],
    "created_time": lambda p: p.get("created_time"),
    "last_edited_time": lambda p: p.get("last_edited_time"),
    "created_by": lambda p: (p.get("created_by") or {}).get("id"),
    "last_edited_by": lambda p: (p.get("last_edited_by") or {}).get("id"),
    "formula": _formula,
    "rollup": _rollup,
    "unique_id": lambda p: p.get("unique_id"),
    # A row an older version wrote may still hold the address of who verified the page.
    "verification": lambda p: strip_people(p.get("verification")),
    "place": lambda p: p.get("place"),
    "button": lambda _p: None,
}


def flatten_value(prop: Mapping[str, Any]) -> Any:
    kind = prop.get("type")
    extractor = _EXTRACTORS.get(kind) if isinstance(kind, str) else None
    if extractor is None:
        raise UnknownType(kind)
    return extractor(prop)


def leaves(value: Any) -> list[Any]:
    """All that a list of any depth holds, in its order; a value that is no list is its own."""
    if isinstance(value, list):
        return [leaf for element in value for leaf in leaves(element)]
    return [value]


def ids_in(value: Any) -> list[str]:
    """The ids a value of any depth holds. An empty text, left by a page not read since the
    field became one of ids, is none."""
    return [leaf for leaf in leaves(value) if isinstance(leaf, str) and leaf]


def page_url(page_id: str) -> str:
    """The page's address, made from its id: the database does not keep the API's
    `url` (`https://app.notion.com/<title slug>-<id hex>`).

    `https://app.notion.com/p/<id hex>` is the form Notion itself hands out for a
    page (the Notion MCP's create-pages answer); a bare
    `/<hex>` is a 404.
    """
    return "https://app.notion.com/p/" + bare(page_id)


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
        if pid in names and names[pid] not in PAGE_KEYS:
            flat[names[pid]] = flatten_value(prop)
    return flat



# What Trove keeps of a person. Notion puts more into the same object, an avatar and,
# with the right to read it, an email address, and may add keys later: what is not
# named here is not kept.
PERSON_KEYS = ("object", "id", "name", "type")


def strip_people(value: Any) -> Any:
    """Copy of a JSON `value` with every person in it (`"object": "user"`, a bot too),
    at any depth, left with `PERSON_KEYS`."""
    if isinstance(value, list):
        return [strip_people(v) for v in value]
    if not isinstance(value, Mapping):
        return value
    if value.get("object") == "user":
        return {k: value[k] for k in PERSON_KEYS if k in value}
    return {k: strip_people(v) for k, v in value.items()}


def strip_volatile(properties: Mapping[str, Mapping[str, Any] | None]) -> dict[str, Any]:
    """Copy of `properties` without what changes between reads of the same page, and
    with no more of a person than Trove keeps (`strip_people`).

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
        prop = strip_people(prop)
        if prop.get("type") == "files" and isinstance(prop.get("files"), list):
            prop["files"] = [strip_file(f) for f in prop["files"]]
        out[pid] = prop
    return out


def strip_file(element: Any) -> Any:
    """A file object without the signed link of a file Notion hosts (`url` and
    `expiry_time` of its payload, `file.url` for type `file`); any other value
    as it is. What a read, an answer and the journal of writes keep of it."""
    if not hosted(element):
        return element
    element = dict(element)
    kind = element.get("type")
    if isinstance(kind, str) and isinstance(element.get(kind), Mapping):
        element[kind] = {
            k: v for k, v in element[kind].items() if k not in ("url", "expiry_time")
        }
    return element


def strip_record(value: Any) -> Any:
    """`before_json` or `after_json` of a row of the journal of writes as a write
    keeps it: the properties by `strip_volatile`, an icon and a cover by
    `strip_file`, a person anywhere by `strip_people`. Not under `asked`: that is what
    the caller sent, its values by the names of the properties, not Notion's objects."""
    if not isinstance(value, Mapping):
        return value
    out = {k: v if k == "asked" else strip_people(v) for k, v in value.items()}
    if isinstance(out.get("properties"), Mapping):
        out["properties"] = strip_volatile(out["properties"])
    for key in ("icon", "cover"):
        if key in out:
            out[key] = strip_file(out[key])
    return out


# What a row keeps for Trove itself to go on by: what tells the body a write left where it
# could not be read (`left_as`), each property of the page as it left it (`fields`), and hashes
# of the links of files (`path_hash`), by which the same file sent again, or its revert, is
# known, of no use to who reads the journal, and the pages above (`ABOVE`), which are not for
# them.
_FOR_TROVE = frozenset({"left_as", "fields", "path_hash", "namesakes", ABOVE})


def answered_after(value: Any) -> Any:
    """`after_json` as the journal is answered: by `strip_record`, for a row an older version
    wrote may not be cleaned yet, and without what Trove alone reads, that a page was made from
    no template too (`page_create`): None where the row says nothing else, as before the
    request of a write went."""
    kept = strip_record(value)
    if not isinstance(kept, Mapping):
        return kept
    told = {key: held for key, held in kept.items()
            if key not in _FOR_TROVE and (key, held) != ("template", None)}
    return told if told or not kept else None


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
