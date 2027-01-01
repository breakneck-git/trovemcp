"""What the read tools take as input, and how they refuse what they cannot read.

Every id and value here is invented.
"""

from __future__ import annotations

from typing import Any

import pytest
from db_fixtures import NOW_DT, SyncDb, page_id, settings_for, spellings
from test_roles_from_schema import _excluded, tools_of, undeclared

from trove.catalog import Catalog
from trove.errors import BadCondition, NothingRegistered
from trove.server import WRITES_MAX, Tools
from trove.write_base import (
    Refused,
)


def tools_for(sync_db: SyncDb, timezone: str | None = None) -> Tools:
    settings = settings_for(sync_db.path, timezone=timezone)
    return Tools(Catalog(settings, now=lambda: NOW_DT))


# -- list_writes: since -------------------------------------------------------------


@pytest.mark.parametrize(("since", "timezone"), [
    ("0001-01-01", "Asia/Tokyo"),               # local midnight is before year 1 in UTC
    ("0001-01-01T00:00:00+05:00", None),
    ("9999-12-31T23:00-05:00", None),           # past year 9999 in UTC
])
def test_a_since_past_the_ends_of_the_calendar_is_refused(
    sync_db: SyncDb, since: str, timezone: str | None
) -> None:
    with pytest.raises(Refused, match="^invalid_value: since "):
        tools_for(sync_db, timezone).list_writes(since=since)


def test_a_since_at_the_ends_of_the_calendar_in_utc_is_read(sync_db: SyncDb) -> None:
    tools = tools_for(sync_db)

    assert tools.list_writes(since="0001-01-01T00:00:00Z")["count"] == 0
    assert tools.list_writes(since="9999-12-31T23:59:59Z")["count"] == 0


def _one_write(sync_db: SyncDb, created_at: str = "2026-10-18T07:00:00.000Z") -> None:
    sync_db.conn.execute(
        "INSERT INTO writes(created_at, op, target_kind, target_id, state) "
        "VALUES (?, 'update_page', 'page', ?, 'done')", (created_at, page_id(1)))
    sync_db.conn.commit()


@pytest.mark.parametrize(("since", "count"), [
    ("today", 1), ("today-7d", 1), ("today+1d", 0), ("start_of_week", 1),
    ("start_of_month", 1), ("start_of_quarter", 1),
])
def test_since_takes_the_day_words_where_takes(sync_db: SyncDb, since: str, count: int) -> None:
    """Today is 2026-10-18 in UTC; the one write was made at 07:00 of it."""
    _one_write(sync_db)

    assert tools_for(sync_db).list_writes(since=since)["count"] == count


@pytest.mark.parametrize("since", ["today-99999999d", "yesterday", "", 7, "2026-W42"])
def test_a_since_that_is_no_day_is_refused_naming_since(sync_db: SyncDb, since: Any) -> None:
    with pytest.raises(Refused, match="^invalid_value: since "):
        tools_for(sync_db).list_writes(since=since)


# -- an argument that is no condition is not called one -------------------------------


@pytest.mark.parametrize(("call", "said"), [
    (lambda tools: tools.query("loans", order="up"), "order is asc or desc, not 'up'"),
    (lambda tools: tools.query("loans", offset=-1), "offset is 0 or more, not -1"),
    (lambda tools: tools.aggregate("loans", []), "group_by needs at least one field"),
    (lambda tools: tools.aggregate("loans", ["Name", "Name"]), "group_by names Name twice"),
], ids=["order", "offset", "group_by empty", "group_by twice"])
def test_an_argument_out_of_its_values_is_refused_by_its_own_name(
    sync_db: SyncDb, call: Any, said: str
) -> None:
    with pytest.raises(Refused) as refused:
        call(tools_for(sync_db))
    assert str(refused.value) == f"invalid_value: {said}"


