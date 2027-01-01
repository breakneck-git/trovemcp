"""A relation read by the title of what it points at, a person by the name, and a path
through relations.

The database keeps a relation as page ids, one collection per table of pages; the
join is made here, in memory, over the collections the sync already holds, and the
schema stays as the sync wrote it.

- `{"Author": "Ada Corran"}` on a relation compares with the title of the related
  page as well as with its id, with every operator `query` has; `contains` takes a
  part of the title, or the whole id. A path that ends in a relation is compared in
  the same way.
  A relation into a database Trove does not hold has ids alone: a name is refused, and
  so it is on a rollup that shows a relation, where its database is not known.
- `{"Owner": "Ada Corran"}` on a field of people, or on who created or last edited the
  page, compares with the name in the same way: a name stands for the title. The names
  are those the pages of the collection give (`Loaded.people`). A person with no name is
  as a page not held; where no person in the field has a name, a name is refused, and so
  it is on a rollup of people, compared by id alone.
- `Manuscript.Author` on a review is the author of the reviewed manuscript,
  `Manuscript.Author.Imprint` that author's imprint: field names joined by dots, every
  name but the last a relation. A path reaches a set of values (a manuscript has
  several authors), so it is read like a field
  that holds a list, except that `contains` reads each value reached as it reads the
  end field itself: a part of a title or of one text, a whole element of a list. A real
  field of that name beats a path.

A path works in `where` and in `group_by`; a date at the end of one can be cut by a
`bucket` there, and no range of dates is selectable in `where`.

`sort` by a relation or by people goes by the same names (`ordering`).
"""

from __future__ import annotations

from collections.abc import Container, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from trove.config import Collection
from trove.domain import (
    UNSEEN,
    Calendar,
    Reached,
    Reading,
    apart,
    date_of,
    outside_entry,
)
from trove.errors import BadCondition, CollectionUnavailable
from trove.flatten import CAP, ids_in, leaves
from trove.naming import spelled_in
from trove.query import (
    NoKey,
    asked,
    compared_whole,
    condition_fields,
    name_in_list,
    named_by,
    names_no_id,
    prepared,
    range_on,
    run_query,
    shown,
    undetermined_fields,
    with_linked_ids,
    with_page_ids,
    with_sorted_lists,
)
from trove.settings import canonical_id

if TYPE_CHECKING:
    from trove.catalog import Answer


@dataclass(frozen=True)
class Step:
    """One relation of a path: field `field` of collection `source`, into `target`."""

    source: str
    field: str
    target: str


@dataclass(frozen=True)
class Path:
    text: str
    steps: tuple[Step, ...]
    # The collection the last name belongs to, and that name.
    collection: str
    last: str


@dataclass(frozen=True)
class Notes:
    """What an answer must say about the collections beyond the first step of a path, in
    the words it uses for the first one: a relation cut by the sync (`truncated`, the
    path up to and including it), ids older than the window (`outside_window`, same
    keys) and what a collection on the way cannot be relied on for (`degraded`).

    `undetermined` is of the items selected: those a negation kept although a link of
    theirs leads to a page the database lacks, or a person of theirs has no name, and the
    fields of the condition where."""

    truncated: list[str] = field(default_factory=list)
    outside: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    degraded: list[str] = field(default_factory=list)
    undetermined: dict[str, Any] | None = None


@dataclass(frozen=True)
class Narrowed:
    items: list[dict[str, Any]]
    # What was read for the condition, for a sort of the items to go on with (`ordering`).
    index: _Index
    notes: Notes = field(default_factory=Notes)

    @property
    def read(self) -> list[str]:
        """The collections other than the queried one that the answer was made from."""
        return self.index.read


@dataclass(frozen=True)
class Ordering:
    """What `sort` orders the items by in place of the ids they hold (`run_query`), by the id
    of the item, and what the answer must say of it."""

    keys: dict[str, Any] = field(default_factory=dict)
    notes: Notes = field(default_factory=Notes)


@dataclass(frozen=True)
class Grouped:
    """What to group: items carrying the value of each path, and the collection
    description that knows the paths are lists (and which of them are dates)."""

    items: list[dict[str, Any]]
    collection: Collection
    read: list[str] = field(default_factory=list)
    notes: Notes = field(default_factory=Notes)


