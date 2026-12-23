"""Rules that turn stored fields into meaning, on the roles the Catalog resolves
from the synthetic sync database.

Every id and value here is invented.
"""

from __future__ import annotations

from trove.catalog import Catalog
from trove.domain import date_of


def test_a_date_is_read_by_the_rule_the_config_gives_for_that_field(cat: Catalog) -> None:
    loans = cat.answer().collection("loans")

    assert date_of({"Due": {"start": "2026-10-20"}}, "Due", loans) == "2026-10-20"
    assert date_of({"Due": None}, "Due", loans) is None
    assert date_of({"created_time": "2026-10-01"}, "created_time", loans) == "2026-10-01"
