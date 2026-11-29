"""Rules that turn stored fields into meaning, on the roles the Catalog resolves
from the synthetic sync database.

Every id and value here is invented.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime

import pytest
from db_fixtures import SyncDb, page_id, settings_for

from trove.catalog import Catalog
from trove.config import Collection
from trove.domain import date_of, is_closed, select_state
from trove.errors import BadCondition

NOW_DT = datetime(2026, 10, 18, 8, 0, tzinfo=UTC)


@pytest.fixture
def cat(sync_db: SyncDb) -> Catalog:
    return Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)


@pytest.fixture
def loans(cat: Catalog) -> Collection:
    """loans as resolved, with the archived-parent rollup."""
    return dataclasses.replace(cat.answer().collection("loans"), archived_rollup="Member left")


def test_an_empty_archive_rollup_means_no_member_not_a_closed_loan(loans: Collection) -> None:
    assert is_closed({"Status": "Open", "Member left": []}, loans) is False
    assert is_closed({"Status": "Open", "Member left": [False]}, loans) is False


def test_a_loan_of_an_archived_member_is_closed_whatever_its_status(loans: Collection) -> None:
    assert is_closed({"Status": "Open", "Member left": [True]}, loans) is True


def test_the_rollup_closes_an_item_the_status_calls_open(loans: Collection) -> None:
    assert is_closed({"Status": "Open", "Member left": [False, True]}, loans) is True


def test_a_closed_status_closes_the_loan(loans: Collection) -> None:
    assert is_closed({"Status": "Done", "Member left": [False]}, loans) is True


def test_an_unknown_status_is_treated_as_open(loans: Collection) -> None:
    assert is_closed({"Status": "Marinating", "Member left": [False]}, loans) is False


def test_state_selects_the_live_work(cat: Catalog) -> None:
    answer = cat.answer()
    items, spec = answer.load("loans").items, answer.collection("loans")

    assert [i["id"] for i in select_state(items, spec, "active")] == [page_id(11)]
    assert [i["id"] for i in select_state(items, spec, "closed")] == [page_id(12)]
    assert len(select_state(items, spec, "any")) == 2


def test_the_workspaces_own_archive_marker_closes_an_item(cat: Catalog) -> None:
    answer = cat.answer()
    members = answer.collection("members")

    assert is_closed({"Status": "Active", "Left": True}, members) is True
    assert is_closed({"Status": "Active", "Left": False}, members) is False
    # Amos is archived in the database.
    assert [i["Name"] for i in select_state(answer.load("members").items, members, "active")] == [
        "Greta"
    ]


def test_a_date_is_read_by_the_rule_the_config_gives_for_that_field(cat: Catalog) -> None:
    loans = cat.answer().collection("loans")

    assert date_of({"Due": {"start": "2026-10-20"}}, "Due", loans) == "2026-10-20"
    assert date_of({"Due": None}, "Due", loans) is None
    assert date_of({"created_time": "2026-10-01"}, "created_time", loans) == "2026-10-01"


def test_unknown_state_is_bad_condition(cat: Catalog) -> None:
    answer = cat.answer()

    with pytest.raises(BadCondition) as raised:
        select_state(answer.load("loans").items, answer.collection("loans"), "archived")

    assert "'state'" in str(raised.value)
    assert "active, closed, any" in str(raised.value)
