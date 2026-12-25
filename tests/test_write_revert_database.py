"""The revert of a write to a database, or to a schema, goes to the one its row names by id.

A collection's name can move to another data source between a write and its
revert — a `[[sources]]` entry that takes the name, then a restart — so the
revert of a trash, a restore, a create or an update of a database reads the
database by the row's `target_id`, never by the collection's name. A database
that cannot be read by that id is refused, not looked for by name. So is the revert
of a change of a schema. Every name and id is invented.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from daemon import DS_MAIN, DS_OTHER, DS_PEOPLE, MAIN, NOW, OTHER, PEOPLE, Daemon
from fake_notion import FakeNotion, database_of
from test_write_admin import PROFILES_4, stored_hash

from trove.sync import passes, write

DB_MAIN, DB_OTHER = database_of(DS_MAIN), database_of(DS_OTHER)
BOTH = """
[profiles.both]
admin = ["example_db", "example_db_old"]
"""
ALL = """
[profiles.all]
admin = ["example_db", "example_people", "other_db"]
"""


@pytest.fixture
def admin(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    d = Daemon(short_dir, fake)
    d.profiles_path.write_text(PROFILES_4 + ALL)
    yield d
    d.close()


def _rename(d: Daemon) -> None:
    """example_db goes by another name; other_db takes the name example_db."""
    object.__setattr__(d.settings, "sources", (
        replace(MAIN, name="example_db_old"), PEOPLE, replace(OTHER, name="example_db")))
    d.profiles_path.write_text(PROFILES_4.replace("other_db", "example_db_old") + BOTH)


def test_the_revert_of_a_restore_trashes_the_database_it_restored(
    admin: Daemon, fake: FakeNotion
) -> None:
    assert admin.call(op="trash_database", profile="owner", collection="example_db")["ok"]
    restored = admin.call(op="restore_database", profile="owner", collection="example_db")
    assert restored["ok"] is True, restored
    _rename(admin)

    back = admin.call(op="revert", profile="both", write_id=restored["write_id"])

    assert back["ok"] is True, back
    assert fake.database(DB_MAIN)["in_trash"] is True
    assert fake.database(DB_OTHER)["in_trash"] is False
    (row,) = [r for r in admin.writes() if r["id"] == back["write_id"]]
    assert (row["target_id"], row["collection"]) == (DB_MAIN, "example_db_old")


def test_the_revert_of_an_update_puts_back_the_database_it_changed(
    admin: Daemon, fake: FakeNotion
) -> None:
    done = admin.call(op="update_database", profile="owner", collection="example_db",
                      is_locked=True)
    assert done["ok"] is True, done
    _rename(admin)

    back = admin.call(op="revert", profile="both", write_id=done["write_id"])

    assert back["ok"] is True, back
    assert fake.database(DB_MAIN)["is_locked"] is False
    assert [p for p, _ in fake.patches() if p == f"/v1/databases/{DB_OTHER}"] == []


def test_the_revert_needs_the_level_on_the_database_it_names_not_on_the_name(
    admin: Daemon, fake: FakeNotion
) -> None:
    """owner holds admin on the name example_db, which is other_db's now."""
    trashed = admin.call(op="trash_database", profile="owner", collection="example_db")
    assert trashed["ok"] is True, trashed
    _rename(admin)

    back = admin.call(op="revert", profile="owner", write_id=trashed["write_id"])

    assert back["code"] == "forbidden", back
    assert fake.database(DB_MAIN)["in_trash"] is True
    assert fake.database(DB_OTHER)["in_trash"] is False


def test_a_database_that_cannot_be_read_by_its_id_is_not_looked_for_by_name(
    admin: Daemon, fake: FakeNotion
) -> None:
    """As any read of a write that Notion refuses: notion_error, the row failed."""
    trashed = admin.call(op="trash_database", profile="owner", collection="example_db")
    assert trashed["ok"] is True, trashed
    _rename(admin)
    patched = len(fake.patches())
    fake.fail(f"/v1/databases/{DB_MAIN}$", 404, 5, method="GET")

    back = admin.call(op="revert", profile="both", write_id=trashed["write_id"])

    assert back["code"] == "notion_error", back
    assert admin.writes()[-1]["state"] == "failed"
    assert len(fake.patches()) == patched
    assert fake.database(DB_OTHER)["in_trash"] is False


