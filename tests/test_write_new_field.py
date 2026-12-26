"""A write of a property or an option made in Notion since the last full pass: Trove reads
the schema of the collection once before it says there is none."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from daemon import DS_MAIN, P1, Daemon
from fake_notion import FakeNotion
from test_check_on_read import add_field, edit
from test_write_create import age

from trove.catalog import Catalog
from trove.settings import Settings, SyncSettings
from trove.sync.write_journal import trim_past_keep
from trove.write_protocol import WRITE_VALUE_CHARS_MAX

SCHEMA = ("GET", f"/v1/data_sources/{DS_MAIN}")


def update(d: Daemon, properties: dict, **more: Any) -> dict:
    return d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                  properties=properties, **more)


def create(d: Daemon, properties: dict, **more: Any) -> dict:
    return d.call(op="create_page", profile="editor", parent={"collection": "example_db"},
                  properties=properties, **more)


def forget_field(d: Daemon, name: str) -> None:
    """The schema Trove holds as before the field was read."""
    (raw,) = d.conn.execute("SELECT schema_json FROM data_sources WHERE id = ?",
                            (DS_MAIN,)).fetchone()
    schema = json.loads(raw)
    del schema["properties"][name]
    with d.conn:
        d.conn.execute("UPDATE data_sources SET schema_json = ? WHERE id = ?",
                       (json.dumps(schema), DS_MAIN))


BOTH = pytest.mark.parametrize("write", [update, create])
Write = Callable[..., dict]


def rename_field(d: Daemon, fake: FakeNotion, name: str, to: str) -> None:
    """The property renamed in Notion, and the schema Trove holds read since."""
    held = fake.source(DS_MAIN)["properties"]
    held[to] = {**held.pop(name), "name": to}
    read_schema(d, fake)


def read_schema(d: Daemon, fake: FakeNotion) -> None:
    """The schema Trove holds as Notion has it now."""
    with d.conn:
        d.conn.execute("UPDATE data_sources SET schema_json = ? WHERE id = ?",
                       (json.dumps(fake.source(DS_MAIN)), DS_MAIN))


def add_option(fake: FakeNotion, name: str) -> None:
    """A person gives the select one more option."""
    fake.source(DS_MAIN)["properties"]["Status"]["select"]["options"].append(
        {"id": "onew", "name": name, "color": "red"})


@BOTH
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_property_added_in_notion_is_written(
    daemon: Daemon, fake: FakeNotion, write: Write, dry_run: bool
) -> None:
    add_field(fake, "Term")

    answer = write(daemon, {"Term": 7}, dry_run=dry_run)

    assert answer["ok"] is True, answer
    assert daemon.since_mark().count(SCHEMA) == 1
    assert len(fake.patches() + fake.posts()) == (0 if dry_run else 1)
    if not dry_run:
        assert daemon.props(answer["page"]["id"])["enew"]["number"] == 7
        assert answer["page"]["Term"] == 7


@BOTH
@pytest.mark.parametrize("dry_run", [False, True])
def test_a_character_notion_leaves_out_of_a_text_added_in_notion_is_said(
    daemon: Daemon, fake: FakeNotion, write: Write, dry_run: bool
) -> None:
    """The property named by its id."""
    add_field(fake, "Term", kind="rich_text")

    answer = write(daemon, {"enew": "a\u200bb"}, dry_run=dry_run)

    assert answer["ok"] is True, answer
    assert answer["warning"] == ("Term: U+200B: not kept, for Notion leaves such a character "
                                 "out of a text")


@pytest.mark.parametrize("first", ["the same", "another"])
def test_a_character_left_out_of_a_text_added_in_notion_is_said_by_a_retry(
    daemon: Daemon, fake: FakeNotion, first: str
) -> None:
    """A create that did not land, made by the retry with its key, once the property is in
    Notion: the same request, refused before by the schema of then, or another."""
    asked = {"Name": "Other", "Term": "a\u200bb"}
    if first == "the same":
        add_field(fake, "Term", kind="rich_text")
    fake.fail("^/v1/pages$", 503, times=1, method="POST")
    lost = create(daemon, asked if first == "the same" else {"Name": "Today"},
                  idempotency_key="k-term")
    assert lost["code"] == "outcome_unknown", lost
    age(daemon, lost["write_id"], 3600)
    if first == "the same":
        forget_field(daemon, "Term")
    else:
        add_field(fake, "Term", kind="rich_text")

    again = create(daemon, asked, idempotency_key="k-term")

    assert again["ok"] is True and again["page"]["Term"] == "ab", again
    assert "input_differed" not in again
    assert again.get("warning") == ("Term: U+200B: not kept, for Notion leaves such a "
                                    "character out of a text")


LEFT = "Term: U+200B: not kept, for Notion leaves such a character out of a text"


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("answered", ["done", "found by a look"])
def test_a_create_done_says_again_what_it_said_though_the_field_is_renamed(
    daemon: Daemon, fake: FakeNotion, answered: str, dry_run: bool
) -> None:
    add_field(fake, "Term", kind="rich_text")
    asked: dict[str, Any] = {"properties": {"Name": "Other", "Term": "a\u200bb"}, "body": "c\u200bd",
             "idempotency_key": "k-term"}
    if answered == "found by a look":
        fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    first = create(daemon, **asked)
    assert first["ok"] is True and first["warning"].startswith(f"{LEFT}; body line 1: "), first
    rename_field(daemon, fake, "Term", "Period")

    again = create(daemon, **asked, dry_run=dry_run)

    assert again["ok"] is True and again["created"] is False, again
    assert again.get("warning") == first["warning"], again
    assert len(fake.posts()) == 1


def test_a_lost_create_done_by_its_retry_says_again_what_the_retry_said(
    daemon: Daemon, fake: FakeNotion
) -> None:
    add_field(fake, "Term", kind="rich_text")
    asked: dict[str, Any] = {"properties": {"Name": "Other", "Term": "a\u200bb"},
                             "body": "c\u200bd", "idempotency_key": "k-term"}
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail("/query$", 503, times=99, method="POST")
    lost = create(daemon, **asked)
    assert lost["code"] == "outcome_unknown", lost
    fake.clear_failures()
    found = create(daemon, **asked)
    assert found["ok"] is True and found["created"] is False, found
    assert found["warning"].startswith(f"{LEFT}; body line 1: "), found
    rename_field(daemon, fake, "Term", "Period")

    again = create(daemon, **asked)

    assert again["ok"] is True and again.get("warning") == found["warning"], again


def test_a_create_that_said_much_is_listed_with_what_it_wrote(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The row keeps what the answer said, the first ten and how many more."""
    asked: dict[str, Any] = {"properties": {"Name": "Other"}, "idempotency_key": "k-much",
                             "body": "\n\n".join(["a\u200bb"] * 90)}
    first = create(daemon, **asked)
    assert first["ok"] is True, first
    assert first["warning"].endswith("; and 80 more such changes"), first
    settings = Settings(sync=SyncSettings(), host=daemon.settings.host,
                        sources=daemon.settings.sources)

    (row,) = Catalog(settings, now=lambda: datetime.now(UTC)).answer().writes(
        None, None, None, 10, value_chars=WRITE_VALUE_CHARS_MAX)

    assert row["after"] is not None and row["after"]["body"] == len(asked["body"]), row
    assert create(daemon, **asked)["warning"] == first["warning"]


