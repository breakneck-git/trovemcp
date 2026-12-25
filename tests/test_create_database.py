"""`create_database` makes a database under a page: level admin over `*` or a
`page:<id>` up the parent's chain —
`pages` is pages outside databases, not a new collection. The new collection is
taken into Trove at once under the name discovery would give it, which the answer
returns: writing into it takes that name in the profile. No idempotency: a lost
answer is `outcome_unknown`. Its revert is `trash_database`, with that op's rights."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest
from daemon import Daemon, may_have_landed
from fake_notion import FakeNotion
from test_write_outside import CHILD, ROOT, STRAY, _id, outside_daemon  # noqa: F401 - fixtures

from trove import sources
from trove.sync import discover

ADMIN = f"""
[profiles.star_admin]
admin = ["*"]

[profiles.star_write]
write = ["*"]

[profiles.root_admin]
admin = ["page:{ROOT}"]

[profiles.pages_admin]
admin = ["pages"]
"""

PROPERTIES = {
    "Title": {"title": {}},
    "Author": {"rich_text": {}},
    "State": {"select": {"options": [{"name": "To read"}, {"name": "Read"}]}},
}


@pytest.fixture(name="d")
def admins_daemon(daemon: Daemon) -> Daemon:
    daemon.profiles_path.write_text(daemon.profiles_path.read_text() + ADMIN)
    return daemon


def make(d: Daemon, profile: str, parent: str = ROOT, title: str = "Reading list",
         **extra: object) -> dict:
    return d.call(op="create_database", profile=profile, parent={"page_id": parent},
                  title=title, properties=PROPERTIES, **extra)


def posted(d: Daemon) -> list[dict]:
    return [body for m, p, body, _h in d.requests()
            if m == "POST" and p == "/v1/databases"]


def test_a_database_is_made_under_a_page_and_taken_into_trove(d: Daemon) -> None:
    answer = make(d, "star_admin")

    assert answer["ok"] is True, answer
    (body,) = posted(d)
    assert body == {
        "parent": {"type": "page_id", "page_id": ROOT},
        "title": [{"type": "text", "text": {"content": "Reading list"}}],
        "initial_data_source": {"properties": PROPERTIES},
    }
    assert answer["collection"] == "reading_list"
    source = sources.named(d.conn, d.settings, "reading_list")
    assert source is not None
    (held,) = d.fake.database(answer["database"]["id"])["data_sources"]
    assert source.data_source_id == held["id"] == answer["data_source_id"]
    schema = json.loads(d.conn.execute(
        "SELECT schema_json FROM data_sources WHERE id = ?", (held["id"],)).fetchone()[0])
    assert set(schema["properties"]) == {"Title", "Author", "State"}
    assert answer["db_fresh"] is True
    (row,) = d.writes()
    assert (row["op"], row["state"], row["target_kind"], row["target_id"],
            row["collection"]) == ("create_database", "done", "database",
                                   answer["database"]["id"], "reading_list")


def test_a_name_taken_gets_the_tail_of_the_id(d: Daemon) -> None:
    """The name discovery gives (`collection_name`): example_db is taken."""
    answer = make(d, "star_admin", title="Example DB")

    assert answer["ok"] is True, answer
    assert answer["collection"].startswith("example_db_"), answer


@pytest.mark.parametrize("parent", [ROOT, CHILD])
def test_a_page_scope_makes_a_database_under_the_page_and_below(
    d: Daemon, parent: str
) -> None:
    assert make(d, "root_admin", parent=parent)["ok"] is True


@pytest.mark.parametrize(("profile", "parent"), [
    ("root_admin", STRAY),    # beside the page:<id>
    ("pages_admin", STRAY),   # `pages` is pages outside databases, not a new collection
    ("star_write", ROOT),     # write, not admin
])
def test_a_database_out_of_the_admin_area_is_not_made(
    d: Daemon, profile: str, parent: str
) -> None:
    answer = make(d, profile, parent=parent)

    assert answer["code"] == "forbidden", answer
    assert posted(d) == []
    (row,) = d.writes()
    assert row["state"] == "refused"


@pytest.mark.parametrize(("request_", "word"), [
    ({"parent": {"collection": "example_db"}}, "page_id"),
    ({"title": ""}, "title"),
    ({"title": 5}, "title"),
    ({"properties": ["Title"]}, "properties"),
    ({"database_type": "jobs"}, "database_type"),
])
def test_a_malformed_request_is_refused_before_any_request(
    d: Daemon, request_: dict, word: str
) -> None:
    request = {"op": "create_database", "profile": "star_admin",
               "parent": {"page_id": ROOT}, "title": "Reading list",
               "properties": PROPERTIES, **request_}

    answer = d.call(**request)

    assert answer["code"] == "invalid_value", answer
    assert word in answer["error"]
    assert d.since_mark() == []


def test_a_parent_trove_does_not_hold_is_unknown(d: Daemon) -> None:
    answer = make(d, "star_admin", parent=_id(999))

    assert answer["code"] == "unknown_collection", answer
    assert d.since_mark() == []


def test_a_dry_run_returns_the_request_and_makes_nothing(d: Daemon) -> None:
    answer = make(d, "star_admin", dry_run=True)

    assert list(answer) == ["ok", "dry_run", "write_id", "notion_request"]
    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert answer["notion_request"]["method"] == "POST"
    assert answer["notion_request"]["path"] == "/v1/databases"
    assert answer["notion_request"]["body"]["parent"] == {"type": "page_id", "page_id": ROOT}
    # The name waits for the id: a name taken gets the tail of it.
    assert "collection" not in answer
    assert posted(d) == []
    assert sources.named(d.conn, d.settings, "reading_list") is None


def test_a_lost_answer_is_outcome_unknown_and_not_sent_again(
    d: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/databases$", 503, times=1, method="POST", applied=True)

    answer = make(d, "star_admin")

    assert answer["code"] == "outcome_unknown", answer
    assert answer["error"].endswith(
        "see whether the database was made before making it again"), answer
    assert len(posted(d)) == 1
    (row,) = d.writes()
    assert row["state"] == "unknown"
    assert sources.named(d.conn, d.settings, "reading_list") is None


def test_the_revert_trashes_the_database(d: Daemon) -> None:
    made = make(d, "star_admin")

    answer = d.call(op="revert", profile="star_admin", write_id=made["write_id"])

    assert answer["ok"] is True, answer
    db_id = made["database"]["id"]
    assert d.fake.patches()[-1] == (f"/v1/databases/{db_id}", {"in_trash": True})
    assert d.fake.database(db_id)["in_trash"] is True
    assert d.writes()[0]["reverted_by"] == answer["write_id"]


def test_the_revert_takes_admin_on_the_new_collection(d: Daemon) -> None:
    """A revert has the rights of its reverse, trash_database — admin on the
    collection; a page:<id> does not cover a collection's rows nor name it."""
    made = make(d, "root_admin")
    assert made["ok"] is True, made

    answer = d.call(op="revert", profile="root_admin", write_id=made["write_id"])

    assert answer["code"] == "forbidden", answer
    assert d.fake.patches() == []


