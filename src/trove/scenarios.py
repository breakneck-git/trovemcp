"""Whole answers, assembled from the smaller tools.

What goes into a briefing is a property of a workspace rather than of the
server, so the sections are declared in the config and composed here. Both
answers read one `Answer`: every collection they touch from one selection of
`sync_state`.
"""

from __future__ import annotations

from typing import Any

from trove.aggregate import aggregate, group_fields
from trove.catalog import Answer
from trove.config import Collection, Scenarios
from trove.describe import about, truncation
from trove.domain import Calendar, select_state
from trove.errors import (
    AmbiguousProject,
    BadCondition,
    CollectionUnavailable,
    UnknownProject,
)
from trove.join import annotate, cut_fields, group_view, narrow
from trove.query import ANY_OF, condition_fields, run_query
from trove.write_values import Refused


def briefing(answer: Answer, scenarios: Scenarios, today: str) -> dict[str, Any]:
    calendar = answer.calendar(today)
    sections = [
        _section(answer, scenarios, declared, calendar) for declared in scenarios.briefing_sections
    ]
    return {"today": today, "sections": sections}


def _section(
    answer: Answer, scenarios: Scenarios, declared: Any, calendar: Calendar
) -> dict[str, Any]:
    """One section; one that cannot be answered says why, and the rest still answer
    (a schema change takes a field, not the briefing)."""
    name = declared["collection"]
    where = _fill_today(
        declared.get("where"), scenarios.today_token, calendar.today.isoformat()
    ) or {}
    try:
        return _answered(answer, declared, name, where, calendar)
    except (BadCondition, CollectionUnavailable, Refused) as exc:
        return {"title": declared["title"], "collection": name, "broken": str(exc)}


def _answered(
    answer: Answer, declared: Any, name: str, where: dict[str, Any], calendar: Calendar
) -> dict[str, Any]:
    spec = answer.collection(name)
    loaded = answer.load(name)
    group_by = declared.get("group_by")
    fields = group_fields(group_by) if group_by else []
    if declared.get("bucket") and not group_by:
        # Read only by a grouped section: a bucket here would be dropped without a word.
        raise BadCondition("bucket", "a section's bucket needs a group_by to cut")
    asked: list[str] = []
    if not group_by:
        # Only a plain section reads these; a grouped one answers with its groups.
        asked += declared.get("fields") or []
        if declared.get("sort"):
            asked.append(declared["sort"])
    answer.check_condition(name, where, asked, grouped=fields)
    candidates = select_state(loaded.comparable(where, cut_fields(answer, name, condition_fields(where))), spec, declared.get("state", "any"))
    narrowed = narrow(answer, name, candidates, where, calendar)
    items = narrowed.items
    conditioned = cut_fields(answer, name, condition_fields(where))
    section: dict[str, Any] = {"title": declared["title"]}

    if group_by:
        resolve = {
            field: (answer.title_resolver(spec.relations[field]))
            for field in fields
            if field in spec.relations
        }
        grouped = group_view(answer, name, items, fields)
        measured = aggregate(
            grouped.items, group_by=group_by, resolve=resolve, collection=grouped.collection,
            bucket=declared.get("bucket"), calendar=calendar,
        )
        section.update(about(answer, name, items, conditioned, candidates))
        annotate(section, narrowed.notes, grouped.notes)
        _note_joins(section, narrowed.read + grouped.read)
        section["group_by"] = group_by
        if measured.bucket:
            section["bucket"] = measured.bucket
        section["item_count"] = measured.item_count
        section["without_value"] = measured.without_value
        section["unresolved"] = measured.unresolved
        if measured.partly_unresolved:
            section["partly_unresolved"] = measured.partly_unresolved
        if measured.counted_in_several_groups:
            section["counted_in_several_groups"] = measured.counted_in_several_groups
        section["groups"] = measured.groups
        return section

    result = run_query(
        items,
        fields=declared.get("fields"),
        sort=declared.get("sort"),
        limit=declared.get("limit"),
        collection=spec,
        calendar=calendar,
    )
    section.update(
        about(answer, name, _whole(loaded.items, result.items), conditioned, candidates)
    )
    annotate(section, narrowed.notes)
    _note_joins(section, narrowed.read)
    section["count"] = result.count
    section["returned"] = result.returned
    section["items"] = result.items
    return section


