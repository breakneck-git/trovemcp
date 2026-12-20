"""The revert of a write to a database goes to the database its row names by id.

A collection's name can move to another data source between a write and its
revert — a `[[sources]]` entry that takes the name, then a restart — so the
revert of a trash, a restore, a create or an update of a database reads the
database by the row's `target_id`, never by the collection's name. A database
that cannot be read by that id is refused, not looked for by name. Every name
and id is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from daemon import DS_MAIN, DS_OTHER, DS_PEOPLE, MAIN, OTHER, PEOPLE, Daemon
from fake_notion import FakeNotion, database_of
from test_write_admin import PROFILES_4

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