def test_the_profile_file_may_name_the_new_collection(d: Daemon, short_dir: Path) -> None:
    """The name the answer gives is a collection the profile file may name now."""
    made = make(d, "star_admin")
    d.profiles_path.write_text(d.profiles_path.read_text() + (
        f'\n[profiles.readers]\nwrite = ["{made["collection"]}"]\n'))

    answer = d.call(op="create_page", profile="readers",
                    parent={"collection": made["collection"]},
                    properties={"Title": "Dune", "State": "To read"})

    assert answer["ok"] is True, answer


# -- a partial answer -----------------------------------------------------------


def test_a_partial_answer_is_read_again(d: Daemon, fake: FakeNotion) -> None:
    """The answer may be {object, id} alone; the database is read for its
    data source."""
    fake.partial_database_answer = True

    answer = make(d, "star_admin")

    assert answer["ok"] is True, answer
    assert answer["collection"] == "reading_list"
    db_id = answer["database"]["id"]
    assert ("GET", f"/v1/databases/{db_id}") in d.since_mark()
    (held,) = fake.database(db_id)["data_sources"]
    assert answer["data_source_id"] == held["id"]


def test_a_database_made_by_a_partial_answer_and_not_read_since_may_have_landed(
    d: Daemon, fake: FakeNotion
) -> None:
    """Not `failed`: the call made again would make a second one."""
    fake.partial_database_answer = True
    fake.fail("^/v1/databases/", 403, times=9, method="GET")

    answer = make(d, "star_admin")

    assert len(posted(d)) == 1
    may_have_landed(answer)
    assert "see whether the database was made before making it again" in answer["error"], answer
    (row,) = d.writes()
    assert (row["state"], row["reason"]) == ("unknown", "outcome_unknown") and row["target_id"]
    refused = d.revert(row["id"], profile="star_admin")
    assert f"write {row['id']} is unknown: it may or may not have landed; look at the database" \
        in refused["error"], refused


def test_a_data_source_stored_keeps_its_name(d: Daemon) -> None:
    made = make(d, "star_admin")

    again = discover.adopt(d.conn, d.settings, made["data_source_id"], "Reading list")

    assert again == made["collection"] == "reading_list"
    count = d.conn.execute(
        "SELECT COUNT(*) FROM data_sources WHERE id = ?", (made["data_source_id"],)
    ).fetchone()[0]
    assert count == 1


def test_a_failure_after_the_database_is_made_ends_the_row_failed(
    d: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("the collection could not be taken in")

    monkeypatch.setattr(discover, "adopt", broken)
    may_have_landed(d.service.handle({"op": "create_database", "profile": "star_admin", "caller": "t",
                                      "parent": {"page_id": ROOT}, "title": "Reading list",
                                      "properties": PROPERTIES}, os.getuid()))

    assert len(posted(d)) == 1
    (row,) = d.writes()
    assert row["state"] == "failed" and row["reason"] == "after the write landed: RuntimeError"


def test_two_data_sources_of_one_title_get_two_names(
    d: Daemon, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name is chosen and stored under the writer's lock: another thread that
    takes in a data source of the same title meanwhile waits, then takes the next
    name, never the same one (UNIQUE data_sources.collection)."""
    other_ds = _id(900)
    choose = sources.collection_name
    names: dict[str, str] = {}
    errors: list[sqlite3.Error] = []
    racers: list[threading.Thread] = []

    def other() -> None:
        try:
            names["other"] = discover.adopt(d.conn, d.settings, other_ds, "Twin")
        except sqlite3.Error as exc:
            errors.append(exc)

    def in_the_window(title: str, ds_id: str, taken: Any) -> str:
        name = choose(title, ds_id, taken)
        if ds_id != other_ds:
            racers.append(threading.Thread(target=other))
            racers[0].start()
            racers[0].join(timeout=0.5)  # with the lock held it waits, past this
        return name

    monkeypatch.setattr(discover, "collection_name", in_the_window)
    names["mine"] = discover.adopt(d.conn, d.settings, _id(901), "Twin")
    racers[0].join(timeout=5)

    assert errors == []
    assert names["mine"] == "twin"
    assert names["other"].startswith("twin_")