def test_a_create_that_said_nothing_says_nothing_again_whatever_has_the_name_of_its_field(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The name of an option is kept as sent, a text would not be."""
    add_option(fake, "a\u200bb")
    asked: dict[str, Any] = {"properties": {"Name": "Other", "Status": "a\u200bb"}, "idempotency_key": "k-term"}
    first = create(daemon, **asked)
    assert first["ok"] is True and "warning" not in first, first
    rename_field(daemon, fake, "Status", "State")
    add_field(fake, "Status", kind="rich_text")
    read_schema(daemon, fake)

    again = create(daemon, **asked)

    assert again["ok"] is True and "warning" not in again, again


@pytest.mark.parametrize("row", ["of a version before", "past its keep"])
def test_a_create_whose_row_does_not_keep_what_was_said_tells_it_by_the_request(
    daemon: Daemon, fake: FakeNotion, row: str
) -> None:
    add_field(fake, "Term", kind="rich_text")
    asked: dict[str, Any] = {"properties": {"Name": "Other", "Term": "a\u200bb"}, "idempotency_key": "k-term"}
    first = create(daemon, **asked)
    assert first["ok"] is True, first
    if row == "past its keep":
        assert trim_past_keep(daemon.conn, "9999", "2026-01-15T00:00:00.000Z") == 1
    else:
        with daemon.conn:
            daemon.conn.execute("UPDATE writes SET after_json = json_remove(after_json, '$.told') "
                                "WHERE id = ?", (first["write_id"],))
    assert "told" not in json.loads(daemon.writes()[-1]["after_json"])

    again = create(daemon, **asked)

    assert again["ok"] is True and again["warning"] == first["warning"] == LEFT, again


def test_a_create_found_for_another_request_tells_its_own_request_what_was_not_kept(
    daemon: Daemon, fake: FakeNotion
) -> None:
    asked: dict[str, Any] = {"properties": {"Name": "Other"}, "body": "c\u200bd", "idempotency_key": "k-term"}
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    fake.fail("/query$", 503, times=99, method="POST")
    lost = create(daemon, **asked)
    assert lost["code"] == "outcome_unknown", lost
    fake.clear_failures()
    age(daemon, lost["write_id"], 61)
    other = create(daemon, {"Name": "Another"}, idempotency_key="k-term")
    assert other["ok"] is True and other["input_differed"] is True, other
    assert "warning" not in other, other

    again = create(daemon, **asked)

    assert again["ok"] is True and "body line 1: U+200B" in again.get("warning", ""), again


@BOTH
def test_an_option_added_in_notion_is_written_as_one_it_has(
    daemon: Daemon, fake: FakeNotion, write: Write
) -> None:
    add_option(fake, "Gamma")

    answer = write(daemon, {"Status": "gamma"})

    assert answer["ok"] is True, answer
    assert answer["page"]["Status"] == "Gamma"
    assert "options_created" not in answer


@BOTH
@pytest.mark.parametrize(("properties", "code"), [
    ({"Nope": 1}, "unknown_property"), ({"Status": "Gamma"}, "unknown_option")])
def test_what_notion_lacks_too_is_refused_after_one_look(
    daemon: Daemon, fake: FakeNotion, write: Write, properties: dict, code: str
) -> None:
    answer = write(daemon, properties)

    assert (answer["ok"], answer["code"]) == (False, code), answer
    assert daemon.since_mark().count(SCHEMA) == 1
    assert fake.patches() + fake.posts() == []


@BOTH
@pytest.mark.parametrize("how", ["500", "in the trash"])
def test_a_schema_that_cannot_be_read_leaves_the_refusal(
    daemon: Daemon, fake: FakeNotion, write: Write, how: str
) -> None:
    add_field(fake, "Term")
    if how == "in the trash":
        fake.source(DS_MAIN)["in_trash"] = True
    else:
        fake.fail(rf"^{SCHEMA[1]}$", int(how), times=10, method="GET")

    answer = write(daemon, {"Term": 7})

    assert (answer["ok"], answer["code"]) == (False, "unknown_property"), answer
    assert fake.patches() + fake.posts() == []


@BOTH
def test_another_refusal_reads_no_schema(
    daemon: Daemon, fake: FakeNotion, write: Write
) -> None:
    assert write(daemon, {"Amount": "many"})["code"] == "invalid_value"
    assert write(daemon, {"Total": 3})["code"] == "read_only_property"

    assert SCHEMA not in daemon.since_mark()


def test_an_edit_made_while_the_schema_is_read_is_not_written_over(
    daemon: Daemon, fake: FakeNotion
) -> None:
    add_field(fake, "Term")
    version = daemon.version(P1)
    fake.fail(rf"^{SCHEMA[1]}$", 200, times=1, method="GET",
              raw=json.dumps(fake.source(DS_MAIN)).encode(), then=lambda: edit(fake, 41))

    answer = daemon.call(profile="editor", page_id=P1, expected_version=version,
                         properties={"Term": 7})

    assert answer["code"] == "version_conflict", answer
    assert daemon.writes()[-1]["state"] == "refused"
    assert fake.patches() == []
