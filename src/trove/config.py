"""What trove.toml says beyond the sync's own tables, and where it is found.

The engine knows nothing about manuscripts, authors or imprints. It knows about
collections, and this module is where a particular workspace is described: how a
collection's fields are read (`Collection`, built from a source's roles and its
schema) and what the server composes beyond single queries (`Scenarios`).
[sync], [hosts.*] and [[sources]] are `settings.py`'s.
"""

from __future__ import annotations

import inspect
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from trove import settings
from trove.errors import ConfigInvalid, ConfigNotFound, DossierNotConfigured


@dataclass(frozen=True)
class Collection:
    """One named set of items and how its fields are read."""

    name: str
    title_field: str = "Name"
    status_field: str | None = None
    closed_status: tuple[str, ...] = ()
    archived_rollup: str | None = None
    # Notion's own trash flag is `archived`, but a workspace usually keeps its
    # own archive checkbox as well, and that is the one people actually use.
    archived_fields: tuple[str, ...] = ("archived",)
    date_fields: Mapping[str, str] = field(default_factory=dict)
    relations: Mapping[str, str] = field(default_factory=dict)
    # Names that hold the values a path reached (join.py), as a list. Not in the
    # schema: a description made for one query, never read from trove.toml.
    joined: tuple[str, ...] = ()


@dataclass(frozen=True)
class Scenarios:
    """What the server composes beyond single queries: the briefing's sections
    ([briefing]) and how a dossier is made ([dossier])."""

    briefing_sections: tuple[Mapping[str, Any], ...] = ()
    today_token: str = "$today"
    # How many items a dossier lists before it stops and reports the rest as a
    # number.
    dossier_limit: int = 25
    # Which collection holds the projects. No default: a workspace names its own,
    # and without it the server offers no project_dossier.
    projects_collection: str | None = None

    def projects(self) -> str:
        """The collection that holds projects, or a refusal naming the key to set."""
        if self.projects_collection is None:
            raise DossierNotConfigured()
        return self.projects_collection


# The keys each scenario table takes; any other is refused by name, as in the
# sync's own tables: a typo must not turn a dossier or a section's part off.
_BRIEFING_KEYS = {"sections", "today_token"}
_DOSSIER_KEYS = {"limit", "projects_collection"}


def _section_keys() -> set[str]:
    """A section is a declared `query` or `aggregate`: its title and their
    arguments, without those the briefing supplies itself."""
    # Imported here: `selection` reads collections, which this module describes.
    from trove.selection import aggregated, queried

    taken = {*inspect.signature(queried).parameters, *inspect.signature(aggregated).parameters}
    return {"title"} | taken - {"answer", "calendar"}


def load_scenarios(path: Path) -> Scenarios:
    """Read [briefing] and [dossier], or say what is wrong with them in a sentence."""
    where = str(path)
    raw = settings.read_toml(path)
    briefing = settings.as_table(raw.get("briefing", {}), "[briefing]", where)
    dossier = settings.as_table(raw.get("dossier", {}), "[dossier]", where)
    settings.reject_unknown(briefing, _BRIEFING_KEYS, "[briefing]", where)
    settings.reject_unknown(dossier, _DOSSIER_KEYS, "[dossier]", where)
    limit = dossier.get("limit", Scenarios.dossier_limit)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ConfigInvalid(where, "[dossier] limit must be a whole number, 0 or more")
    projects = dossier.get("projects_collection")
    if projects is not None and (not isinstance(projects, str) or not projects):
        raise ConfigInvalid(where, "[dossier] projects_collection must be a collection name")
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
        dossier_limit=limit,
        projects_collection=projects,
    )


def find_config() -> Path:
    """Where trove.toml lives.

    TROVE_CONFIG, else the per-user location. The working directory is never
    read: a client started inside someone else's folder must not pick up the
    trove.toml found there.
    """
    from_env = os.environ.get("TROVE_CONFIG")
    if from_env:
        return Path(from_env).expanduser()

    candidate = Path.home() / ".config" / "trove" / "trove.toml"
    if candidate.is_file():
        return candidate
    raise ConfigNotFound([str(candidate)])