@pytest.mark.parametrize(("path", "said", "lacks"), [
    ("Member.Nope", "Nope in members: no such field", "members"),
    ("Nope.Name", "Nope in loans: no such field", "loans"),
    ("Name.Nope", "Name is not a relation of loans", None),
    ("Member..Name", "a path is field names joined by dots", None),
    ("Member.Name", "Member in loans points at a database Trove does not sync", None),
], ids=["end", "middle", "no relation", "empty name", "not synced"])
def test_a_path_that_cannot_be_followed_is_refused_by_the_argument_it_was_given_in(
    sync_db: SyncDb, path: str, said: str, lacks: str | None
) -> None:
    settings = settings_for(sync_db.path)
    if "does not sync" in said:
        settings = _excluded(sync_db, undeclared(settings), "members")
    tools = tools_of(settings)
    for named, call in {
        "condition on": lambda: tools.query("loans", {path: 1}),
        "sort by": lambda: tools.query("loans", sort=path),
        "fields:": lambda: tools.query("loans", fields=["Name", path]),
        "group_by": lambda: tools.aggregate("loans", path),
        "value_field": lambda: tools.aggregate("loans", "Name", metric="sum", value_field=path),
    }.items():
        with pytest.raises(BadCondition) as refused:
            call()
        assert str(refused.value).startswith(f"{named} '{path}': {said}")
        # What the copy may have to read the schema of anew for (`checked`), as before.
        assert refused.value.lacks == lacks


# -- limit: one refusal in every tool -----------------------------------------------


@pytest.mark.parametrize("limit", [0, 101, -1, True, "5", 2.0])
def test_a_limit_of_writes_out_of_its_range_is_refused_as_the_other_tools_refuse(
    sync_db: SyncDb, limit: Any
) -> None:
    with pytest.raises(Refused) as caught:
        tools_for(sync_db).list_writes(limit=limit)

    assert caught.value.code == "invalid_value"
    assert caught.value.message == f"limit is from 1 to {WRITES_MAX}, not {limit!r}"


def test_query_and_writes_word_a_limit_alike(sync_db: SyncDb) -> None:
    tools = tools_for(sync_db)
    with pytest.raises(Refused) as by_query:
        tools.query("loans", limit=-1)
    with pytest.raises(Refused) as by_writes:
        tools.list_writes(limit=-1)

    assert by_query.value.message == "limit is from 0 to 1000, not -1"
    assert by_writes.value.message == f"limit is from 1 to {WRITES_MAX}, not -1"


# -- one reading of an id -----------------------------------------------------------


@pytest.mark.parametrize("spelled", spellings(page_id(1)))
def test_the_writes_to_a_page_are_found_by_its_id_however_spelled(
    sync_db: SyncDb, spelled: str
) -> None:
    sync_db.conn.execute(
        "INSERT INTO writes(created_at, op, target_kind, target_id, state) "
        "VALUES ('2026-10-18T07:00:00.000Z', 'update_page', 'page', ?, 'done')",
        (page_id(1),))
    sync_db.conn.commit()

    assert tools_for(sync_db).list_writes(page_id=spelled)["count"] == 1


def test_the_writes_to_a_page_are_read_by_the_index_of_targets(sync_db: SyncDb) -> None:
    catalog = Catalog(settings_for(sync_db.path), now=lambda: NOW_DT)
    tools = Tools(catalog)
    tools.list_writes()
    asked: list[str] = []
    catalog._connection().set_trace_callback(asked.append)

    tools.list_writes(page_id=page_id(1).replace("-", "").upper())

    (sql,) = [each for each in asked if "FROM writes" in each]
    plan = [row[-1] for row in sync_db.conn.execute("EXPLAIN QUERY PLAN " + sql)]
    assert any("USING INDEX writes_by_target" in step for step in plan), plan


# -- aggregate: a metric of numbers over what is no number ---------------------------


