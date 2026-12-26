"""A day in any spelling of ISO 8601 is written as that day, and a value longer than Notion
takes is refused before it is sent.
Notion is the fake on 127.0.0.1; every id, name and value is invented."""

from __future__ import annotations

from typing import Any

import pytest
from daemon import DS_MAIN, MAIN, NOW, Daemon
from fake_notion import FakeNotion
from support import NOTION_VERSION
from test_check_on_read import add_field
from test_write_create import create, daemon  # noqa: F401

from trove.notion import NotionClient
from trove.sync import passes
from trove.write_base import Refused
from trove.write_values import plan

EMOJI = "\U0001f600"  # two UTF-16 units


def write(d: Daemon, op: str, properties: dict, **request: Any) -> dict:
    """The properties in a page made with them, or in an update of one made before."""
    if op == "create_page":
        return create(d, properties={"Name": "Mine", **properties}, **request)
    page = create(d, properties={"Name": "Mine"})["id"]
    return d.call(op=op, profile="editor", page_id=page, expected_version=d.version(page),
                  properties=properties, **request)


def held(fake: FakeNotion, answer: dict, name: str) -> object:
    prop = fake.page(answer["page"]["id"])["properties"][name]
    return prop[prop["type"]]


def test_the_fake_keeps_what_is_not_spelled_as_a_day_as_live_notion_does(
    fake: FakeNotion
) -> None:
    client = NotionClient("secret-xyz", version=NOTION_VERSION, base_url=fake.base_url)
    page = client.create_page({"parent": {"data_source_id": DS_MAIN}, "properties": {
        "Due": {"date": {"start": "20260115", "end": "2026-01-16"}}}})

    assert page["properties"]["Due"]["date"] == {
        "start": "2026-01-15T00:00:00.000+00:00", "end": "2026-01-16", "time_zone": None}


@pytest.mark.parametrize("op", ["create_page", "update_page"])
@pytest.mark.parametrize(("said", "day"), [
    ("20260115", "2026-01-15"), ("2026-W03-4", "2026-01-15"), ("2026W034", "2026-01-15"),
    ("2026-01-15", "2026-01-15"),
])
def test_a_day_in_any_spelling_is_written_as_the_day(
    daemon: Daemon, fake: FakeNotion, op: str, said: str, day: str  # noqa: F811
) -> None:
    answer = write(daemon, op, {"Due": {"start": said, "end": said}})

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    assert held(fake, answer, "Due") == {"start": day, "end": day, "time_zone": None}
    assert (answer["page"]["Due"]["start"], answer["page"]["Due"]["end"]) == (day, day)


@pytest.mark.parametrize("op", ["create_page", "update_page"])
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("due", [
    {"start": "2026-W03"}, {"start": "2026W03"}, {"start": "2026-W03T09:00"},
    {"start": "2026-W03-09:00"},
    {"start": "2026-01-05", "end": "2026-W03"},
], ids=lambda due: " to ".join(due.values()))
def test_a_week_with_no_day_is_refused_not_written_as_its_monday(
    daemon: Daemon, fake: FakeNotion, op: str, dry_run: bool, due: dict  # noqa: F811
) -> None:
    answer = write(daemon, op, {"Due": due}, dry_run=dry_run)

    assert (answer["ok"], answer["code"]) == (False, "invalid_value"), answer
    assert "Due" in answer["error"] and "an ISO 8601 date" in answer["error"], answer
    assert "not a week" in answer["error"], answer
    assert fake.patches() == [] and len(fake.posts()) == (op == "update_page")


@pytest.mark.parametrize("said", ["2026-W03T09:00:00Z", "2026W03T090000Z"])
def test_a_verification_from_a_week_with_no_day_is_refused(said: str) -> None:
    prop = {"id": "echk", "name": "Check", "type": "verification", "verification": {}}

    for date in ({"start": said}, {"start": "2026-01-05T09:00:00Z", "end": said}):
        with pytest.raises(Refused, match="Check .*not a week") as refused:
            plan(prop, {"state": "verified", "date": date})
        assert refused.value.code == "invalid_value"
    planned = plan(prop, {"state": "verified", "date": {"start": "2026-W03-4T09:00:00Z"}})
    assert planned.api["date"] == {"start": "2026-W03-4T09:00:00Z"}


