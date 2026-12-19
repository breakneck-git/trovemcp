"""What the read tools take as input, and how they refuse what they cannot read.

Every id and value here is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from db_fixtures import SyncDb, settings_for

from trove.catalog import Catalog
from trove.config import Scenarios
from trove.errors import BadCondition
from trove.server import Tools

NOW_DT = datetime(2026, 10, 18, 8, 0, tzinfo=UTC)


def tools_for(sync_db: SyncDb, timezone: str | None = None) -> Tools:
    settings = settings_for(sync_db.path, timezone=timezone)
    return Tools(Catalog(settings, now=lambda: NOW_DT), Scenarios())


# -- writes: since ------------------------------------------------------------------


@pytest.mark.parametrize(("since", "timezone"), [
    ("0001-01-01", "Asia/Tokyo"),               # local midnight is before year 1 in UTC
    ("0001-01-01T00:00:00+05:00", None),
    ("9999-12-31T23:00-05:00", None),           # past year 9999 in UTC
])
def test_a_since_past_the_ends_of_the_calendar_is_refused(
    sync_db: SyncDb, since: str, timezone: str | None
) -> None:
    with pytest.raises(BadCondition, match="since"):
        tools_for(sync_db, timezone).writes(since=since)


def test_a_since_at_the_ends_of_the_calendar_in_utc_is_read(sync_db: SyncDb) -> None:
    tools = tools_for(sync_db)

    assert tools.writes(since="0001-01-01T00:00:00Z")["count"] == 0
    assert tools.writes(since="9999-12-31T23:59:59Z")["count"] == 0
