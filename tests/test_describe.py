"""describe and the collection block every answer carries, over the sync database.

Every id and value here is invented.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from typing import Any

import pytest
from db_fixtures import (
    NOW_DT,
    SyncDb,
    page_id,
    schema,
    settings_for,
    with_loan_checkins,
)

from trove import db
from trove.catalog import Catalog
from trove.describe import about, describe, truncation
from trove.server import Tools
from trove.settings import Settings, Source
from trove.sync import write

LATER = "2026-10-18T08:05:00.000Z"
# A checkin the database does not hold: older than the window.
OLD_LOG = page_id(49)


@pytest.fixture
def logged(sync_db: SyncDb) -> Iterator[Catalog]:
    """loans with a relation `Checkins` into the windowed checkins; loan 13 points at a
    checkin in the window and one before it."""
    cat = Catalog(with_loan_checkins(sync_db, OLD_LOG), now=lambda: NOW_DT)
    yield cat
    cat.close()


def test_counts_are_of_live_pages(cat: Catalog, sync_db: SyncDb) -> None:
    held = describe(cat.answer())["collections"]["loans"]
    assert held["count"] == 2 and held["collection"] == "loans"
    assert "success_at" in held["freshness"]

    sync_db.gone("loans", [page_id(12)])

    assert describe(cat.answer())["collections"]["loans"]["count"] == 1


def test_fields_are_reported_with_their_types(cat: Catalog) -> None:
    fields = describe(cat.answer())["collections"]["loans"]["fields"]

    assert fields["Name"] == "string"
    assert fields["Member"] == "array"
    assert fields["Due"] == "object"
    assert fields["Fee"] == "number"


def test_an_unavailable_collection_is_named_rather_than_crashing(
    cat: Catalog, sync_db: SyncDb
) -> None:
    sync_db.conn.execute("UPDATE data_sources SET schema_json = '{' WHERE collection = 'members'")

    shape = describe(cat.answer())

    assert "schema" in shape["collections"]["members"]["broken"]
    assert shape["collections"]["loans"]["count"] == 2
    assert shape["collections"]["loans"]["broken"] is None


def test_a_windowed_collection_declares_its_window(cat: Catalog, sync_db: SyncDb) -> None:
    sync_db.conn.execute(
        "UPDATE sync_state SET window_start = '2026-10-10T20:00:00.000Z' "
        "WHERE collection = 'checkins'"
    )

    collections = describe(cat.answer())["collections"]

    assert collections["notices"]["coverage"] == "full"
    assert "window_start" not in collections["notices"]
    entries = collections["checkins"]
    assert entries["coverage"] == "window"
    assert entries["window_start"] == "2026-10-10T20:00:00.000Z"
    assert entries["window_note"] == (
        "records dated before window_start may be missing from the database")


def test_truncated_only_from_incomplete(cat: Catalog, sync_db: SyncDb) -> None:
    """A relation 25 long is not a cut in itself; only `incomplete_json` says so."""
    full = [page_id(100 + n) for n in range(25)]
    sync_db.put("members", 3, Name="Long", Loans=full)

    answer = cat.answer()
    assert truncation(answer, "members", answer.load("members").items) is None

    sync_db.put("members", 4, Name="Cut", Loans=full, incomplete={"p009": {"known": 25}})

    answer = cat.answer()
    items = answer.load("members").items
    assert truncation(answer, "members", items) == {"fields": ["Loans"], "limit": 25}
    # Only the pages asked about count: Long alone is whole.
    long = [item for item in items if item["id"] == page_id(3)]
    assert truncation(answer, "members", long) is None


def test_a_truncated_field_pointing_into_a_window_says_neither_side_is_complete(
    logged: Catalog,
) -> None:
    answer = logged.answer()

    block = truncation(answer, "loans", answer.load("loans").items)

    assert block == {"fields": ["Checkins"], "limit": 25, "no_complete_side": ["Checkins"]}


def test_outside_window_ids_marked(logged: Catalog) -> None:
    answer = logged.answer()
    loans = answer.load("loans").items

    block = about(answer, "loans", loans)

    # The checkin in the window is in the database; the older one is not, and is
    # marked rather than reported missing.
    assert block["outside_window"] == {
        "Checkins": {"count": 1, "ids": [OLD_LOG], "truncated": False}
    }
    assert "outside_window" not in about(answer, "members", answer.load("members").items)


def _many_old_logs(sync_db: SyncDb, how_many: int) -> None:
    """Loan 14 points at `how_many` checkins older than the window."""
    sync_db.put("loans", 14, Name="Busy", raw={"p018": {
        "id": "p018", "type": "relation",
        "relation": [{"id": page_id(1000 + n)} for n in range(how_many)], "has_more": False,
    }})


def test_outside_window_gives_the_count_and_a_sample_of_twenty_ids(
    logged: Catalog, sync_db: SyncDb
) -> None:
    _many_old_logs(sync_db, 25)
    answer = logged.answer()

    block = about(answer, "loans", answer.load("loans").items)

    marked = block["outside_window"]["Checkins"]
    assert marked["count"] == 26  # the 25, and loan 13's older checkin
    assert marked["truncated"] is True
    assert len(marked["ids"]) == 20
    assert len(set(marked["ids"])) == 20


def test_an_empty_text_of_before_the_field_was_a_relation_is_no_id_outside_the_window(
    logged: Catalog, sync_db: SyncDb
) -> None:
    """The column was a text; the page was not read since."""
    sync_db.put("loans", 14, Name="Not read since", raw={"p018": {
        "id": "p018", "type": "rich_text", "rich_text": []}})
    tools = Tools(logged)

    for block in (tools.describe()["collections"]["loans"], tools.query("loans")):
        assert block["outside_window"] == {
            "Checkins": {"count": 1, "ids": [OLD_LOG], "truncated": False}}


def test_the_block_names_the_collections_own_degradations(cat: Catalog, sync_db: SyncDb) -> None:
    gone = schema("members")
    del gone["properties"]["Loans"]
    write.store_schema(sync_db.conn, sync_db.sources["members"], gone, LATER)

    answer = cat.answer()
    block = about(answer, "members", answer.load("members").items)

    assert block["degraded"] == ["relations: field deleted (the relation is not followed)"]
    assert about(answer, "loans", answer.load("loans").items)["degraded"] == []


def test_the_envelope_is_as_old_as_the_window_the_answer_read(
    logged: Catalog, sync_db: SyncDb
) -> None:
    """outside_window reads entries; an older entries collection makes the answer older."""
    from trove.server import Tools

    sync_db.last_read("checkins", "2026-10-18T07:30:00.000Z")
    tools = Tools(logged)

    assert tools.query("loans")["freshness"]["success_at"] == "2026-10-18T07:30:00.000Z"
    assert tools.query("members")["freshness"]["success_at"] == "2026-10-18T08:00:00.000Z"


def test_describe_gives_the_hash_of_the_schema_s_properties(cat: Catalog, sync_db: SyncDb) -> None:
    """`schema_hash` is what update_schema takes as
    expected_schema_hash: it moves with the properties, and only with them —
    a new title is kept without moving the collection's data_rev, so a hash
    of it would be stale in the cached answer."""
    from trove.version import schema_hash

    first = describe(cat.answer())["collections"]["loans"]["schema_hash"]
    assert first == schema_hash(schema("loans")["properties"])

    retitled = {**schema("loans"), "title": [{"plain_text": "Renamed"}]}
    write.store_schema(sync_db.conn, sync_db.sources["loans"], retitled, LATER)
    assert describe(cat.answer())["collections"]["loans"]["schema_hash"] == first

    gone = schema("loans")
    del gone["properties"]["Fee"]
    write.store_schema(sync_db.conn, sync_db.sources["loans"], gone, LATER)
    moved = describe(cat.answer())["collections"]["loans"]["schema_hash"]
    assert moved == schema_hash(gone["properties"]) != first


def test_a_property_whose_name_is_null_is_named_by_its_key(
    cat: Catalog, sync_db: SyncDb
) -> None:
    from trove.server import Tools

    nameless = schema("loans")
    nameless["properties"]["Fee"]["name"] = None
    write.store_schema(sync_db.conn, sync_db.sources["loans"], nameless, LATER)

    fields = describe(cat.answer())["collections"]["loans"]["fields"]
    items = Tools(cat).query("loans", fields=["Fee"], where={"Fee": 3})["items"]

    assert fields["Fee"] == "number"
    assert None not in fields
    assert [item["Fee"] for item in items] == [3]


def _stored(sync_db: SyncDb, collection: str, **props: dict) -> None:
    """Put Notion's own `select`/`status`/`relation` bodies into the stored schema."""
    import json

    row = sync_db.conn.execute(
        "SELECT schema_json FROM data_sources WHERE collection = ?", (collection,)
    ).fetchone()
    stored = json.loads(row[0])
    for name, body in props.items():
        kind = stored["properties"][name]["type"]
        stored["properties"][name][kind] = body
    sync_db.conn.execute(
        "UPDATE data_sources SET schema_json = ? WHERE collection = ?",
        (json.dumps(stored), collection),
    )


