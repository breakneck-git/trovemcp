"""What trove.toml says beyond the sync's own tables, and where it is found.

The engine knows nothing about manuscripts, authors or imprints. It knows about
collections, and this module is where a particular workspace is described: how a
collection's fields are read (`Collection`, built from a source's roles and its
schema) and what the server composes beyond single queries (`Scenarios`).
[sync], [hosts.*] and [[sources]] are `settings.py`'s.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from trove.errors import ConfigInvalid, ConfigNotFound, DossierNotConfigured


@dataclass(frozen=True)
class Collection:
    """One named set of items and how its fields are read."""

    name: str
    title_field: str = "Name"
    coverage: str = "full"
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
    # and a dossier without it is refused in words.
    projects_collection: str | None = None

    def projects(self) -> str:
        """The collection that holds projects, or a refusal naming the key to set."""
        if self.projects_collection is None:
            raise DossierNotConfigured()
        return self.projects_collection


def load_scenarios(path: Path) -> Scenarios:
    """Read [briefing] and [dossier], or say what is wrong with them in a sentence."""
    try:
        raw = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigInvalid(str(path), str(exc)) from None
    except OSError as exc:
        raise ConfigInvalid(str(path), exc.strerror or str(exc)) from None
    briefing = raw.get("briefing", {})
    dossier = raw.get("dossier", {})
    if not isinstance(briefing, Mapping) or not isinstance(dossier, Mapping):
        raise ConfigInvalid(str(path), "[briefing] and [dossier] must be tables")
    limit = dossier.get("limit", 25)
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ConfigInvalid(str(path), "[dossier] limit must be a whole number, 0 or more")
    projects = dossier.get("projects_collection")
    if projects is not None and (not isinstance(projects, str) or not projects):
        raise ConfigInvalid(str(path), "[dossier] projects_collection must be a collection name")
    sections = briefing.get("sections", [])
    if not isinstance(sections, list) or not all(isinstance(s, Mapping) for s in sections):
        raise ConfigInvalid(
            str(path), "briefing sections are written as [[briefing.sections]], one table each"
        )
    for section in sections:
        fields = section.get("fields")
        if fields is not None and (
            not isinstance(fields, list) or not all(isinstance(f, str) for f in fields)
        ):
            raise ConfigInvalid(
                str(path), "a briefing section's fields are a list of field names"
            )
        sort = section.get("sort")
        if sort is not None and not isinstance(sort, str):
            raise ConfigInvalid(str(path), "a briefing section's sort is one field name")
    return Scenarios(
        briefing_sections=tuple(sections),
        today_token=briefing.get("today_token", "$today"),
        dossier_limit=limit,
        projects_collection=projects,
    )


def find_config() -> Path:
    """Where trove.toml lives.

    Explicit beats implicit: an environment variable wins over the working
    directory, which wins over the per-user location.
    """
    from_env = os.environ.get("TROVE_CONFIG")
    if from_env:
        return Path(from_env).expanduser()

    candidates = [
        Path.cwd() / "trove.toml",
        Path.home() / ".config" / "trove" / "trove.toml",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise ConfigNotFound([str(c) for c in candidates])