def _note_joins(section: dict[str, Any], read: list[str]) -> None:
    """Name the collections a relation by name or a path read beyond the section's own,
    so the briefing's freshness counts them."""
    if read:
        section["joined_with"] = list(dict.fromkeys(read))


def _whole(items: list[dict[str, Any]], answered: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The pages behind a projected result, by id: the block reads their fields."""
    wanted = {item.get("id") for item in answered}
    return [item for item in items if item["id"] in wanted]


def _fill_today(where: Any, token: str, today: str) -> Any:
    """Replace the today placeholder wherever it appears in a condition."""
    if isinstance(where, dict):
        return {key: _fill_today(value, token, today) for key, value in where.items()}
    if isinstance(where, list):
        return [_fill_today(value, token, today) for value in where]
    return today if where == token else where


def project_dossier(
    answer: Answer, scenarios: Scenarios, project: str, limit: int | None = None
) -> dict[str, Any]:
    """Everything that points at one project.

    Built from the pages that point back: they carry their pointer whole, and
    counting them needs no trust in the project's own relation fields. A field
    the sync could not read whole on either side is named in `truncated`.

    Counts come from the whole of that reverse index; the items listed are the
    live ones, because a dossier that showed an arbitrary slice of a hundred
    closed items would bury the work that is still open. What was listed and
    what was only counted is stated in the answer.
    """
    limit = scenarios.dossier_limit if limit is None else limit
    projects_name = scenarios.projects()
    projects = answer.load(projects_name).items
    record = _find_project(projects, project, answer.collection(projects_name).title_field)

    related: dict[str, Any] = {}
    for name in answer.names:
        try:
            spec = answer.collection(name)
        except CollectionUnavailable as exc:
            related[name] = {"broken": exc.reason}
            continue
        fields = [f for f, target in spec.relations.items() if target == projects_name]
        if not fields:
            continue
        # One condition over every relation, so the count, the items and the cut
        # fields the answer names are of the one selection.
        where: dict[str, Any] = {ANY_OF: [{f: {"contains": record["id"]}} for f in fields]}
        every = answer.load(name).comparable(where)
        if name == projects_name:
            # A project that points at itself is not thereby related to itself: not
            # listed, not counted, and its cut field is no hint that a page is missing.
            every = [item for item in every if item["id"] != record["id"]]
        pointing = run_query(every, where=where, collection=spec).items
        # A page whose pointer back was cut may point here too: the count says so.
        entry: dict[str, Any] = {
            "field": fields[0],
            "fields": fields,
            **about(answer, name, pointing, condition_fields(where), every),
        }
        if spec.status_field or spec.archived_rollup:
            listed = select_state(pointing, spec, "active")
            entry["active"] = len(listed)
            entry["closed"] = len(pointing) - len(listed)
            entry["listed"] = "active"
        else:
            listed = pointing
            entry["listed"] = "all"
        entry["count"] = len(pointing)
        entry["returned"] = min(len(listed), limit)
        entry["items"] = [_summary(item, spec) for item in listed[:limit]]
        related[name] = entry

    return {
        "project": record,
        "built_from": "reverse index",
        "truncated": truncation(answer, projects_name, [record]),
        "degraded": answer.degraded(projects_name),
        "related": related,
    }


def _summary(item: dict[str, Any], spec: Collection) -> dict[str, Any]:
    """Enough of an item to recognise it and go read it.

    A dossier that inlined whole records would drown the answer it exists to
    make readable, and the database holds no page bodies anyway — the url is
    what the agent follows to read one, the version says which state it saw.
    """
    wanted = ["id", spec.title_field, "url", "version", spec.status_field]
    return {key: item[key] for key in wanted if key and key in item}


def _find_project(projects: list[dict[str, Any]], wanted: str, title: str) -> dict[str, Any]:
    """Find one project by id or by its title, the field of type title in the schema.

    An id is unique, so it wins outright. A title is not — nothing in the
    source enforces it — and answering with whichever record came first would
    quietly hand back a dossier for the wrong project.
    """
    for record in projects:
        if record.get("id") == wanted:
            return record

    named = [record for record in projects if record.get(title) == wanted]
    if not named:
        raise UnknownProject(wanted)
    if len(named) > 1:
        raise AmbiguousProject(wanted, [record["id"] for record in named])
    return named[0]