def test_describe_gives_what_a_writer_needs_from_the_schema(
    cat: Catalog, sync_db: SyncDb
) -> None:
    _stored(
        sync_db,
        "loans",
        Status={"options": [{"name": "Open"}, {"name": "Closed"}], "groups": []},
        Member={"data_source_id": schema("members")["id"], "type": "dual_property"},
    )
    _stored(sync_db, "notices", Member={"data_source_id": "00000000-0000-4000-8000-0000000000e1"})

    collections = describe(cat.answer())["collections"]

    loans = collections["loans"]
    assert loans["data_source_id"] == schema("loans")["id"]
    assert loans["fields"]["Name"] == "string"  # the old keys stay
    assert loans["properties"]["Status"] == {"type": "status", "options": ["Open", "Closed"]}
    assert loans["properties"]["Member"] == {"type": "relation", "target": "members"}
    assert loans["properties"]["Fee"] == {"type": "number"}
    # A target the sync does not read is named by its data source id; the settings lead the
    # relation into `members`.
    assert collections["notices"]["properties"]["Member"] == {
        "type": "relation",
        "target": "00000000-0000-4000-8000-0000000000e1",
        "followed_into": "members",
    }


def _relink(sync_db: SyncDb, **spelled: str) -> Settings:
    """The settings read with the data source of each collection spelled as `spelled`
    gives it (trove.toml may drop the dashes or use capitals); the sync stores the
    id as the file spells it."""
    base = settings_for(sync_db.path)
    sync_db.conn.execute("PRAGMA foreign_keys = OFF")
    for name, new in spelled.items():
        old = schema(name)["id"]
        sync_db.conn.execute("UPDATE data_sources SET id = ? WHERE id = ?", (new, old))
        sync_db.conn.execute("UPDATE pages SET data_source_id = ? WHERE data_source_id = ?",
                             (new, old))
    return dataclasses.replace(
        base,
        sources=tuple(
            dataclasses.replace(s, data_source_id=spelled[s.name]) if s.name in spelled else s
            for s in base.sources
        ),
    )