@pytest.mark.parametrize("metric", ["sum", "min", "max", "avg", "median"])
@pytest.mark.parametrize("field", ["Name", "Due"])   # a title, a date
def test_a_metric_of_numbers_over_text_or_dates_is_refused_alike(
    sync_db: SyncDb, metric: str, field: str
) -> None:
    """sum of text was 0, min and max of a date null, where avg and median refuse."""
    sync_db.put("loans", 13, Name="Prune", Status="Open", Due="2026-10-20", Fee=2)

    with pytest.raises(BadCondition, match=f"'{field}'.*{metric} needs a number"):
        tools_for(sync_db).aggregate("loans", "Status", metric=metric, value_field=field)


@pytest.mark.parametrize(("metric", "value"), [("sum", 5), ("min", 2), ("max", 3)])
def test_a_metric_of_numbers_over_numbers_is_answered(
    sync_db: SyncDb, metric: str, value: int
) -> None:
    sync_db.put("loans", 13, Name="Prune", Status="Late", Fee=2)
    sync_db.put("loans", 14, Name="Plum", Status="Late", Fee=3)

    groups = tools_for(sync_db).aggregate("loans", "Status", metric=metric,
                                          value_field="Fee")["groups"]
    assert {g["key"]: g["value"] for g in groups}["Late"] == value


# -- query: null is no value, on text as on any field --------------------------------


def _ids(answer: dict) -> set[str]:
    return {item["id"] for item in answer["items"]}


# A value of each kind, and that kind empty: a title, a status, a number, a date, a relation.
_FULL: dict[str, Any] = {"Name": "Plum", "Status": "Open", "Fee": 2, "Due": "2026-10-20",
                         "Member": [page_id(1)]}
_EMPTY: dict[str, Any] = {"Name": "", "Status": None, "Fee": None, "Due": None, "Member": []}


@pytest.mark.parametrize("field", list(_FULL))
def test_null_finds_the_items_with_no_value_and_not_null_the_rest(
    sync_db: SyncDb, field: str
) -> None:
    sync_db.put("loans", 13, **_FULL)
    sync_db.put("loans", 14, **{**_FULL, field: _EMPTY[field]})
    tools = tools_for(sync_db)
    every = _ids(tools.query("loans"))

    for null in ({field: None}, {field: {"eq": None}}):
        assert page_id(14) in _ids(tools.query("loans", where=null))
        assert page_id(13) not in _ids(tools.query("loans", where=null))
    found = _ids(tools.query("loans", where={field: {"not": None}}))
    assert page_id(13) in found and page_id(14) not in found
    assert found | _ids(tools.query("loans", where={field: None})) == every


# -- none of the collections registered yet ------------------------------------------


def test_a_database_the_sync_has_registered_nothing_in_is_refused_saying_so(
    sync_db: SyncDb
) -> None:
    """The config names collections, the sync has not registered one yet: not one of
    them "cannot be read", none is there."""
    sync_db.conn.execute("DELETE FROM sync_state")
    sync_db.conn.commit()
    tools = tools_for(sync_db)

    for call in (tools.inspect_sync, tools.describe, tools.list_writes):
        with pytest.raises(NothingRegistered, match="has not registered any") as refused:
            call()
        assert "cannot be read" not in str(refused.value)


def test_the_pages_alone_registered_answer(sync_db: SyncDb) -> None:
    """The pages outside databases are registered, no database yet: the tools answer,
    each database named in its own block."""
    sync_db.conn.execute("DELETE FROM sync_state WHERE collection != 'pages'")
    sync_db.conn.commit()
    tools = tools_for(sync_db)

    assert "no sync_state row" in tools.inspect_sync()["sync_state"]["loans"]["broken"]
    assert tools.list_writes()["count"] == 0


@pytest.mark.parametrize("text", [
    "{" + page_id(1), page_id(1) + "}", "{" + page_id(1) + "f", "urn:uuid:{" + page_id(1),
    "Example",
])
def test_the_writes_of_what_is_no_page_id_are_refused(sync_db: SyncDb, text: str) -> None:
    """A lone brace makes no id; a page that is no id once answered with no rows."""
    with pytest.raises(Refused, match="^invalid_value: .*is not a page id"):
        tools_for(sync_db).list_writes(page_id=text)