def test_a_database_that_holds_no_data_source_now_is_not_reverted(
    admin: Daemon, fake: FakeNotion
) -> None:
    done = admin.call(op="update_database", profile="owner", collection="example_db",
                      is_locked=True)
    assert done["ok"] is True, done
    fake.database(DB_MAIN)["data_sources"] = []
    patched = len(fake.patches())

    back = admin.call(op="revert", profile="owner", write_id=done["write_id"])

    assert back["code"] == "version_conflict" and "no data source" in back["error"], back
    assert len(fake.patches()) == patched


def test_a_database_that_holds_several_is_journaled_under_the_rows_collection(
    admin: Daemon, fake: FakeNotion
) -> None:
    done = admin.call(op="update_database", profile="owner", collection="example_db",
                      is_locked=True)
    assert done["ok"] is True, done
    fake.database(DB_MAIN)["data_sources"].append({"id": DS_OTHER, "name": ""})
    fake.source(DS_OTHER)["parent"] = {"type": "database_id", "database_id": DB_MAIN}

    back = admin.call(op="revert", profile="all", write_id=done["write_id"])

    assert back["ok"] is True, back
    (row,) = [r for r in admin.writes() if r["id"] == back["write_id"]]
    assert row["collection"] == "example_db"


def test_several_of_which_none_is_the_rows_collection_are_refused(
    admin: Daemon, fake: FakeNotion
) -> None:
    """No one of them is taken for the collection the write was made under."""
    done = admin.call(op="update_database", profile="owner", collection="example_db",
                      is_locked=True)
    assert done["ok"] is True, done
    # example_db left the database; two others came in.
    fake.database(DB_MAIN)["data_sources"] = [{"id": DS_OTHER, "name": ""},
                                               {"id": DS_PEOPLE, "name": ""}]
    patched = len(fake.patches())

    back = admin.call(op="revert", profile="all", write_id=done["write_id"])

    assert back["code"] == "invalid_value", back
    assert "example_people, other_db" in back["error"], back
    assert len(fake.patches()) == patched


def test_the_revert_of_an_update_of_a_database_in_the_trash(
    admin: Daemon, fake: FakeNotion
) -> None:
    """The database is read by its id in the trash too, and the fields the update
    changed are put back there, as a read by name did: the trash is no field of
    update_database."""
    done = admin.call(op="update_database", profile="owner", collection="example_db",
                      is_locked=True)
    assert done["ok"] is True, done
    fake.database(DB_MAIN)["in_trash"] = True

    back = admin.call(op="revert", profile="owner", write_id=done["write_id"])

    assert back["ok"] is True, back
    assert fake.database(DB_MAIN)["is_locked"] is False
    assert fake.database(DB_MAIN)["in_trash"] is True


@pytest.mark.parametrize("column, value", [
    ("target_kind", "view"),
    ("target_id", "not-an-id"),
], ids=["not a database", "not an id"])
@pytest.mark.parametrize("op, fields", [
    ("update_database", {"is_locked": True}),
    ("trash_database", {}),
], ids=["update", "trash"])
def test_a_row_that_names_no_database_by_its_id_is_refused_before_notion(
    admin: Daemon, fake: FakeNotion, op: str, fields: dict, column: str, value: str
) -> None:
    """A row whose target is not a database, or not by an id, puts nothing back."""
    done = admin.call(op=op, profile="owner", collection="example_db", **fields)
    assert done["ok"] is True, done
    with admin.conn:
        admin.conn.execute(f"UPDATE writes SET {column} = ? WHERE id = ?",
                           (value, done["write_id"]))
    (row,) = [r for r in admin.writes() if r["id"] == done["write_id"]]
    asked = len(fake.requests)

    back = admin.call(op="revert", profile="owner", write_id=done["write_id"])

    assert back["code"] == "invalid_value", back
    assert "names no database" in back["error"], back
    assert len(fake.requests) == asked
    assert [r for r in admin.writes() if r["id"] == done["write_id"]] == [row]


def test_a_row_that_holds_no_state_after_the_write_is_refused_saying_so(
    admin: Daemon, fake: FakeNotion
) -> None:
    trashed = admin.call(op="trash_database", profile="owner", collection="example_db")
    assert trashed["ok"] is True, trashed
    admin.conn.execute("UPDATE writes SET after_json = NULL WHERE id = ?", (trashed["write_id"],))
    admin.conn.commit()

    back = admin.call(op="revert", profile="owner", write_id=trashed["write_id"])

    assert back["ok"] is False and back["code"] == "invalid_value", back
    assert "holds no state to put back" in back["error"]
    assert fake.database(DB_MAIN)["in_trash"] is True


