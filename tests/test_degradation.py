"""Schema changes degrade the field, not the server.

One synthetic schema before and after for each row of the table. A role of
trove.toml on a field that is gone or of another type is switched off and the
answer lists it in `degraded`; only the collection that is hit refuses.

Every id and value here is invented.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from typing import Any

import pytest
from db_fixtures import NOW_DT, SyncDb, page_id, schema, settings_for

from trove.catalog import Catalog
from trove.errors import BadCondition, CollectionUnavailable
from trove.query import run_query
from trove.schema_map import SchemaMap
from trove.sync import write

LATER = "2026-10-18T08:05:00.000Z"

# Fee as a text, the way a page carries it after the column became rich_text.
TEXT_THREE = {"id": "p005", "type": "rich_text", "rich_text": [
    {"type": "text", "text": {"content": "3", "link": None}, "annotations": {},
     "plain_text": "3"}]}

NO_DATE = "dates: field deleted (the field is not read as a date)"
NO_RELATION = "relations: field deleted (the relation is not followed)"


def edit_schema(sync: SyncDb, collection: str, edit: Callable[[dict[str, Any]], object]) -> None:
    """The collection's schema as the API would send it after `edit` of its
    properties, stored the way the sync stores a changed one."""
    changed = schema(collection)
    edit(changed["properties"])
    assert write.store_schema(sync.conn, sync.sources[collection], changed, LATER)


def retype(props: dict[str, Any], name: str, kind: str) -> None:
    pid = props[name]["id"]
    props[name] = {"id": pid, "name": name, "type": kind, kind: {}}


def by_id(items: list[dict]) -> dict[str, dict]:
    return {item["id"]: item for item in items}


# --- one test per row of the table --------------------------------------------


def test_renamed_column_hint(cat: Catalog, sync: SyncDb) -> None:
    cat.answer().load("loans")

    def rename(props: dict[str, Any]) -> None:
        props["Score"] = {**props.pop("Fee"), "name": "Score"}
        props["Return by"] = {**props.pop("Due"), "name": "Return by"}

    edit_schema(sync, "loans", rename)
    answer = cat.answer()
    loan = by_id(answer.load("loans").items)[page_id(11)]
    assert loan["Score"] == 3
    assert "Fee" not in loan
    # The role is an id: it follows the new name and is not degraded.
    assert answer.collection("loans").date_fields["Return by"] == "start"
    assert answer.degraded("loans") == []

    with pytest.raises(BadCondition) as caught:
        cat.check_condition("loans", {"Name": "x", "Fee": 3})
    assert "renamed: Fee → Score" in str(caught.value)
    assert "'Fee'" in str(caught.value)
    cat.check_condition("loans", {"Score": 3, "Name": "x", "id": page_id(11), "archived": False})

    old = schema("loans")
    new = {**old, "properties": dict(old["properties"])}
    new["properties"]["Score"] = {**new["properties"].pop("Fee"), "name": "Score"}
    sm = SchemaMap.from_json(json.dumps(new), json.dumps(old))
    assert sm.renamed("Fee") == "Score"
    assert sm.renamed("Name") is None  # still there under the same name
    assert sm.renamed("Never") is None


def test_deleted_column_dropped_and_role_off(cat: Catalog, sync: SyncDb) -> None:
    cat.answer().load("members")
    edit_schema(sync, "members", lambda p: (p.pop("Left"), p.pop("Loans")))
    edit_schema(sync, "loans", lambda p: (p.pop("Member"), p.pop("Due")))
    answer = cat.answer()

    member = by_id(answer.load("members").items)[page_id(2)]
    # The key is still in props_json; the answer carries the current schema only.
    assert "Left" not in member
    assert "Loans" not in member
    assert member["Name"] == "Amos"
    assert dict(answer.collection("members").relations) == {}
    # Left has no role: gone from the schema, it is gone from the answer alone.
    assert answer.degraded("members") == [NO_RELATION]

    loans = answer.collection("loans")
    assert dict(loans.relations) == {}
    assert dict(loans.date_fields) == {"created_time": "", "last_edited_time": ""}
    assert answer.degraded("loans") == [NO_DATE, NO_RELATION]

    with pytest.raises(BadCondition) as caught:
        cat.check_condition("members", {"Left": True})
    assert "no such field in the schema" in str(caught.value)
    # Collections the change did not touch answer as before.
    assert answer.degraded("notices") == []
    assert answer.degraded("checkins") == []
    assert answer.load("notices").items


def test_type_changed_counts_mismatch(cat: Catalog, sync: SyncDb) -> None:
    before = cat.answer().load("loans")
    assert before.type_mismatch == 0
    assert run_query(before.items, {"Fee": 3}).count == 1

    def change(props: dict[str, Any]) -> None:
        retype(props, "Fee", "rich_text")
        retype(props, "Status", "checkbox")
        retype(props, "Due", "number")

    edit_schema(sync, "loans", change)
    answer = cat.answer()
    loaded = answer.load("loans")
    # Two pages, three values each of another type than the schema now says.
    assert loaded.type_mismatch == 6
    items = by_id(loaded.items)
    # The value stays as the page has it, by its own type.
    assert items[page_id(11)]["Fee"] == 3
    assert items[page_id(11)]["Status"] == "Open"
    assert items[page_id(11)]["Name"] == "Drill"
    # Such a row does not satisfy a condition on the field.
    assert run_query(loaded.comparable({"Fee": 3}), {"Fee": 3}).count == 0
    # The role waiting for a date is off; the answer says so and counts.
    assert "Due" not in answer.collection("loans").date_fields
    assert answer.degraded("loans") == [
        "dates: type changed (the field is not read as a date)",
        "values of another type: 6 (until the collection is read again)",
    ]

    # The sync rereads the pages: the values come in the new type, the count falls.
    sync.put("loans", 11, Name="Drill", Member=[page_id(1)], raw={"p005": TEXT_THREE})
    sync.put("loans", 12, Name="Bench saw", Member=[page_id(1)], raw={"p005": TEXT_THREE})
    again = cat.answer().load("loans")
    assert again.type_mismatch == 4  # still a status and a date in the pages
    assert by_id(again.items)[page_id(11)]["Fee"] == "3"
    assert run_query(again.items, {"Fee": "3"}).count == 2


def test_foreign_value_kept_but_not_compared(cat: Catalog, sync: SyncDb) -> None:
    cat.answer().load("loans")
    edit_schema(sync, "loans", lambda p: retype(p, "Fee", "rich_text"))
    # Page 12 is reread in the new type, page 11 is not yet.
    sync.put("loans", 12, Name="Bench saw", Status="Done", Member=[page_id(1)],
             raw={"p005": TEXT_THREE})
    loaded = cat.answer().load("loans")
    assert loaded.type_mismatch == 1
    items = by_id(loaded.items)
    assert items[page_id(11)]["Fee"] == 3  # whole, by its own type
    assert items[page_id(12)]["Fee"] == "3"
    where = {"Fee": {"not": "9"}}
    assert run_query(loaded.items, where).count == len(loaded.items)  # a plain comparison takes it
    assert page_id(11) not in {item["id"] for item in loaded.comparable(where)}
    # Neither does a condition that keeps a row with no value: this one has a value.
    leaves: list[dict[str, Any]] = [{"Fee": {"not_in": ["9"]}}, {"Fee": {"not": "9"}}]
    for leave in leaves:
        kept = run_query(loaded.comparable(leave), leave)
        assert [item["id"] for item in kept.items] == [page_id(12)]
    # A condition on another field keeps the row.
    named = {"Name": "Drill"}
    assert run_query(loaded.comparable(named), named).count == 1


def add_sparkle(sync: SyncDb) -> None:
    """A column of a type nobody reads, carried by pages 13 and 14."""
    edit_schema(sync, "loans", lambda p: p.update(
        {"Sparkle": {"id": "tspk", "name": "Sparkle", "type": "sparkle", "sparkle": {}}}))
    for n in (13, 14):
        sync.put("loans", n, Name=f"New {n}", Member=[page_id(1)],
                 raw={"tspk": {"id": "tspk", "type": "sparkle", "sparkle": "x"}})


def test_unknown_type_degrades_only_its_field(cat: Catalog, sync: SyncDb) -> None:
    add_sparkle(sync)
    answer = cat.answer()
    items = by_id(answer.load("loans").items)
    assert len(items) == 4  # the collection is not refused
    assert "Sparkle" not in items[page_id(13)]
    assert items[page_id(13)]["Name"] == "New 13"
    assert items[page_id(11)]["Fee"] == 3
    # Said once for the field, however many pages carry it.
    assert answer.degraded("loans") == ["Sparkle: type sparkle is not supported"]
    assert answer.degraded("members") == []


def test_condition_on_unsupported_field_refused(cat: Catalog, sync: SyncDb) -> None:
    add_sparkle(sync)
    # The field is in the schema but not in the items: every row would look empty.
    for where in ({"Sparkle": {"exists": False}}, {"Sparkle": None}, {"Sparkle": "x"}):
        with pytest.raises(BadCondition) as caught:
            cat.check_condition("loans", where)
        assert "type sparkle is not supported" in str(caught.value)
    cat.check_condition("loans", {"Name": "New 13"})  # the other fields are fine


def test_new_column_appears(cat: Catalog, sync: SyncDb) -> None:
    cat.answer().load("loans")
    with pytest.raises(BadCondition):
        cat.check_condition("loans", {"Priority": 7})

    edit_schema(
        sync, "loans",
        lambda p: p.update({"Priority": {"id": "tnew", "name": "Priority", "type": "number",
                                         "number": {}}}),
    )
    sync.put("loans", 13, Name="New", Member=[page_id(1)],
             raw={"tnew": {"id": "tnew", "type": "number", "number": 7}})
    answer = cat.answer()
    items = by_id(answer.load("loans").items)
    assert items[page_id(13)]["Priority"] == 7
    assert "Priority" not in items[page_id(11)]  # not read into it yet
    assert items[page_id(11)]["Fee"] == 3
    cat.check_condition("loans", {"Priority": 7})
    assert answer.degraded("loans") == []


def test_window_field_gone_degrades_entries(cat: Catalog, sync: SyncDb) -> None:
    cat.answer().load("checkins")
    edit_schema(sync, "checkins", lambda p: p.pop("Start"))
    answer = cat.answer()
    assert answer.load("checkins").items  # the collection does not fall
    assert answer.degraded("checkins") == [
        "dates: field deleted (the field is not read as a date)",
        "window: field Start deleted",
    ]
    assert answer.degraded("loans") == []

    # The sync stops the window and says why; the line is not listed twice.
    sync.full("checkins", LATER, "window field deleted")
    answer = cat.answer()
    assert answer.freshness(["checkins"]).full_error is not None
    assert answer.degraded("checkins").count("window: field Start deleted") == 1

    # The field is back under another type.
    edit_schema(sync, "checkins", lambda p: retype(p, "Start", "rich_text"))
    sync.full("checkins", LATER, "window field: type changed")
    degraded = cat.answer().degraded("checkins")
    assert "window: type changed" in degraded
    assert not any(line.startswith("window: field") for line in degraded)

    # Back as a date, but the window stands still until the next full pass.
    edit_schema(sync, "checkins", lambda p: p.update(
        {"Start": {"id": "p015", "name": "Start", "type": "date", "date": {}}}))
    answer = cat.answer()
    assert answer.degraded("checkins") == ["window: type changed"]
    sync.full("checkins", "2026-10-18T08:20:00.000Z")
    assert cat.answer().degraded("checkins") == []


def test_source_unavailable_isolated(cat: Catalog, sync: SyncDb) -> None:
    gone = "Notion answered 404 (object_not_found)"
    sync.fail("members", LATER, gone, http=404)
    sync.full("members", LATER, gone)
    answer = cat.answer()
    with pytest.raises(CollectionUnavailable) as caught:
        answer.load("members")
    assert caught.value.name == "members"
    assert gone in caught.value.reason
    with pytest.raises(CollectionUnavailable):
        answer.titles("members", [page_id(1)])
    # The others work, and the status still sees the collection's own stamps.
    assert answer.load("loans").items
    error = answer.freshness(["members"]).attempt_error
    assert error is not None and gone in error
    assert f"the last sync attempt failed: members: {gone}" in str(
        answer.freshness(["members"]).warning)
    assert any(line.startswith("members: ") and "404" in line for line in cat.problems())

    # A 403 says nothing of the data source being there: its rows are served, stale.
    sync.fail("members", "2026-10-18T08:06:00.000Z", "Notion answered 403 (restricted_resource)",
              http=403)
    answer = cat.answer()
    assert answer.load("members").items
    refused = answer.freshness(["members"])
    assert refused.stale
    assert refused.warning is not None and refused.warning.startswith(
        "Notion refused the data source (403 restricted_resource) at 2026-10-18T08:06:00.000Z; "
        "rows as of ")
    # Gone again; an outage after it says nothing of the data source: the refusal stands.
    sync.fail("members", "2026-10-18T08:06:30.000Z", gone, http=404)
    with pytest.raises(CollectionUnavailable):
        cat.answer().load("members")
    sync.fail("members", "2026-10-18T08:07:00.000Z", "Notion is unavailable: HTTP 503")
    with pytest.raises(CollectionUnavailable):
        cat.answer().load("members")

    # The data source is shared again: its answer clears the mark.
    sync.succeed("members", "2026-10-18T08:09:00.000Z")
    assert cat.answer().load("members").items


@pytest.mark.parametrize(
    "error",
    ["Notion is unavailable: HTTP 503", "Notion is rate limiting; it asked to wait 30 s"],
)
def test_outage_serves_the_rows_as_stale(cat: Catalog, sync: SyncDb, error: str) -> None:
    sync.fail("members", LATER, error)
    answer = cat.answer()
    assert answer.load("members").items
    assert answer.freshness(["members"]).stale


def test_source_gone_is_the_status_not_the_text(cat: Catalog, sync: SyncDb) -> None:
    # A 404 of another request reads the same: the text alone is no sign.
    sync.fail("members", LATER, "Notion answered 404 (object_not_found)")
    assert cat.answer().load("members").items

    # Mid-pass the attempt's error is cleared and the status stands: still a
    # refusal, and it says why.
    sync.fail("members", "2026-10-18T08:06:00.000Z", None, http=404)
    with pytest.raises(CollectionUnavailable) as caught:
        cat.answer().load("members")
    assert "404" in caught.value.reason
    assert any(line.startswith("members: ") and "404" in line for line in cat.problems())


def test_unparseable_schema_isolated(cat: Catalog, sync: SyncDb) -> None:
    def set_schema(collection: str, text: str, column: str = "schema_json") -> None:
        sync.conn.execute("BEGIN IMMEDIATE")
        sync.conn.execute(
            f"UPDATE data_sources SET {column} = ? WHERE collection = ?", (text, collection)
        )
        sync.conn.execute(
            "UPDATE sync_state SET data_rev = data_rev + 1 WHERE collection = ?", (collection,)
        )
        sync.conn.execute("COMMIT")

    set_schema("branches", "{")
    set_schema("notices", json.dumps({"properties": {
        "Title": {"id": "p010", "name": "Title", "type": "rich_text"}}}))  # no title property
    answer = cat.answer()
    for name in ("branches", "notices"):
        for call in (
            lambda n=name: answer.load(n),
            lambda n=name: answer.collection(n),
            lambda n=name: answer.degraded(n),
            lambda n=name: cat.check_condition(n, {"Name": 1}),
        ):
            with pytest.raises(CollectionUnavailable) as caught:
                call()
            assert caught.value.name == name
    assert answer.load("loans").items
    assert answer.load("members").items
    lines = cat.problems()
    assert any(line.startswith("branches: ") for line in lines)
    assert any(line.startswith("notices: ") for line in lines)

    # The schema before the last change only feeds the rename hint: unreadable,
    # it costs the hint, not the collection.
    edit_schema(sync, "loans", lambda p: p.pop("Fee"))
    set_schema("loans", "not json", column="schema_prev_json")
    assert cat.answer().load("loans").items
    with pytest.raises(BadCondition) as unhinted:
        cat.check_condition("loans", {"Fee": 3})
    assert "no such field in the schema" in str(unhinted.value)


def test_role_without_field_at_start(sync: SyncDb) -> None:
    settings = settings_for(sync.path)

    def broken(source):
        if source.name == "loans":
            return dataclasses.replace(
                source, relations={"p003": "members", "zzzz": "members"},
                date_fields={"p004": "start", "qqqq": "start"}
            )
        if source.name == "members":
            return dataclasses.replace(source, relations={"p009": "loans", "yyyy": "loans"})
        return source

    settings = dataclasses.replace(settings, sources=tuple(broken(s) for s in settings.sources))
    cat = Catalog(settings, now=lambda: NOW_DT)  # not a start-up error

    answer = cat.answer()
    assert len(answer.load("loans").items) == 2
    loans = answer.collection("loans")
    assert dict(loans.relations) == {"Member": "members"}
    assert dict(loans.date_fields) == {
        "Due": "start", "created_time": "", "last_edited_time": ""}
    assert answer.degraded("loans") == [NO_DATE, NO_RELATION]
    assert dict(answer.collection("members").relations) == {"Loans": "loans"}
    assert answer.degraded("members") == [NO_RELATION]
    # The status tool lists them from the first second.
    assert cat.problems() == [
        f"loans: {NO_DATE}", f"loans: {NO_RELATION}", f"members: {NO_RELATION}"
    ]


# --- the journal of former names ------------------------------------------------
# `schema_prev_json` keeps the names properties had, not the schema before the
# last change: a select gains options whenever a page is written with a new value,
# and each of those changes the properties.

POINTS = {"id": "p005", "name": "Fee", "type": "number"}


def edit_stored(sync: SyncDb, collection: str, edit: Callable[[dict[str, Any]], object]) -> None:
    """Like `edit_schema`, but on the schema stored now, so edits add up."""
    changed = write.stored_schema(sync.conn, sync.sources[collection])
    edit(changed["properties"])
    assert write.store_schema(sync.conn, sync.sources[collection], changed, LATER)


def rename(old: str, new: str) -> Callable[[dict[str, Any]], None]:
    def edit(props: dict[str, Any]) -> None:
        props[new] = {**props.pop(old), "name": new}
    return edit


def new_option(name: str) -> Callable[[dict[str, Any]], None]:
    """A new option of a select or status, the way a page with a new value adds one."""
    def edit(props: dict[str, Any]) -> None:
        prop = props[name]
        options = prop[prop["type"]].setdefault("options", [])
        options.append({"id": f"o{len(options)}", "name": f"Option {len(options)}"})
    return edit


def journal(sync: SyncDb, collection: str) -> dict[str, Any]:
    (text,) = sync.conn.execute(
        "SELECT schema_prev_json FROM data_sources WHERE collection = ?", (collection,)
    ).fetchone()
    return json.loads(text)["properties"] if text else {}


def set_journal(sync: SyncDb, collection: str, text: str) -> None:
    sync.conn.execute(
        "UPDATE data_sources SET schema_prev_json = ? WHERE collection = ?", (text, collection)
    )


def test_rename_hint_outlives_a_new_option(cat: Catalog, sync: SyncDb) -> None:
    edit_stored(sync, "loans", rename("Fee", "Score"))
    edit_stored(sync, "loans", new_option("Status"))

    with pytest.raises(BadCondition, match="renamed: Fee → Score"):
        cat.check_condition("loans", {"Fee": 3})


def test_rename_chain_points_every_old_name_to_the_last(cat: Catalog, sync: SyncDb) -> None:
    edit_stored(sync, "loans", rename("Fee", "Score"))
    edit_stored(sync, "loans", rename("Score", "Total"))

    for old in ("Fee", "Score"):
        with pytest.raises(BadCondition, match=f"renamed: {old} → Total"):
            cat.check_condition("loans", {old: 3})


def test_gone_window_field_keeps_its_name_after_a_new_option(cat: Catalog, sync: SyncDb) -> None:
    edit_stored(sync, "checkins", lambda p: p.update(
        {"Kind": {"id": "lknd", "name": "Kind", "type": "select", "select": {}}}))
    edit_stored(sync, "checkins", lambda p: p.pop("Start"))
    edit_stored(sync, "checkins", new_option("Kind"))

    assert "window: field Start deleted" in cat.answer().degraded("checkins")


def test_gone_window_field_is_named_by_its_last_name(cat: Catalog, sync: SyncDb) -> None:
    # Begin sorts before Start: the journal keeps the order of the changes, not of names.
    edit_stored(sync, "checkins", lambda p: p.update(
        {"Kind": {"id": "lknd", "name": "Kind", "type": "select", "select": {}}}))
    edit_stored(sync, "checkins", rename("Start", "Begin"))
    edit_stored(sync, "checkins", lambda p: p.pop("Begin"))
    edit_stored(sync, "checkins", new_option("Kind"))

    assert "window: field Begin deleted" in cat.answer().degraded("checkins")


def test_a_whole_schema_kept_by_the_old_sync_becomes_a_journal(
    cat: Catalog, sync: SyncDb
) -> None:
    edit_stored(sync, "loans", rename("Fee", "Score"))
    # What the sync kept before the journal: the whole schema before the change.
    set_journal(sync, "loans", json.dumps(schema("loans")))
    edit_stored(sync, "loans", new_option("Status"))

    assert journal(sync, "loans") == {"Fee": POINTS}
    with pytest.raises(BadCondition, match="renamed: Fee → Score"):
        cat.check_condition("loans", {"Fee": 3})


def test_a_name_taken_again_leaves_the_journal(cat: Catalog, sync: SyncDb) -> None:
    edit_stored(sync, "loans", rename("Fee", "Score"))
    edit_stored(sync, "loans", lambda p: p.update(
        {"Fee": {"id": "tnew", "name": "Fee", "type": "number", "number": {}}}))

    assert journal(sync, "loans") == {}
    cat.check_condition("loans", {"Fee": 3, "Score": 3})


OLD_DONE = {"id": "p002", "name": "Old", "type": "status"}


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("not json", {}),
        ("[]", {}),
        ('{"properties": []}', {}),
        ('{"properties": {"Gone": 5}}', {}),
        # An entry without a string id or type would make the whole journal
        # unreadable on the MCP side: it is dropped, the good one stays.
        (json.dumps({"properties": {
            "Gone": {"id": 5, "name": "Gone", "type": "number"},
            "Lost": {"id": "tlst", "name": "Lost"},
            "Old": OLD_DONE,
        }}), {"Old": OLD_DONE}),
    ],
    ids=["not_json", "not_object", "no_table", "bad_entry", "entry_without_id_or_type"],
)
def test_an_unreadable_journal_starts_anew(
    cat: Catalog, sync: SyncDb, text: str, kept: dict[str, Any]
) -> None:
    set_journal(sync, "loans", text)

    edit_stored(sync, "loans", rename("Fee", "Score"))

    assert journal(sync, "loans") == {**kept, "Fee": POINTS}
    with pytest.raises(BadCondition, match="renamed: Fee → Score"):
        cat.check_condition("loans", {"Fee": 3})
    for old in kept:
        with pytest.raises(BadCondition, match=f"renamed: {old} → Status"):
            cat.check_condition("loans", {old: 3})


# --- a condition on the window field once it cannot cut ----------------


@pytest.mark.parametrize("where", [
    {"Start": {"after": "2026-10-01"}}, {"Start": "2026-10-01"}, {"Start": {"exists": True}},
])
def test_condition_on_a_retyped_window_field_is_refused_like_a_gone_column(
    cat: Catalog, sync: SyncDb, where: dict[str, Any]
) -> None:
    cat.check_condition("checkins", where)  # a date: fine
    edit_schema(sync, "checkins", lambda p: retype(p, "Start", "rich_text"))
    with pytest.raises(BadCondition) as caught:
        cat.check_condition("checkins", where)
    assert "Start" in str(caught.value)
    assert "window" in str(caught.value)


def test_condition_on_a_gone_window_field_is_refused(cat: Catalog, sync: SyncDb) -> None:
    edit_schema(sync, "checkins", lambda p: p.pop("Start"))
    with pytest.raises(BadCondition, match="no such field in the schema"):
        cat.check_condition("checkins", {"Start": {"after": "2026-10-01"}})


def test_a_retyped_ordinary_field_is_not_refused_but_counted(cat: Catalog, sync: SyncDb) -> None:
    """Only the window field is refused; any other keeps its type_mismatch."""
    edit_schema(sync, "loans", lambda p: retype(p, "Fee", "rich_text"))
    cat.check_condition("loans", {"Fee": "3"})
    # Two pages, each with a Fee of another type than the schema now says.
    assert cat.answer().load("loans").type_mismatch == 2


def test_a_collection_that_is_not_windowed_has_no_window_to_protect(sync: SyncDb) -> None:
    """The same date of a source kept whole is an ordinary field."""
    settings = settings_for(sync.path)
    sources = tuple(
        dataclasses.replace(s, window_field=None, window_days=None) if s.name == "checkins" else s
        for s in settings.sources
    )
    cat = Catalog(dataclasses.replace(settings, sources=sources), now=lambda: NOW_DT)
    edit_schema(sync, "checkins", lambda p: retype(p, "Start", "rich_text"))

    cat.check_condition("checkins", {"Start": {"exists": True}})
    assert not any(line.startswith("window") for line in cat.answer().degraded("checkins"))


def test_the_window_field_is_refused_only_as_a_condition(cat: Catalog, sync: SyncDb) -> None:
    edit_schema(sync, "checkins", lambda p: retype(p, "Start", "rich_text"))

    cat.check_condition("checkins", {"Visit": "x"}, fields=["Visit", "Start"])
    with pytest.raises(BadCondition, match="window"):
        cat.check_condition("checkins", {"Start": "x"}, fields=["Visit"])
    with pytest.raises(BadCondition, match="no such field in the schema"):  # a field is still checked
        cat.check_condition("checkins", {}, fields=["Nope"])