_DECLARE = "name its collection in [sources.relations]"
_GRANT = ("give the integration *Read user information without email addresses*; the names come "
          "with the next full pass")


def _no_names(answer: Answer, name: str, field_name: str) -> str | None:
    """Why no name is known of anything the field holds: one compared by id alone
    (`Answer.by_id_alone`), or people Notion named none of (`_unnamed`). None for a field
    that has names."""
    if answer.by_id_alone(name, field_name):
        if answer.shows_people(name, field_name):
            return f"{field_name} is a rollup of people, which takes no name"
        return f"{field_name} {_nowhere(answer, name, field_name)}"
    if answer.holds_people(name, field_name) and _unnamed(answer, name, field_name):
        return f"Notion gave the name of no person in {field_name}"
    return None


def _without_name(answer: Answer, name: str, field_name: str) -> str:
    """How to compare a field that has no names (`_no_names`)."""
    if answer.holds_people(name, field_name):
        how = "id, a group too"
    elif answer.shows_people(name, field_name):
        how = "user id, or by name the property it shows, through a path"
    else:
        how = "page id"
    remedy = _remedy(answer, name, field_name)
    return f"compare it by {how}" + (f", or {remedy}" if remedy else "")


def _remedy(answer: Answer, name: str, field_name: str) -> str | None:
    """What gives names to a field that has none (`_no_names`), where something does."""
    if answer.holds_people(name, field_name):
        return _GRANT
    if answer.by_id_alone(name, field_name) and answer.declarable(name, field_name):
        return _DECLARE
    return None


def _nowhere(answer: Answer, name: str, field_name: str) -> str:
    """Why the pages an unfollowed field holds have no names (`Answer.unfollowed`). Their
    database may be one Trove syncs and cannot read now, and that of a rollup one the
    schemas do not lead to."""
    if refusal := answer.unreadable_target(name, field_name):
        return _closed(refusal)
    known = "know" if answer.declarable(name, field_name) else "sync"
    return f"points at a database Trove does not {known}"


def _closed(refusal: CollectionUnavailable) -> str:
    return f"points at collection {refusal.name!r}, which cannot be read ({refusal.reason})"


def _unnamed(answer: Answer, name: str, field_name: str) -> bool:
    """Whether the field holds someone with no name and no person with one: Notion gives
    none, and a name would find no one, whoever is there. A group with a name does not say
    that people have theirs. Not so of a field empty on every page, or of groups alone."""
    known = answer.people(name)
    hidden = False
    for item in answer.load(name).items:
        for each in ids_in(item.get(field_name)):
            if (person := known.get(each)) is not None:
                if person.name is None:
                    hidden = True
                elif person.type != "group":
                    return False
    return hidden


def annotate(block: dict[str, Any], *notes: Notes) -> None:
    """Put the notes into a collection block (`describe.about`) beside what it says of the
    queried collection's own fields."""
    cut = [name for each in notes for name in each.truncated]
    if cut:
        truncated = block.get("truncated") or {"fields": [], "limit": CAP}
        block["truncated"] = {**truncated, "fields": list(dict.fromkeys([*truncated["fields"], *cut]))}
    outside = {name: entry for each in notes for name, entry in each.outside.items()}
    if outside:
        block["outside_window"] = {**(block.get("outside_window") or {}), **outside}
    for each in notes:
        if each.undetermined:
            block["undetermined"] = each.undetermined
    lines = [line for each in notes for line in each.degraded]
    if lines:
        block["degraded"] = list(dict.fromkeys([*block["degraded"], *lines]))


