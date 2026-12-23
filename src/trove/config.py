"""What trove.toml says beyond the sync's own tables, and where it is found.

The engine knows nothing about manuscripts, authors or imprints. It knows about
collections, and this module is where a particular workspace is described: how a
collection's fields are read (`Collection`, built from a source's roles and its
schema) and what the server composes beyond single queries (`Scenarios`).
[sync], [hosts.*] and [[sources]] are `settings.py`'s.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from trove.errors import ConfigNotFound, DossierNotConfigured
from trove.settings import expanded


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
    # Names that hold the values a path reached (join.py), as a list, or the ids of a
    # relation not followed. Not in the schema: a description made for one query,
    # never read from trove.toml.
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


def find_config() -> Path:
    """Where trove.toml lives.

    TROVE_CONFIG, else the per-user location. The working directory is never
    read: a client started inside someone else's folder must not pick up the
    trove.toml found there.
    """
    from_env = os.environ.get("TROVE_CONFIG")
    if from_env:
        return expanded(from_env, "TROVE_CONFIG")

    candidate = expanded("~/.config/trove/trove.toml", "~/.config/trove/trove.toml")
    try:
        found = candidate.is_file()
    except PermissionError:
        found = True  # whoever reads it is told why it cannot
    if found:
        return candidate
    raise ConfigNotFound([str(candidate)])
