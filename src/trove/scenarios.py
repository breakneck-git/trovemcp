"""Whole answers, assembled from the smaller tools.

What goes into a briefing is a property of a workspace rather than of the
server, so the sections are declared in the config and composed here. The
answer reads one `Answer`: every collection it touches from one selection of
`sync_state`.
"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from trove import answers, settings
from trove.aggregate import BadAggregate
from trove.catalog import Answer
from trove.config import Scenarios
from trove.domain import Calendar
from trove.errors import (
    BadCondition,
    CollectionUnavailable,
    ConfigInvalid,
)
from trove.selection import aggregated, queried
from trove.write_base import (
    Refused,
)

# The keys [briefing] takes; any other is refused by name, as in the sync's own
# tables: a typo must not turn a part of a section off.
_BRIEFING_KEYS = {"sections", "today_token"}


def _section_keys() -> set[str]:
    """A section is a declared `query` or `aggregate`: its title and their
    arguments, without those the briefing supplies itself."""
    taken = {*inspect.signature(queried).parameters, *inspect.signature(aggregated).parameters}
    return {"title"} | taken - {"answer", "calendar"}


def load_scenarios(path: Path) -> Scenarios:
    """Read [briefing], or say what is wrong with it in a sentence."""
    where = str(path)
    raw = settings.read_toml(path)
    briefing = settings.as_table(raw.get("briefing", {}), "[briefing]", where)
    settings.reject_unknown(briefing, _BRIEFING_KEYS, "[briefing]", where)
    sections = briefing.get("sections", [])
    if not isinstance(sections, list) or not all(isinstance(s, Mapping) for s in sections):
        raise ConfigInvalid(
            where, "briefing sections are written as [[briefing.sections]], one table each"
        )
    section_keys = _section_keys()
    for index, section in enumerate(sections, start=1):
        label = f"[[briefing.sections]] #{index}"
        settings.reject_unknown(section, section_keys, label, where)
        # The briefing names each section and reads its collection: neither is optional.
        settings.text_value(section, "title", label, where)
        settings.text_value(section, "collection", label, where)
        fields = section.get("fields")
        if fields is not None and (
            not isinstance(fields, list) or not all(isinstance(f, str) for f in fields)
        ):
            raise ConfigInvalid(
                where, "a briefing section's fields are a list of field names"
            )
        for key in ("sort", "value_field"):
            if not isinstance(section.get(key, ""), str):
                raise ConfigInvalid(where, f"a briefing section's {key} is one field name")
        for key in ("limit", "offset"):
            number = section.get(key, 0)
            if isinstance(number, bool) or not isinstance(number, int):
                raise ConfigInvalid(where, f"a briefing section's {key} is a whole number")
        if not isinstance(section.get("where", {}), Mapping):
            raise ConfigInvalid(where, "a briefing section's where is a table of conditions")
        if not isinstance(section.get("include_empty", False), bool):
            raise ConfigInvalid(where, "a briefing section's include_empty is true or false")
    return Scenarios(
        briefing_sections=tuple(sections),
        today_token=briefing.get("today_token", Scenarios.today_token),
    )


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
    except (BadAggregate, BadCondition, CollectionUnavailable, Refused) as exc:
        return {"title": declared["title"], "collection": name, "broken": str(exc)}


def _answered(
    answer: Answer, declared: Any, name: str, where: dict[str, Any], calendar: Calendar
) -> dict[str, Any]:
    """A section as `aggregate` answers it, with a group_by, else as `query` does."""
    group_by = declared.get("group_by")
    state = declared.get("state", "any")
    section: dict[str, Any] = {"title": declared["title"]}
    if not group_by:
        # Read only by a grouped section: here they would be dropped without a word.
        for key in ("bucket", "metric", "value_field", "include_empty"):
            if key in declared:
                raise BadCondition(key, f"a section's {key} needs a group_by")
        found = queried(answer, name, where, fields=declared.get("fields"),
                        sort=declared.get("sort"), limit=declared.get("limit"),
                        order=declared.get("order", "asc"), offset=declared.get("offset", 0),
                        calendar=calendar, state=state)
        section.update(found.block)
        _note_joins(section, found.read)
        section["count"] = found.result.count
        section.update(answers.listed(found.result.items, declared.get("offset", 0),
                                      answers.ANSWER_CHARS_MAX, found.loaded))
        if found.left_out:
            section["fields_not_returned"] = found.left_out
        return section
    # A grouped section answers with its groups: what lists items would be dropped
    # without a word.
    for key in ("fields", "sort", "order", "limit", "offset"):
        if key in declared:
            raise BadCondition(key, f"a section with a group_by takes no {key}")
    grouped = aggregated(answer, name, where, group_by, calendar=calendar, state=state,
                         bucket=declared.get("bucket"), metric=declared.get("metric", "count"),
                         value_field=declared.get("value_field"),
                         include_empty=declared.get("include_empty", False))
    measured = grouped.result
    section.update(grouped.block)
    _note_joins(section, grouped.read)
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


def _note_joins(section: dict[str, Any], read: list[str]) -> None:
    """Name the collections a relation by name or a path read beyond the section's own,
    so the briefing's freshness counts them."""
    if read:
        section["joined_with"] = list(dict.fromkeys(read))


def _fill_today(where: Any, token: str, today: str) -> Any:
    """Replace the today placeholder wherever it appears in a condition."""
    if isinstance(where, dict):
        return {key: _fill_today(value, token, today) for key, value in where.items()}
    if isinstance(where, list):
        return [_fill_today(value, token, today) for value in where]
    return today if where == token else where