def parse_path(
    answer: Answer, name: str, text: str, refusal: type[BadCondition] = BadCondition
) -> Path | None:
    """The path `text` stands for in collection `name`, or None when it is a field
    (a name with a dot in it is a field when the schema has it) or has no dot.

    `refusal` for one that cannot be followed: a name the collection lacks, a name
    in the middle that is not a relation, an empty name. It is the caller's, who knows the
    argument the path was given in. A collection on the way that
    the sync cannot read is `CollectionUnavailable`, raised by the read.
    """
    if "." not in text or answer.has_field(name, text):
        return None
    parts = text.split(".")
    if not all(parts):
        raise refusal(text, "a path is field names joined by dots, none of them empty")
    steps: list[Step] = []
    here = name
    for part in parts[:-1]:
        _refuse_problem(answer, text, here, part, refusal)
        target = answer.collection(here).relations.get(part)
        if target is None and answer.unfollowed(here, part):
            declare = f"; {_DECLARE}" if answer.declarable(here, part) else ""
            raise refusal(text, f"{part} in {here} {_nowhere(answer, here, part)}, so the "
                                f"path cannot go on through it{declare}")
        if target is None:
            raise refusal(
                text, f"{part} is not a relation of {here}, so the path cannot go on through it"
            )
        steps.append(Step(here, part, target))
        here = target
    _refuse_problem(answer, text, here, parts[-1], refusal)
    return Path(text, tuple(steps), here, parts[-1])


def _refuse_problem(
    answer: Answer, text: str, here: str, part: str, refusal: type[BadCondition]
) -> None:
    """`refusal` of the path `text` where `here` cannot answer for its field `part`."""
    problem = answer.field_problem(here, part)
    if problem:
        raise refusal(text, f"{part} in {here}: {problem}",
                      lacks=here if answer.lacks(here, part) else None)


def cut_fields(answer: Answer, name: str, fields: list[str]) -> list[str]:
    """The fields of `name` whose being cut can change what a condition on `fields`
    selects: a path stands on the first relation it follows."""
    out: list[str] = []
    for each in fields:
        path = answer.path(name, each)
        first = path.steps[0].field if path and path.steps else each
        if first not in out:
            out.append(first)
    return out


def narrow(
    answer: Answer,
    name: str,
    items: list[dict[str, Any]],
    where: dict[str, Any],
    calendar: Calendar | None = None,
    judged: bool = False,
) -> Narrowed:
    """The items satisfying `where`, as they are, with relations and paths read as
    described above. `judged` as `run_query` takes it.

    The condition is run over copies that carry what the join found, so the items
    that come back are the pages themselves: a relation still holds its ids.
    """
    spec = answer.collection(name)
    index = _Index(answer)
    if not where:
        return Narrowed(items, index)
    where = with_page_ids(spelled_in(where))
    fields = condition_fields(where)
    paths = {text: path for text in fields if (path := answer.path(name, text)) is not None}
    names = [each for each in fields if each not in paths and _by_name(answer, name, each)]
    for path in paths.values():
        dates = answer.collection(path.collection).date_fields
        if dates.get(path.last):
            raise BadCondition(
                path.text,
                f"{path.last} at the end of the path is a date; a date reached through "
                "a path is grouped with group_by and a bucket, and cannot be selected "
                "in where",
            )
        # A date that is its own text is compared as the text it is, not as a date.
        operator = range_on(where, path.text)
        if operator and path.last in dates:
            raise BadCondition(
                path.text,
                f"{path.last} at the end of the path is a date, and {operator} does not "
                "select by a date reached through a path; group it with group_by and a "
                'bucket, or take a part of its text, such as {"contains": "2026-10"}',
            )
    # Other spellings of an id the condition names, by field; `id` itself is
    # spelled as stored already.
    spelled: dict[str, dict[str, list[str]]] = {}
    kinds: dict[str, str | None] = {}
    for each in fields:
        path = paths.get(each)
        holder, last = (path.collection, path.last) if path else (name, each)
        alone, named = answer.by_id_alone(holder, last), _by_name(answer, holder, last)
        if not alone:
            kinds[each] = answer.kind(holder, last)
        if names_no_id(where, each) and (why := _no_names(answer, holder, last)) is not None:
            raise BadCondition(each, f"{why}: {_without_name(answer, holder, last)}")
        if alone or named or (path is not None and last == "id"):
            where, spelled[each] = with_linked_ids(
                where, each, lists_as_written=named and path is not None)
        if path is None:
            if named and (title := name_in_list(where, each)) is not None:
                how = (f"{asked('contains', title)} to ask for one by name" if title
                       else f"{asked('exists', False)} to ask for none")
                raise BadCondition(each, f"{each} holds a list of ids, which no list with a name "
                                         f"equals; use {how}, or a list of all the ids")
            where = with_sorted_lists(where, each, answer.kind(name, each))
    alone_here = [each for each in fields if each not in paths and answer.by_id_alone(name, each)]
    # In the order of a list given whole (`with_sorted_lists`): one of the letters as the page
    # has them may be another.
    tags = [each for each in fields if each not in paths
            and kinds.get(each) == "multi_select" and compared_whole(where, each)]
    if not paths and not names and not alone_here and not tags:
        return Narrowed(run_query(
            items, where=where, collection=spec, calendar=calendar, kinds=kinds,
            judged=judged).items, index)

    # What a path reads depends on the ids of its first relation alone, and a field on its
    # own: items that hold the same ids share one reading, and nothing changes it.
    reads: dict[tuple[str, tuple[str, ...] | str], list[Any]] = {}
    copies = []
    for item in items:
        copy = dict(item)
        for each in names:
            stored = item.get(each)
            ids = ids_in(stored)
            # The ids do not tell how a rollup holds them, a list for each page it shows, nor
            # a lone id from a list of one: the first is not shared, the second is by itself.
            same = tuple(ids) if stored == ids else stored if isinstance(stored, str) else None
            reading = None if same is None else reads.get((each, same))
            if reading is None:
                titles, untitled = index.names_of(name, each, ids)
                reading = _as_relation(ids, titles, stored, spelled.get(each), bool(untitled))
                if same is not None:
                    reads[each, same] = reading
            copy[each] = reading
        for each in tags:
            if isinstance(held := item.get(each), list):
                copy[each] = sorted(spelled_in(held), key=str)
        for each in alone_here:
            ids = ids_in(item.get(each))
            copy[each] = _as_relation(ids, [], item.get(each), spelled.get(each))
        for text, path in paths.items():
            linked = (text, _first(path, item))
            if linked not in reads:
                reads[linked] = _as_condition_reads(index.reach(path, item), spelled.get(text))
            copy[text] = reads[linked]
        copies.append(copy)
    view = replace(spec, joined=(*spec.joined, *paths, *names, *alone_here))
    matched = run_query(
        copies, where=where, collection=view, calendar=calendar, kinds=kinds, judged=judged).items
    kept = {c["id"] for c in matched}
    notes = replace(index.notes(), undetermined=_undetermined(matched, where, view, calendar))
    return Narrowed([item for item in items if item["id"] in kept], index, notes)