def _member_target(settings: Settings, sync_db: SyncDb) -> Any:
    _stored(sync_db, "loans", Member={"data_source_id": schema("members")["id"]})
    cat = Catalog(settings, now=lambda: NOW_DT)
    try:
        shape = describe(cat.answer())["collections"]["loans"]
    finally:
        cat.close()
    return shape["properties"]["Member"]["target"]


def test_a_target_is_named_whatever_the_spelling_of_its_override(sync_db: SyncDb) -> None:
    bare_caps = schema("members")["id"].replace("-", "").upper()

    target = _member_target(_relink(sync_db, members=bare_caps), sync_db)

    assert target == "members"


def test_a_relation_declared_into_another_collection_keeps_the_target_notion_gives(
    sync_db: SyncDb
) -> None:
    """The id of a page is found under any declaration; by name the relation is compared
    with the titles of the collection declared."""
    _stored(sync_db, "loans", Member={"data_source_id": schema("members")["id"]})
    sync_db.put("loans", 16, Name="Ladder", Status="Open", Member=[page_id(31)], Fee=5)
    base = settings_for(sync_db.path)
    settings = dataclasses.replace(base, sources=tuple(
        dataclasses.replace(s, relations={"p003": "branches"}) if s.name == "loans" else s
        for s in base.sources))
    cat = Catalog(settings, now=lambda: NOW_DT)
    try:
        tools = Tools(cat)
        shape = describe(cat.answer())["collections"]["loans"]
        by_id, by_title = (
            [item["Name"] for item in tools.query("loans", {"Member": {"contains": sought}})["items"]]
            for sought in (page_id(1), "Hill"))
        greta = tools.query("loans", {"Member": {"contains": "Greta"}})["items"]
    finally:
        cat.close()

    assert shape["properties"]["Member"] == {
        "type": "relation", "target": "members", "followed_into": "branches"}
    assert by_id and "Ladder" not in by_id
    assert (by_title, greta) == (["Ladder"], [])


def test_a_target_that_is_excluded_is_named_by_its_id(sync_db: SyncDb) -> None:
    """Not synced: no row of it in the database, and no source in the file."""
    for table, column in (("pages", "data_source_id"), ("sync_state", "collection"),
                          ("data_sources", "collection")):
        value = schema("members")["id"] if table == "pages" else "members"
        sync_db.conn.execute(f"DELETE FROM {table} WHERE {column} = ?", (value,))
    base = settings_for(sync_db.path)
    settings = dataclasses.replace(
        base,
        sources=tuple(
            dataclasses.replace(
                s, relations={f: t for f, t in s.relations.items() if t != "members"}
            )
            for s in base.sources if s.name != "members"
        ),
    )

    assert _member_target(settings, sync_db) == schema("members")["id"]


def test_a_target_that_is_broken_or_emptied_is_still_named(sync_db: SyncDb) -> None:
    sync_db.gone("members", [page_id(1), page_id(2)])
    assert _member_target(settings_for(sync_db.path), sync_db) == "members"

    sync_db.conn.execute("UPDATE data_sources SET schema_json = '{' WHERE collection = 'members'")
    assert _member_target(settings_for(sync_db.path), sync_db) == "members"


def test_pages_outside_databases_have_no_data_source_id(sync_db: SyncDb) -> None:
    source = Source(name=db.PAGES, data_source_id=db.PAGES)
    write.ensure_source(sync_db.conn, source, title="Pages")
    write.store_schema(sync_db.conn, source, {
        "object": "data_source", "id": db.PAGES,
        "properties": {"title": {"id": "title", "name": "title", "type": "title", "title": {}}},
    }, LATER)
    base = settings_for(sync_db.path)
    cat = Catalog(dataclasses.replace(base, sources=(*base.sources, source)),
                  now=lambda: NOW_DT)

    collections = describe(cat.answer())["collections"]
    cat.close()

    assert collections["pages"]["data_source_id"] is None
    assert collections["loans"]["data_source_id"] == schema("loans")["id"]
