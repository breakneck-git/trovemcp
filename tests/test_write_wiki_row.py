"""A row of a wiki database is a row of its collection to the check of a write.

Notion gives a page of a wiki database the parent `{"type": "database_id"}` —
the database, not its data source — where a row of any other database names its
data source. The write is held to the profile's level on the collection Trove
syncs of that database, as for any row: neither refused as a page outside
databases nor taken for a page moved since.

The daemon is the one of `test_write_move`. Every id, name and value is invented.
"""

from __future__ import annotations

import pytest
from fake_notion import FakeNotion, database_of
from test_write_daemon import DS_MAIN, DS_OTHER, P2, Daemon
from test_write_live_place import _asked, _sent
from test_write_move import FOLDER, move_daemon, to_other  # noqa: F401 - fixtures

NOT_SYNCED = "00000000-0000-4000-8000-0000000000e9"
WIKI_ROW = {"type": "database_id", "database_id": database_of(DS_MAIN)}

OPS = ["trash_page", "update_page", "append_body", "replace_body", "add_comment",
       "apply_template"]


@pytest.mark.parametrize("op", OPS)
def test_a_wiki_row_is_written_by_a_profile_that_holds_its_collection(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    asked = _asked(daemon, op)
    fake.set_parent(P2, WIKI_ROW)

    answer = daemon.call(op=op, profile="old_only", page_id=P2, **asked)

    assert answer["ok"] is True, answer
    assert daemon.writes()[-1]["state"] == "done"


def test_a_wiki_row_is_moved_by_a_profile_that_holds_both_collections(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.set_parent(P2, WIKI_ROW)

    answer = daemon.call(op="move_page", profile="writes_there", page_id=P2,
                         parent={"collection": "other_db"})

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert "other_db" in answer["error"]

    answer = daemon.call(op="move_page", profile="mover", page_id=P2,
                         parent={"collection": "other_db"})

    assert answer["ok"] is True, answer
    assert answer["moved"] == {"from": {"collection": "example_db"},
                               "to": {"collection": "other_db"}}


@pytest.mark.parametrize("op", ["trash_page", "update_page", "move_page"])
def test_a_wiki_row_is_refused_by_name_of_its_collection_without_it(
    daemon: Daemon, fake: FakeNotion, op: str
) -> None:
    """A profile that holds pages outside databases, not the collection, has
    nothing on the row: refused naming the collection, nothing sent."""
    asked = ({"parent": {"collection": "other_db"}} if op == "move_page"
             else _asked(daemon, op))
    fake.set_parent(P2, WIKI_ROW)
    daemon.profiles_path.write_text(daemon.profiles_path.read_text() + """
[profiles.pages_only]
admin = ["pages", "other_db"]
""")
    daemon.mark = len(fake.requests)

    answer = daemon.call(op=op, profile="pages_only", page_id=P2, **asked)

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert "example_db" in answer["error"]
    assert _sent(daemon, fake) == []


def test_a_wiki_row_of_another_collection_since_is_not_written(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The row is in the database of `other_db` now: a profile without it is
    refused, one with it waits for the sync — as for a row named by its data source."""
    fake.set_parent(P2, {"type": "database_id", "database_id": database_of(DS_OTHER)})
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="trash_page", profile="old_only", page_id=P2)
    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert "other_db" in answer["error"]

    answer = daemon.call(op="trash_page", profile="mover", page_id=P2)
    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert "wait for the sync" in answer["error"]
    assert _sent(daemon, fake) == []


@pytest.mark.parametrize("parent", [
    {"type": "page_id", "page_id": FOLDER},
    {"type": "database_id", "database_id": "00000000-0000-4000-8000-00000000d0d0"},
], ids=["under a page", "a database Trove syncs nothing of"])
def test_a_row_notion_puts_outside_the_collections_is_refused_saying_so(
    daemon: Daemon, fake: FakeNotion, parent: dict
) -> None:
    """Notion has the row Trove holds in a collection where Trove tells no
    collection: a profile that holds that collection alone is refused, and told
    where Trove holds the row and where Notion has it, not only that it holds no
    pages outside databases."""
    fake.set_parent(P2, parent)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="trash_page", profile="old_only", page_id=P2)

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert "in collection 'example_db'" in answer["error"]
    assert parent[parent["type"]] in answer["error"]
    assert _sent(daemon, fake) == []


@pytest.mark.parametrize("two", [False, True], ids=["under a page",
                                               "a database of two data sources"])
def test_a_revert_of_a_move_names_no_collection_the_profile_does_not_hold(
    daemon: Daemon, fake: FakeNotion, two: bool
) -> None:
    """A revert of a move takes the level where Notion has the page, not where
    Trove holds it: a profile refused there is not told the collection Trove holds
    the row in, nor where Notion has it, unless it holds that collection."""
    moved = to_other(daemon)
    assert moved["ok"] is True, moved
    if two:
        fake.add_source(NOT_SYNCED, {"properties": {}}, database_id=database_of(DS_OTHER))
        parent = {"type": "database_id", "database_id": database_of(DS_OTHER)}
    else:
        parent = {"type": "page_id", "page_id": FOLDER}
    fake.set_parent(P2, parent)
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="revert", profile="old_only", write_id=moved["write_id"])

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert "other_db" not in answer["error"], answer
    assert parent[parent["type"]] not in answer["error"], answer
    assert _sent(daemon, fake) == []


def test_a_row_of_a_database_of_two_data_sources_is_no_row_of_a_collection(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A database parent tells the row's data source only where the database has
    one: of two, the row may be in the one Trove does not sync, and no profile's
    collection holds it."""
    fake.add_source(NOT_SYNCED, {"properties": {}}, database_id=database_of(DS_MAIN))
    fake.set_parent(P2, WIKI_ROW)

    answer = daemon.call(op="trash_page", profile="old_only", page_id=P2)

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert _sent(daemon, fake) == []


def test_a_row_of_a_database_of_two_synced_data_sources_is_no_row_of_either(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.database(database_of(DS_MAIN))["data_sources"].append({"id": DS_OTHER, "name": ""})
    fake.set_parent(P2, WIKI_ROW)

    answer = daemon.call(op="trash_page", profile="mover", page_id=P2)

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert _sent(daemon, fake) == []


def test_a_row_named_by_its_data_source_reads_no_database(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Notion names a row of any other database by its data source and its
    database both: the write reads the page alone."""
    fake.set_parent(P2, {"type": "data_source_id", "data_source_id": DS_MAIN,
                         "database_id": database_of(DS_MAIN)})
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="trash_page", profile="old_only", page_id=P2)

    assert answer["ok"] is True, answer
    assert [p for m, p, _b, _h in fake.requests[daemon.mark:]
            if m == "GET" and p.startswith("/v1/databases/")] == []