def ordering(answer: Answer, name: str, narrowed: Narrowed, field_name: str) -> Ordering:
    """How `sort` by `field_name` orders the items of `narrowed`, where it holds ids: by the
    names a condition compares it with. Those of one item go in the order of the alphabet,
    for Notion keeps them in none, and one mark that a name is not known after them. An item
    with no name known has no key (`NoKey`), and stands among such by its ids. A rollup of
    pages that hold nothing is a list with no id in it, and as empty as no list.

    Where the field has no names at all the ids order the items, as they are, and `degraded`
    says why. A field of any other value is left to `run_query`, and so is an item with any other
    in a rollup or a formula said to hold ids (`[sources.relations]`). In a relation or a field of
    people another value is one of before the field held ids: no name is known of it, and
    it stands so (`NoKey`) after the ids too, where they alone order the items."""
    if not (answer.by_id_alone(name, field_name) or _by_name(answer, name, field_name)):
        return Ordering()
    ids_only = answer.kind(name, field_name) == "relation" or answer.holds_people(name, field_name)
    held: dict[str, list[str]] = {}
    keys: dict[str, Any] = {}
    before = False
    for item in narrowed.items:
        value = item.get(field_name)
        ids = ids_in(value)
        if any(map(canonical_id, ids)):
            held[item["id"]] = ids
        elif all(each in (None, "") for each in leaves(value)):
            if isinstance(value, list):
                keys[item["id"]] = None
        elif ids_only:
            keys[item["id"]] = NoKey(tuple(ids or [str(value)]))
            before = True
    if not held and not before:
        return Ordering(keys)
    why = _no_names(answer, name, field_name)
    if why is None:
        try:
            known, _ = narrowed.index.known(name, field_name)
        except CollectionUnavailable as exc:  # trove.toml leads the relation into it
            why = f"{field_name} {_closed(exc)}"
    if why is not None:
        if held:
            remedy = _remedy(answer, name, field_name)
            said = ("so the items are in the order of the ids it holds"
                    + (f"; {remedy}" if remedy else ""))
        else:
            said = ("and no item holds an id: those with a value of before it held ids are in "
                    "the order of its text")
        return Ordering(keys, Notes(degraded=[f"sort: {why}, {said}"]))
    for page_id, ids in held.items():
        names = {known.get(each) or None for each in ids}
        there = sorted(each for each in names if each is not None)
        lost = [NoKey()] if None in names else []
        keys[page_id] = (*there, *lost) if there else NoKey(tuple(ids))
    target = answer.collection(name).relations.get(field_name)
    lines = [] if target is None else [f"{target}: {each}" for each in answer.degraded(target)]
    return Ordering(keys, Notes(degraded=lines))