# -- a change of a schema -----------------------------------------------------------------


CHANGES = pytest.mark.parametrize("change", [
    {"op": "rename_property", "property": "Notes", "name": "Remarks"},
    {"op": "set_title", "title": "New"},
], ids=lambda change: change["op"])


def _changed(d: Daemon, change: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """example_db as it was before `change`, and the write that made it."""
    before = copy.deepcopy(d.fake.source(DS_MAIN))
    done = d.call(op="update_schema", profile="owner", collection="example_db",
                  expected_schema_hash=stored_hash(d), changes=[change])
    assert done["ok"] is True, done
    assert d.fake.source(DS_MAIN) != before
    return before, done["write_id"]


def _what_is_said(source: dict[str, Any]) -> tuple[list[str], str]:
    """The names of the properties and the title: what `CHANGES` change."""
    return sorted(source["properties"]), "".join(
        part["text"]["content"] for part in source.get("title") or [])


@CHANGES
@pytest.mark.parametrize("copied", [False, True], ids=["the name is free", "a copy has the name"])
def test_the_revert_of_a_schema_puts_back_the_data_source_it_changed(
    admin: Daemon, fake: FakeNotion, change: dict[str, Any], copied: bool
) -> None:
    """A copy made in Notion after the write, of the same properties under the same ids, is
    at the version the write left: nothing but the id tells it from the one written."""
    before, write_id = _changed(admin, change)
    if copied:
        fake.source(DS_OTHER).update(copy.deepcopy(
            {key: held for key, held in fake.source(DS_MAIN).items()
             if key in ("properties", "title", "icon")}))
        _rename(admin)
        write.ensure_source(admin.conn, replace(MAIN, name="example_db_old"), None)
        passes.full_pass(admin.conn, admin.client, admin.settings,
                         replace(OTHER, name="example_db"), NOW)
    else:
        object.__setattr__(admin.settings, "sources", (
            replace(MAIN, name="example_db_old"), PEOPLE, OTHER))
        admin.profiles_path.write_text('[profiles.both]\nadmin = ["example_db_old"]\n')
    other = copy.deepcopy(fake.source(DS_OTHER))

    back = admin.call(op="revert", profile="both", write_id=write_id)

    assert fake.source(DS_OTHER) == other
    assert (back["ok"], back.get("collection")) == (True, "example_db_old"), back
    assert _what_is_said(fake.source(DS_MAIN)) == _what_is_said(before)
    row = admin.writes()[-1]
    assert (row["target_id"], row["collection"]) == (DS_MAIN, "example_db_old")

    again = admin.call(op="revert", profile="both", write_id=back["write_id"])
    assert again["ok"] is True and fake.source(DS_OTHER) == other, again


def test_the_revert_of_a_schema_needs_the_level_on_the_collection_it_is_now(
    admin: Daemon, fake: FakeNotion
) -> None:
    """owner holds admin on the name example_db, which is other_db's now."""
    _before, write_id = _changed(admin, {"op": "set_title", "title": "New"})
    _rename(admin)
    patched = len(fake.patches())

    back = admin.call(op="revert", profile="owner", write_id=write_id)

    assert back["code"] == "forbidden" and "example_db_old" in back["error"], back
    assert len(fake.patches()) == patched


def test_the_revert_of_a_schema_no_longer_synced_is_refused(
    admin: Daemon, fake: FakeNotion
) -> None:
    """The name is another's now; the data source written is one Trove leaves out."""
    _before, write_id = _changed(admin, {"op": "set_title", "title": "New"})
    _rename(admin)
    object.__setattr__(admin.settings, "sync",
                       replace(admin.settings.sync, exclude=(DS_MAIN,)))
    admin.profiles_path.write_text('[profiles.both]\nadmin = ["example_db"]\n')
    patched = len(fake.patches())

    back = admin.call(op="revert", profile="both", write_id=write_id)

    assert back["code"] == "unknown_collection" and DS_MAIN in back["error"], back
    assert len(fake.patches()) == patched