@pytest.mark.parametrize("said", ["2026-01-15 09:00", "20260115T090000Z",
                                  "2026-01-15T09:00:00+02:00"])
def test_a_moment_is_sent_as_given(said: str) -> None:
    prop = {"id": "edue", "name": "Due", "type": "date", "date": {}}

    planned = plan(prop, {"start": said})

    assert planned.api == {"start": said}
    assert planned.flat == {"start": said, "end": None, "time_zone": None}


def test_a_day_whose_answer_was_lost_is_known_as_written(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    page = create(daemon, properties={"Name": "Mine"})["id"]
    fake.fail(f"/v1/pages/{page}$", 503, times=1, method="PATCH", applied=True)

    answer = daemon.call(op="update_page", profile="editor", page_id=page,
                         expected_version=daemon.version(page),
                         properties={"Due": {"start": "20260115"}})

    assert answer["ok"] is True, answer
    assert len([r for r in fake.requests if r[0] == "PATCH"]) == 1


LINKED = "https://files.example.org/plan.pdf"


@pytest.mark.parametrize("op", ["create_page", "update_page"])
@pytest.mark.parametrize("kind", ["email", "phone_number", "files"])
@pytest.mark.parametrize("start", ["", EMOJI], ids=["letters", "an emoji"])
def test_a_value_longer_than_notion_takes_is_refused_before_it_is_sent(
    daemon: Daemon, fake: FakeNotion, op: str, kind: str, start: str  # noqa: F811
) -> None:
    add_field(fake, "Term", kind=kind)

    def value(more: int) -> object:
        said = start + "1" * (100 - 2 * len(start) + more)
        return [{"name": said, "url": LINKED}] if kind == "files" else said

    taken = write(daemon, op, {"Term": value(0)})
    assert taken["ok"] is True and "not_as_asked" not in taken, taken
    sent = len(fake.posts()) + len(fake.patches())
    made = op == "update_page"  # the page the update is of

    for dry_run in (True, False):
        answer = write(daemon, op, {"Term": value(1)}, dry_run=dry_run)
        sent += made
        assert (answer["ok"], answer["code"]) == (False, "invalid_value"), answer
        assert "Term" in answer["error"] and "at most 100 characters" in answer["error"], answer
        assert "an emoji counted as two" in answer["error"], answer
    assert len(fake.posts()) + len(fake.patches()) == sent


@pytest.mark.parametrize("kind", ["email", "phone_number", "files"])
def test_a_longer_value_a_page_holds_already_does_not_stop_a_revert(
    daemon: Daemon, fake: FakeNotion, kind: str  # noqa: F811
) -> None:
    """The revert of another field leaves it, and one of its own sends it as it was: whether
    Notion takes it back is told by Notion."""
    add_field(fake, "Term", kind=kind)
    page = create(daemon, properties={"Name": "Mine"})["id"]
    long: object = "1" * 101
    if kind == "files":
        long = [{"name": long, "type": "external", "external": {"url": LINKED}}]
    fake.page(page)["properties"]["Term"] = {"id": "enew", "type": kind, kind: long}
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, NOW)

    def update(properties: dict) -> dict:
        answer = daemon.call(op="update_page", profile="editor", page_id=page,
                             expected_version=daemon.version(page), properties=properties)
        assert answer["ok"] is True, answer
        return answer

    first = update({"Notes": "new"})
    back = daemon.call(op="revert", profile="editor", write_id=first["write_id"])
    assert back["ok"] is True, back
    assert held(fake, back, "Term") == long

    other = [{"name": "a.pdf", "url": LINKED}] if kind == "files" else "1"
    second = update({"Term": other})
    back = daemon.call(op="revert", profile="editor", write_id=second["write_id"])
    assert back["code"] == "notion_error" and "instead was `101`" in back["error"], back