def _undetermined(
    matched: list[dict[str, Any]],
    where: dict[str, Any],
    view: Collection,
    calendar: Calendar | None,
) -> dict[str, Any] | None:
    """`{"fields": those of the condition, "count", "ids", "truncated"}` over every item
    selected, whatever part of them the answer returns; None when there is none."""
    where = prepared(where)
    doubts = {
        item["id"]: found for item in matched
        if (found := undetermined_fields(item, where, view, calendar))
    }
    if not doubts:
        return None
    fields = list(dict.fromkeys(name for found in doubts.values() for name in found))
    return {"fields": fields, **outside_entry(list(doubts))}


def group_view(
    answer: Answer, name: str, items: list[dict[str, Any]], fields: list[str]
) -> Grouped:
    """`items` ready to be grouped by `fields`: each path among them carries the list
    of values it reaches, under its own text."""
    spec = answer.collection(name)
    paths = {text: path for text in fields if (path := answer.path(name, text)) is not None}
    if not paths:
        return Grouped(items, spec)
    index = _Index(answer)
    dates = {
        text: "" for text, path in paths.items()
        if path.last in answer.collection(path.collection).date_fields
    }
    view = replace(
        spec, joined=(*spec.joined, *paths), date_fields={**spec.date_fields, **dates}
    )
    copies = [
        {**item, **{text: _as_group(index.reach(path, item)) for text, path in paths.items()}}
        for item in items
    ]
    return Grouped(copies, view, index.read, index.notes())


@dataclass(frozen=True)
class _Found:
    """What one path reaches from one item."""

    # The values at the end, as `group_by` gives them: for a relation there, the titles of
    # the pages it points at; for people, their ids.
    values: list[Any]
    # What `contains` reads by a part: those of them that are texts, or show as one, and the
    # names of people.
    texts: list[str]
    # Ids that `where` compares beside the values or the names: all a relation or people at
    # the end hold, or, for `id`, those of the missing pages ended at.
    ids: list[str]
    # A page on the way is missing, so what the path ends in is partly unknown.
    unseen: bool
    # The pages missing at the end, or the people there with no name: their ids are known,
    # nothing else of them.
    untitled: list[str]
    # A link leads to a missing page, on the way or at the end.
    lost: bool
    # The end is compared by id and by name (`_by_name`).
    named: bool = False
    # The field at the end may hold an empty text, and one of the pages there does: no value
    # to `group_by`, and to a condition one it may ask for, as on the field itself.
    text: bool = False
    empty: bool = False


