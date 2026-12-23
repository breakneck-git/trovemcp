"""The key `people` of an answer: the name and the type of each person whose id the
items or the groups hold.

A people field stays a list of ids, as `created_by` and `last_edited_by` stay one id:
the names stand beside the description of the collection. The pages are written as an
older version of the sync left them, with the address and the avatar Notion gave: no
answer has either. Every id, name and address here is invented.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import NOW_DT, SyncDb, page_id, schema, settings_for, settings_toml

from trove.answers import ANSWER_CHARS_MAX
from trove.catalog import Catalog
from trove.server import Tools
from trove.sync import contract, write
from trove.sync.export import Exporter

ADA, BEN, ROBOT, GUEST, EDITORS, NAMELESS = (page_id(n) for n in range(901, 907))
MAIL = "ada.corran@example.test"
AVATAR = "https://example.test/avatar.png"
EARLY, LATE = "2026-10-18T07:00:00.000Z", "2026-10-18T07:30:00.000Z"

EXTRA = {
    "loans": {
        "Owner": ("p201", "people"),
        "Made by": ("p202", "created_by"),
        "Edited by": ("p203", "last_edited_by"),
        "Crew": ("p204", "rollup"),
        "Check": ("p205", "verification"),
        "people": ("p206", "people"),
        "Note": ("p207", "rich_text"),
    },
    "members": {"Keeper": ("p208", "people")},
}


def person(who: str, name: str | None, kind: str = "person") -> dict[str, Any]:
    """A person as Notion gives one to an integration with the right to read addresses."""
    return {"object": "user", "id": who, "name": name, "avatar_url": AVATAR, "type": kind,
            kind: {"email": MAIL}}


ADA_C = person(ADA, "Ada Corran")
BEN_H = person(BEN, "Ben Hale")
GROUP = {"object": "group", "id": EDITORS, "name": "Editors"}


def crew(*elements: dict[str, Any]) -> dict[str, Any]:
    return {"p204": {"id": "p204", "type": "rollup", "rollup": {
        "type": "array", "function": "show_original", "array": list(elements)}}}


def check(who: dict[str, Any]) -> dict[str, Any]:
    return {"p205": {"id": "p205", "type": "verification", "verification": {
        "state": "verified", "verified_by": who, "date": None}}}


@pytest.fixture
def people_db(tmp_path: Path) -> Iterator[SyncDb]:
    sync = SyncDb(tmp_path / "trove.db", EXTRA)
    sync.register()
    sync.succeed_all()
    yield sync
    sync.close()


def put(sync: SyncDb, n: int, *, at: str = EARLY, name: str = "", owner: Any = (),
        made_by: Any = None, edited_by: Any = None, raw: dict[str, Any] | None = None,
        **rest: Any) -> str:
    """Loan `n` as read at `at`, owned by the people of `owner`."""
    values: dict[str, Any] = {"Owner": list(owner), "Made by": made_by,
                              "Edited by": edited_by, **rest}
    return sync.put("loans", n, now=at, Name=name or f"Loan {n}",
                    raw={**crew(), **(raw or {})}, **values)


def tools_for(sync: SyncDb) -> Tools:
    return Tools(Catalog(settings_for(sync.path), now=lambda: NOW_DT))


def no_address(answer: Any) -> None:
    said = json.dumps(answer)
    assert MAIL not in said
    assert "avatar" not in said


# -- query ---------------------------------------------------------------------


def test_query_names_each_person_its_items_hold_and_the_fields_stay_ids(
    people_db: SyncDb,
) -> None:
    put(people_db, 11, owner=[ADA_C, GROUP], made_by=BEN_H,
        edited_by=person(ROBOT, "Example bot", "bot"))

    answer = tools_for(people_db).query("loans")

    (item,) = answer["items"]
    assert item["Owner"] == [ADA, EDITORS]
    assert (item["Made by"], item["Edited by"]) == (BEN, ROBOT)
    assert answer["people"] == {
        ADA: {"name": "Ada Corran", "type": "person"},
        BEN: {"name": "Ben Hale", "type": "person"},
        ROBOT: {"name": "Example bot", "type": "bot"},
        EDITORS: {"name": "Editors", "type": "group"},
    }


def test_a_guest_is_named_as_anyone_and_a_person_notion_gives_no_name_has_null(
    people_db: SyncDb,
) -> None:
    """Notion's list of users has no guests; the property that holds one names them.
    Without the right to read users it gives the id alone."""
    put(people_db, 11, owner=[person(GUEST, "Gale Visitor"), {"object": "user", "id": NAMELESS}])

    assert tools_for(people_db).query("loans")["people"] == {
        GUEST: {"name": "Gale Visitor", "type": "person"},
        NAMELESS: {"name": None, "type": None},
    }


def test_a_rollup_of_people_is_named_too(people_db: SyncDb) -> None:
    put(people_db, 11, raw=crew({"type": "people", "people": [ADA_C]},
                                {"type": "created_by", "created_by": BEN_H}))

    answer = tools_for(people_db).query("loans")

    assert answer["items"][0]["Crew"] == [[ADA], BEN]
    assert set(answer["people"]) == {ADA, BEN}


def test_only_the_people_of_the_items_answered_are_named(people_db: SyncDb) -> None:
    """Not those of a page the condition, the limit or the bound of characters left out,
    nor of a field not asked, nor an id that stands in a text."""
    put(people_db, 11, name="first", owner=[ADA_C], Note=GUEST, made_by=BEN_H)
    put(people_db, 12, name="second" + "w" * ANSWER_CHARS_MAX, owner=[person(GUEST, "Gale")])
    tools = tools_for(people_db)

    def named(**asked: Any) -> set[str]:
        return set(tools.query("loans", **asked).get("people", {}))

    assert named(answer_chars=None) == {ADA, BEN, GUEST}
    cut = tools.query("loans")
    assert cut["cut"] == "chars" and set(cut["people"]) == {ADA, BEN}
    assert named(limit=1) == {ADA, BEN}
    assert named(where={"Name": "first"}) == {ADA, BEN}
    assert named(fields=["Name", "Owner"], limit=1) == {ADA}
    assert named(fields=["Name", "Note"], limit=1) == set()
    by_text = tools.aggregate("loans", "Note")
    assert by_text["groups"] == [{"key": GUEST, "value": 1}] and "people" not in by_text


def test_an_answer_with_no_person_in_it_has_the_keys_it_had(people_db: SyncDb) -> None:
    put(people_db, 11, owner=[ADA_C])
    put(people_db, 12)
    tools = tools_for(people_db)

    assert list(tools.query("loans", where={"Name": "Loan 12"})) == [
        "freshness", "collection", "coverage", "truncated", "degraded",
        "collection_freshness", "count", "returned", "items"]
    assert list(tools.aggregate("loans", "Name")) == [
        "freshness", "collection", "coverage", "truncated", "degraded",
        "collection_freshness", "group_by", "metric", "item_count", "without_value",
        "unresolved", "groups"]


def test_of_two_names_the_one_read_later_stands(people_db: SyncDb) -> None:
    """Whichever page comes first by its id; and a page that gives no name says nothing
    of the name another gives."""
    put(people_db, 11, at=LATE, owner=[person(ADA, "Ada Lind")])
    put(people_db, 12, at=EARLY, owner=[ADA_C])
    put(people_db, 13, at=EARLY, owner=[person(BEN, "Ben Hale")])
    put(people_db, 14, at=LATE, owner=[person(BEN, "Ben Marsh")])
    put(people_db, 15, at=LATE, owner=[person(GUEST, "Gale Visitor")])
    put(people_db, 16, at="2026-10-18T07:45:00.000Z", owner=[{"object": "user", "id": GUEST}])
    tools = tools_for(people_db)

    def names() -> dict[str, str | None]:
        return {who: held["name"] for who, held in tools.query("loans")["people"].items()}

    assert names() == {ADA: "Ada Lind", BEN: "Ben Marsh", GUEST: "Gale Visitor"}
    # The page with the old name is read again: the server that holds the pages sees it.
    put(people_db, 12, at="2026-10-18T07:50:00.000Z", owner=[person(ADA, "Ada Moor")])
    assert names()[ADA] == "Ada Moor"


def test_a_row_with_no_time_of_reading_is_named_and_gives_way_to_one_that_has_it(
    people_db: SyncDb,
) -> None:
    """A row written before the database kept when a page was read has none."""
    put(people_db, 11, owner=[person(ADA, "Ada Lind"), BEN_H])
    put(people_db, 12, owner=[ADA_C])
    put(people_db, 13, owner=[person(ADA, "Ada Moor")])
    people_db.conn.execute(
        "UPDATE pages SET fetched_at = NULL WHERE id IN (?, ?)", (page_id(11), page_id(13)))

    assert tools_for(people_db).query("loans")["people"] == {
        ADA: {"name": "Ada Corran", "type": "person"},
        BEN: {"name": "Ben Hale", "type": "person"}}


def test_a_person_in_a_field_that_changed_its_type_is_named(people_db: SyncDb) -> None:
    """The page read before the change holds the person still, and the answer the id."""
    put(people_db, 11, owner=[ADA_C])
    changed = schema("loans", {**EXTRA["loans"], "Owner": ("p201", "rich_text")})
    assert write.store_schema(people_db.conn, people_db.sources["loans"], changed, LATE)

    answer = tools_for(people_db).query("loans", fields=["Owner"])

    assert answer["items"][0]["Owner"] == [ADA]
    assert answer["people"] == {ADA: {"name": "Ada Corran", "type": "person"}}


def test_a_property_named_people_is_a_field_like_any_other(people_db: SyncDb) -> None:
    put(people_db, 11, people=[ADA_C])
    tools = tools_for(people_db)
    ada = {ADA: {"name": "Ada Corran", "type": "person"}}

    answer = tools.query("loans", fields=["people"])
    assert answer["items"][0]["people"] == [ADA]
    assert answer["people"] == ada

    grouped = tools.aggregate("loans", ["people", "Name"])
    assert grouped["groups"] == [{"key": {"people": ADA, "Name": "Loan 11"}, "value": 1}]
    assert grouped["people"] == ada


# -- aggregate -----------------------------------------------------------------


@pytest.mark.parametrize(("field", "key"), [
    ("Owner", "owner"), ("Made by", "made_by"), ("Edited by", "edited_by")])
def test_aggregate_groups_by_id_and_names_the_people_of_the_groups(
    people_db: SyncDb, field: str, key: str
) -> None:
    for n, who in ((11, ADA_C), (12, ADA_C), (13, BEN_H)):
        held: dict[str, Any] = {key: [who] if key == "owner" else who}
        put(people_db, n, people=[person(GUEST, "Gale")], **held)
    tools = tools_for(people_db)

    answer = tools.aggregate("loans", field)
    assert answer["groups"] == [{"key": ADA, "value": 2}, {"key": BEN, "value": 1}]
    assert answer["people"] == {ADA: {"name": "Ada Corran", "type": "person"},
                                BEN: {"name": "Ben Hale", "type": "person"}}
    assert set(tools.aggregate("loans", field, where={"Name": "Loan 13"})["people"]) == {BEN}


def test_a_path_that_ends_in_people_names_them_and_the_later_name_stands(
    people_db: SyncDb,
) -> None:
    """The people of a path are named by the collection it ends in; the same person in
    the other field of the pair may have another name there."""
    people_db.put("members", 1, now=LATE, Name="Greta", Keeper=[person(ADA, "Ada Lind"), BEN_H])
    put(people_db, 11, owner=[ADA_C], Member=[page_id(1)])
    tools = tools_for(people_db)

    alone = tools.aggregate("loans", "Member.Keeper")
    assert {g["key"] for g in alone["groups"]} == {ADA, BEN}
    assert alone["people"] == {ADA: {"name": "Ada Lind", "type": "person"},
                               BEN: {"name": "Ben Hale", "type": "person"}}
    for pair in (["Owner", "Member.Keeper"], ["Member.Keeper", "Owner"]):
        assert tools.aggregate("loans", pair)["people"] == alone["people"]


# -- the address ---------------------------------------------------------------


def test_no_answer_over_rows_not_cleaned_yet_has_an_address(people_db: SyncDb) -> None:
    """A server may be asked before the sync of this version has cleaned the rows."""
    put(people_db, 11, owner=[ADA_C], people=[BEN_H],
        raw={**check(ADA_C), **crew({"type": "people", "people": [ADA_C]},
                                    {"type": "verification", "verification": {
                                        "state": "verified", "verified_by": ADA_C}})},
        made_by=ADA_C, edited_by=person(ROBOT, "Example bot", "bot"))
    record = json.dumps({"properties": check(ADA_C), "created_by": ADA_C})
    people_db.conn.execute(
        "INSERT INTO writes(created_at, op, state, before_json, after_json) "
        "VALUES ('2026-10-18T07:00:00Z', 'update_page', 'done', ?, ?)", (record, record))
    tools = tools_for(people_db)

    queried = tools.query("loans")
    written = tools.writes()

    kept = {"object": "user", "id": ADA, "name": "Ada Corran", "type": "person"}
    assert queried["items"][0]["Check"]["verified_by"] == kept
    (row,) = written["writes"]
    assert row["before"]["created_by"] == row["after"]["created_by"] == kept
    for answer in (queried, written, tools.describe(), tools.aggregate("loans", "Owner")):
        no_address(answer)


# -- the export ----------------------------------------------------------------


def test_an_export_file_has_the_names_and_the_check_takes_it(
    people_db: SyncDb, tmp_path: Path, out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    put(people_db, 11, owner=[ADA_C])
    plain = settings_for(people_db.path)
    settings = dataclasses.replace(plain, host=dataclasses.replace(plain.host, export_dir=out))
    exporter = Exporter(people_db.conn, settings, clock=lambda: NOW_DT)
    assert exporter.export() is True
    exporter.close()

    held = json.loads((out / "loans.json").read_text("utf-8"))
    assert held["people"] == {ADA: {"name": "Ada Corran", "type": "person"}}
    assert held["items"][0]["Owner"] == [ADA]
    no_address(held)
    assert "people" not in json.loads((out / "members.json").read_text("utf-8"))
    config = tmp_path / "trove.toml"
    config.write_text(settings_toml(people_db.path) + (
        '\n[export.contract.loans]\nwrapper = { count = ["number"] }\n'
        '[export.contract.loans.item]\nOwner = ["list"]\n'))
    assert contract.main(["--config", str(config), str(out)]) == 0, capsys.readouterr().out