class _Index:
    """The pages and titles of the collections one call reads, each built once."""

    def __init__(self, answer: Answer) -> None:
        self._answer = answer
        self._pages: dict[str, dict[str, dict[str, Any]]] = {}
        self._titles: dict[str, dict[str, str]] = {}
        self._people: dict[str, dict[str, str]] = {}
        # (collection, field compared by name) -> what `known` gives.
        self._names: dict[tuple[str, str], tuple[Mapping[str, str], Container[str]]] = {}
        # path -> for each step, the pages it reached from every item, by id.
        self._trails: dict[Path, list[dict[str, dict[str, Any]]]] = {}
        # (path, the ids of its first relation) -> what it reached.
        self._reached: dict[tuple[Path, tuple[str, ...]], _Found] = {}
        self.read: list[str] = []

    def pages(self, name: str) -> dict[str, dict[str, Any]]:
        if name not in self._pages:
            self._pages[name] = {item["id"]: item for item in self._answer.load(name).items}
            self._note(name)
        return self._pages[name]

    def titles(self, name: str) -> dict[str, str]:
        if name not in self._titles:
            title = self._answer.collection(name).title_field
            self._titles[name] = {
                page_id: page[title] for page_id, page in self.pages(name).items()
                if isinstance(page.get(title), str)
            }
        return self._titles[name]

    def names_of(self, name: str, field_name: str, ids: list[str]) -> tuple[list[str], list[str]]:
        """Of the ids a field compared by name (`_by_name`) holds: the names, each once,
        and the ids whose name is not known."""
        known, held = self.known(name, field_name)
        return (list(dict.fromkeys(known[each] for each in ids if each in known)),
                [each for each in ids if each not in held])

    def known(self, name: str, field_name: str) -> tuple[Mapping[str, str], Container[str]]:
        """Of a field compared by name: the names by id, and the ids that are known. A page
        is named by its title, one that may be empty, a person by the name the collection
        gives."""
        found = self._names.get((name, field_name))
        if found is None:
            target = self._answer.collection(name).relations.get(field_name)
            if target is None:
                people = self.people(name)
                found = people, people
            else:
                found = self.titles(target), self.pages(target)
            self._names[name, field_name] = found
        return found

    def people(self, name: str) -> dict[str, str]:
        if name not in self._people:
            self._people[name] = {
                who: person.name for who, person in self._answer.people(name).items()
                if person.name is not None
            }
        return self._people[name]

    def reach(self, path: Path, item: dict[str, Any]) -> _Found:
        """What the path reaches from `item`, each value once in the order met: read
        once for each list of ids its first relation holds, which is all it depends on."""
        key = (path, _first(path, item))
        found = self._reached.get(key)
        if found is None:
            found = self._reached[key] = self._walk(path, item)
        return found

    def _walk(self, path: Path, item: dict[str, Any]) -> _Found:
        trail = self._trails.setdefault(path, [{} for _ in path.steps])
        pages = [item]
        # For each step, the ids of the pages on it that the database does not hold.
        missing: list[dict[str, None]] = []
        for depth, step in enumerate(path.steps):
            by_id = self.pages(step.target)
            reached: dict[str, dict[str, Any]] = {}
            lost: dict[str, None] = {}
            for page in pages:
                for page_id in ids_in(page.get(step.field)):
                    if page_id in by_id:
                        reached[page_id] = by_id[page_id]
                    else:
                        lost[page_id] = None
            pages = list(reached.values())
            trail[depth].update(reached)
            missing.append(lost)
        unseen = any(missing)
        if _by_name(self._answer, path.collection, path.last):
            ids = list(dict.fromkeys(
                each for page in pages for each in ids_in(page.get(path.last))
            ))
            names, untitled = self.names_of(path.collection, path.last, ids)
            if self._answer.holds_people(path.collection, path.last):
                return _Found(ids, names, ids, unseen, untitled, lost=unseen, named=True)
            return _Found(names, names, ids, unseen, untitled, lost=unseen or bool(untitled),
                          named=True)
        values: list[Any] = []
        compared: list[Any] = []
        texts: dict[str, None] = {}
        text = self._answer.kind(path.collection, path.last) in ("title", "rich_text", "formula")
        empty = any(page.get(path.last) == "" for page in pages)
        for page in pages:
            found, whole = self._values(path, page)
            for value in found:
                if (mark := apart(value)) not in compared:
                    compared.append(mark)
                    values.append(value)
            texts.update((each, None) for each in whole)
        if path.last == "id":
            # The last relation holds the id of a page whether the database has it or not.
            ids = list(missing[-1])
            return _Found(values, list(texts), ids, any(missing[:-1]), ids, lost=unseen)
        return _Found(values, list(texts), [], unseen, [], lost=unseen, text=text,
                      empty=empty)

    def _values(self, path: Path, page: dict[str, Any]) -> tuple[list[Any], list[str]]:
        """The values of the end field on `page`, and those of them that are texts, an ID
        by its own."""
        spec = self._answer.collection(path.collection)
        if spec.date_fields.get(path.last):
            stored = date_of(page, path.last, spec)
            return ([] if stored is None else [stored]), []
        raw = page.get(path.last)
        values = [value for value in leaves(raw) if value not in ("", None)]
        text = shown(raw)
        return values, [text] if isinstance(text, str) and text else []

    def notes(self) -> Notes:
        """What the pages reached beyond the first step say of the answer: for each step
        (depth 1 is the pages the first relation reached), the field read there cut on
        any of them, ids it holds beyond a window, and the collection's degradations."""
        notes = Notes()
        for path, trail in self._trails.items():
            parts = path.text.split(".")
            for depth, reached in enumerate(trail, start=1):
                collection = path.steps[depth - 1].target
                name = parts[depth]
                prefix = ".".join(parts[: depth + 1])
                incomplete = self._answer.load(collection).incomplete
                cut = any(name in incomplete.get(page_id, ()) for page_id in reached)
                if cut and prefix not in notes.truncated:
                    notes.truncated.append(prefix)
                target = self._answer.collection(collection).relations.get(name)
                if target is not None and self._answer.coverage(target) == "window":
                    notes.outside[prefix] = self._outside(target, name, reached)
                notes.degraded.extend(
                    line for line in (
                        f"{collection}: {each}" for each in self._answer.degraded(collection)
                    ) if line not in notes.degraded
                )
        return notes

    def _outside(
        self, target: str, name: str, reached: dict[str, dict[str, Any]]
    ) -> dict[str, Any] | None:
        try:
            held = self._answer.load(target).items
        except CollectionUnavailable:
            return None
        ids = {item["id"] for item in held}
        found = {
            leaf: None for page in reached.values()
            for leaf in ids_in(page.get(name)) if leaf not in ids
        }
        return outside_entry(list(found))

    def _note(self, name: str) -> None:
        if name not in self.read:
            self.read.append(name)


def _as_relation(
    ids: list[str], titles: list[str], stored: Any, spelled: dict[str, list[str]] | None,
    lost: bool = False, unseen: bool = False, untitled: list[str] | None = None,
) -> Reading:
    """What `where` compares a relation or people with, of a field or at the end of a
    path: the ids and the titles, or the names. At the end of a path (`untitled` given)
    other spellings stand beside a title that is an id as well, as a path always read them."""
    titles = list(dict.fromkeys(spelled_in(titles)))
    named = ids if untitled is None else [*ids, *titles]
    return Reading([*ids, *_beside(named, spelled)], titles, stored, lost, unseen, untitled)


def _as_condition_reads(found: _Found, spelled: dict[str, list[str]] | None) -> list[Any]:
    """A path's value in `where`. A missing page on the way hides what lies behind it: the
    item is not empty and is nothing the condition names."""
    if found.named:
        return _as_relation(
            found.ids, found.texts, found.ids, spelled, bool(found.untitled), found.unseen,
            found.untitled,
        )
    reached = [*spelled_in(found.values), *found.ids]
    hidden = [UNSEEN] if found.unseen else []
    empty = [""] if found.empty else []
    names = [name for each in reached for name in named_by(each)]
    return Reached(
        [*names, *_beside(reached, spelled), *empty, *hidden], lost=found.lost,
        texts=spelled_in(found.texts),
        stored=[*reached, *hidden], ids_known=not found.unseen,
        shown=[*(shown(each) for each in reached), *hidden], blank=found.text,
    )


def _beside(ids: list[Any], spelled: dict[str, list[str]] | None) -> list[str]:
    """The spellings a condition names any of `ids` by, to be read beside them."""
    if not spelled:
        return []
    return [other for each in ids if isinstance(each, str) for other in spelled.get(each, ())]


def _as_group(found: _Found) -> Reached:
    """A path's value in `group_by`: what it reached, never the ids beside the titles nor the
    names beside the ids; a lost link is `unresolved`."""
    return Reached(found.values, lost=found.lost)


def _by_name(answer: Answer, name: str, field_name: str) -> bool:
    """Whether a condition reads the field by the names of what its ids stand for: a
    relation followed, or people."""
    return (field_name in answer.collection(name).relations
            or answer.holds_people(name, field_name))


def _first(path: Path, item: dict[str, Any]) -> tuple[str, ...]:
    """The ids the first relation of `path` holds on `item`: all a reading of the
    path from it depends on."""
    return tuple(ids_in(item.get(path.steps[0].field)))
