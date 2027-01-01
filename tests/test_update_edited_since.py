"""A field an update_page or a revert wrote, edited by a person before the page was read after
the write: `not_as_asked` names it, `diff` tells what was asked, and the revert of the write is
refused `version_conflict`, with nothing sent. A value nobody edited is not named, in whatever
form Notion keeps it: a relation shows none of its pages in the trash.

Notion is the fake on 127.0.0.1; every id and value is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest
from daemon import (
    DS_MAIN,
    DS_PEOPLE,
    MAIN,
    P1,
    Daemon,
    main_schema,
    page_id,
    person_page,
    text,
)
from fake_notion import FakeNotion
from test_revert_properties import STAGES
from test_write_create import (  # noqa: F401 - `daemon` is a fixture
    age,
    create,
    created_ids,
    daemon,
)

from trove import db, write_protocol
from trove.flatten import flatten_value
from trove.notion import REQUEST_S
from trove.sync import passes
from trove.write_values import RELATION_MAX

THEIRS = page_id(999)
OURS = [page_id(200 + i) for i in range(30)]
# A value that takes each kind out again, for a revert to put back.
OUT: dict[str, Any] = {"Name": "x", "Notes": "x", "Done": False, "Labels": [], "Owner": [],
                       "Who": [], "Files": []}


def _props(fake: FakeNotion) -> dict[str, Any]:
    props: dict[str, Any] = fake.page(P1)["properties"]
    return props


def _update(d: Daemon, **properties: Any) -> dict:
    return d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                  properties=properties)


def _once_written(fake: FakeNotion, then: Callable[[], object], path: str = "") -> list[bool]:
    """`then` right before the first GET after the next PATCH whose path holds `path`; what is
    filled once it ran."""
    before = len(fake.patches())
    ran: list[bool] = []

    def hook() -> None:
        if not ran and len(fake.patches()) > before and path in fake.requests[-1][1]:
            ran.append(True)
            then()

    fake.slow("GET", hook)
    return ran


def _written(d: Daemon, fake: FakeNotion, by: str, name: str, value: Any,
             then: Callable[[], object], path: str = "") -> dict:
    """The answer of a write that leaves `value` in the field, `then` right after it: of an
    update_page, or of the revert of one that took the value out."""
    taken_out = 0
    if by == "revert":
        first = _update(d, **{name: value})
        assert first["ok"] is True and "not_as_asked" not in first, first
        out = _update(d, **{name: OUT.get(name)})
        assert out["ok"] is True and "not_as_asked" not in out, out
        taken_out = out["write_id"]
    ran = _once_written(fake, then, path)
    answer = d.revert(taken_out) if by == "revert" else _update(d, **{name: value})
    assert ran, "nobody edited"
    assert answer["ok"] is True, answer
    return answer


def _stays(d: Daemon, fake: FakeNotion, answer: dict, *names: str) -> None:
    """Its fields `names` are not as asked, and its revert sends nothing and says how to go
    on."""
    assert answer.get("not_as_asked") == list(names), answer
    (row,) = [w for w in d.writes() if w["id"] == answer["write_id"]]
    assert json.loads(row["after_json"])["not_as_asked"] == list(names)
    d.mark = len(fake.requests)
    for dry in (True, False):
        refused = d.revert(answer["write_id"], dry_run=dry)
        assert refused.get("code") == "version_conflict", refused
        assert f": {', '.join(names)} held another value than write " in refused["error"]
        assert f"update_page page_id={P1}" in refused["error"]
    assert d.sent() == []


BY = pytest.mark.parametrize("by", ["update_page", "revert"])
LOST = pytest.mark.parametrize("lost", [False, True], ids=["answered", "lost"])


def _loses(fake: FakeNotion, lost: bool) -> None:
    if lost:
        fake.fail(f"^/v1/pages/{P1}$", 502, times=1, method="PATCH", applied=True)


@BY
@pytest.mark.parametrize(("name", "value", "theirs"), [
    ("Name", "Ours", {"title": text("Theirs")}),
    ("Notes", "ours", {"rich_text": text("ours", bold=True)}),
    ("Amount", 5, {"number": 77}),
    ("Done", True, {"checkbox": False}),
    ("Site", "https://example.com/a", {"url": "https://example.com/b"}),
    ("Status", "Beta", {"select": {"id": "opt-a", "name": "Alpha", "color": "red"}}),
    ("Labels", ["x"], {"multi_select": []}),
    ("Labels", ["x"], {"multi_select": [{"id": "t1", "name": "x", "color": "red"},
                                        {"id": "t9", "name": "theirs", "color": "red"}]}),
    ("Due", {"start": "2026-11-01", "end": None, "time_zone": None},
     {"date": {"start": "2026-11-02", "end": None, "time_zone": None}}),
    ("Owner", OURS[:1], {"relation": [{"id": OURS[0]}, {"id": THEIRS}]}),
    ("Who", OURS[:1], {"people": []}),
    ("Files", [{"name": "a", "url": "https://example.com/a"}], {"files": []}),
])
def test_a_field_edited_before_the_page_was_read_is_not_taken_for_the_one_written(
    daemon: Daemon, fake: FakeNotion, by: str, name: str, value: Any, theirs: dict  # noqa: F811
) -> None:
    answer = _written(daemon, fake, by, name, value, lambda: _props(fake)[name].update(theirs))

    assert answer["diff"][name][1] == value
    assert answer["page"][name] != value or name == "Notes"  # the words are the same
    assert answer["version"] == daemon.version(P1)
    _stays(daemon, fake, answer, name)
    ((kind, held),) = theirs.items()
    assert _props(fake)[name][kind] == held


@BY
@pytest.mark.parametrize("unread", [False, True], ids=["the page read", "the page not read"])
@pytest.mark.parametrize(("name", "kind"), [("Owner", "relation"), ("Who", "people")])
def test_a_long_list_edited_before_its_rest_was_read_is_not_taken_for_the_one_written(
    daemon: Daemon, fake: FakeNotion, by: str, name: str, kind: str, unread: bool  # noqa: F811
) -> None:
    """Its page comes with the first 25: in the PATCH's own answer too, where the page could
    not be read after it."""
    fake.cut_long_lists()

    def edit() -> None:
        _props(fake)[name][kind].append({"id": THEIRS})
        if unread:
            fake.fail(f"^/v1/pages/{P1}$", 500, times=20, method="GET")

    answer = _written(daemon, fake, by, name, OURS, edit, "" if unread else "/properties/")
    fake.clear_failures()

    assert answer["diff"][name][1] == OURS
    _stays(daemon, fake, answer, name)
    assert [x["id"] for x in _props(fake)[name][kind]] == [*OURS, THEIRS]


@BY
@pytest.mark.parametrize("lost", [False, True], ids=["answered", "lost"])
@pytest.mark.parametrize(("name", "value"), [
    ("Amount", 2**53 + 1), ("Amount", 2**63),
    ("Due", {"start": "2026-11-01T10:20:33+02:00", "end": "2026-11-01T11:20:59.999Z"}),
    ("Due", {"start": "2026-11-01T10:20:33", "time_zone": "Europe/Paris"}),
    ("Due", {"start": "2026-11-01", "end": "2026-11-03T10:00:00+02:00"}),
    ("Due", {"start": "2026-11-01T10:00:00+02:00", "end": "2026-11-03"}),
    ("Files", [{"name": name, "url": f"https://example.com/{path}"}
               for name, path in ("a1", "b2", "a1", "a3")]),
])
def test_a_value_in_the_form_notion_keeps_it_in_is_the_one_written(
    daemon: Daemon, fake: FakeNotion, by: str, name: str, value: Any, lost: bool  # noqa: F811
) -> None:
    def write(value: Any) -> dict:
        if lost:
            fake.fail(f"^/v1/pages/{P1}$", 502, times=1, method="PATCH", applied=True)
        answer = _update(daemon, **{name: value})
        assert answer["ok"] is True and "not_as_asked" not in answer, answer
        return answer

    answer = write(value)
    if by == "revert":
        out = write(OUT.get(name))
        fake.clear_failures()
        answer = daemon.revert(out["write_id"])
        assert answer["ok"] is True and "not_as_asked" not in answer, answer
    kept = flatten_value(_props(fake)[name])
    assert answer["diff"][name][1] == kept != value
    if name == "Files":
        assert kept == [value[0], value[1], value[3]]
    assert daemon.revert(answer["write_id"])["ok"] is True


@BY
@LOST
@pytest.mark.parametrize(("start", "end", "sent"), [
    ("2026-11-01T10:00:00+02:00", "2026-11-01T11:00:00-05:00", "2026-11-01T18:00:00+02:00"),
    ("2026-11-01T10:00:00", "2026-11-01T18:00:00+02:00", "2026-11-01T16:00:00+00:00"),
    # As a range written with a zone is read where the clocks change in between.
    ("2026-10-24T10:00:00.000+02:00", "2026-10-26T10:00:00.000+01:00",
     "2026-10-26T11:00:00+02:00"),
])
def test_the_end_of_a_range_is_the_moment_asked_whatever_its_offset(
    daemon: Daemon, fake: FakeNotion, by: str, lost: bool, start: str, end: str,  # noqa: F811
    sent: str
) -> None:
    """Notion keeps one offset for both, that of the start, and the hours of the end."""
    due = {"start": start, "end": end}
    if by == "revert":
        _props(fake)["Due"]["date"] = {**due, "time_zone": None}
        passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, db.utc_now())
        out = _update(daemon, Due=None)["write_id"]
    _loses(fake, lost)

    answer = daemon.revert(out) if by == "revert" else _update(daemon, Due=due)

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    kept = _props(fake)["Due"]["date"]
    assert datetime.fromisoformat(kept["end"]) == datetime.fromisoformat(end)
    assert fake.patches()[-1][1]["properties"]["edue"]["date"]["end"] == sent


@pytest.mark.parametrize(("end", "zone", "sent"), [
    ("2026-11-01T11:00:00", None, "2026-11-01T11:00:00+02:00"),  # as Notion takes it
    ("2026-11-01T11:00:00-05:00", "Europe/Paris", "2026-11-01T11:00:00-05:00"),
    ("9999-12-31T23:30:00-05:00", None, "9999-12-31T23:30:00-05:00"),
])
def test_an_end_is_sent_at_the_offset_of_the_start_where_that_can_be_told(
    daemon: Daemon, end: str, zone: str | None, sent: str  # noqa: F811
) -> None:
    due = {"start": "2026-11-01T10:00:00+02:00", "end": end, "time_zone": zone}

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Due": due}, dry_run=True)

    assert answer["notion_request"]["body"]["properties"]["edue"]["date"]["end"] == sent, answer


def test_the_revert_puts_back_a_range_past_the_years_python_holds(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    far = {"start": "2026-11-01T10:00:00.000+02:00", "end": "10000-01-01T00:00:00.000-05:00",
           "time_zone": None}
    _props(fake)["Due"]["date"] = far
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, db.utc_now())
    out = _update(daemon, Due=None)["write_id"]

    answer = daemon.revert(out, dry_run=True)

    assert answer["ok"] is True, answer
    assert answer["notion_request"]["body"]["properties"]["edue"]["date"]["end"] == far["end"]


def test_a_day_beside_a_time_that_a_person_moved_is_named(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    due = {"start": "2026-11-01", "end": "2026-11-03T10:00:00+02:00", "time_zone": None}
    theirs = {**due, "start": "2026-11-02T00:00:00.000+02:00"}

    answer = _written(daemon, fake, "update_page", "Due", due,
                      lambda: _props(fake)["Due"].update(date=theirs))

    _stays(daemon, fake, answer, "Due")
    assert _props(fake)["Due"]["date"] == theirs


def _again(d: Daemon, fake: FakeNotion, **schema: Any) -> None:
    """The schema with these properties in it, read by the sync."""
    fake.set_schema(DS_MAIN, main_schema() | schema)
    passes.full_pass(d.conn, d.client, d.settings, MAIN, db.utc_now())


@BY
@LOST
@pytest.mark.parametrize("default", [{}, {"default_option": "Idea"}], ids=["first", "named"])
def test_a_status_cleared_is_as_asked_where_notion_gives_it_its_default(
    daemon: Daemon, fake: FakeNotion, by: str, lost: bool, default: dict  # noqa: F811
) -> None:
    given = "Idea" if default else "Waiting"
    _props(fake)["Stage"] = {"id": "estg", "type": "status",
                             "status": STAGES["options"][0] if by == "update_page" else None}
    _again(daemon, fake, Stage={"id": "estg", "name": "Stage", "type": "status",
                                "status": {**STAGES, **default}})
    if by == "update_page":
        _loses(fake, lost)
        answer = _update(daemon, Stage=None)
    else:
        out = _update(daemon, Stage="Doing")
        _loses(fake, lost)
        answer = daemon.revert(out["write_id"])

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    assert answer["diff"]["Stage"] == ["Doing", given] and answer["page"]["Stage"] == given
    assert daemon.revert(answer["write_id"])["ok"] is True
    assert _props(fake)["Stage"]["status"]["name"] == "Doing"


def test_a_status_cleared_and_given_another_option_since_is_named(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _props(fake)["Stage"] = {"id": "estg", "type": "status", "status": STAGES["options"][0]}
    _again(daemon, fake, Stage={"id": "estg", "name": "Stage", "type": "status",
                                "status": STAGES})

    answer = _written(daemon, fake, "update_page", "Stage", None,
                      lambda: _props(fake)["Stage"].update(status=STAGES["options"][2]))

    _stays(daemon, fake, answer, "Stage")


@LOST
@pytest.mark.parametrize(("name", "value", "kind"), [
    ("Status", "Beta", "select"), ("Labels", ["y"], "multi_select")])
def test_a_revert_that_puts_back_an_option_renamed_since_is_as_asked(
    daemon: Daemon, fake: FakeNotion, lost: bool, name: str, value: Any, kind: str  # noqa: F811
) -> None:
    held = [{"id": "tag-x", "name": "x", "color": "gray"}]
    _props(fake)["Labels"]["multi_select"] = held
    _again(daemon, fake)
    out = _update(daemon, **{name: value})
    renamed = main_schema()[name]
    renamed[kind]["options"][0]["name"] = "Renamed"
    _again(daemon, fake, **{name: renamed})
    _loses(fake, lost)

    answer = daemon.revert(out["write_id"])

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    assert answer["page"][name] == ("Renamed" if kind == "select" else ["Renamed"])
    assert daemon.revert(answer["write_id"])["ok"] is True


def test_one_field_of_two_edited_stops_the_revert_of_both(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    ran = _once_written(fake, lambda: _props(fake)["Amount"].update(number=77))
    answer = _update(daemon, Amount=5, Done=True)

    assert ran and answer["diff"] == {"Amount": [1, 5], "Done": [False, True]}
    _stays(daemon, fake, answer, "Amount")
    assert _props(fake)["Done"]["checkbox"] is True


def test_an_edit_of_a_field_the_write_did_not_set_does_not_stop_the_revert(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    ran = _once_written(fake, lambda: _props(fake)["Done"].update(checkbox=True))
    answer = _update(daemon, Amount=5)

    assert ran and answer["ok"] is True and "not_as_asked" not in answer, answer
    assert daemon.revert(answer["write_id"])["ok"] is True
    assert _props(fake)["Amount"]["number"] == 1 and _props(fake)["Done"]["checkbox"] is True


def test_a_list_that_could_not_be_read_whole_after_the_write_is_not_named(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    fake.cut_long_lists()
    fake.fail("/properties/eown", 500, times=20)

    answer = _update(daemon, Owner=OURS)

    assert answer["ok"] is True and "not_as_asked" not in answer, answer


@BY
@pytest.mark.parametrize("status", [400, 403, 404])
def test_a_list_no_reading_gave_whole_since_the_write_is_not_written_over(
    daemon: Daemon, fake: FakeNotion, by: str, status: int  # noqa: F811
) -> None:
    """The page reads the same after the write and at its revert, for neither read the list. A
    list read whole by then is not the one the row marks."""
    fake.cut_long_lists()
    answer = _written(daemon, fake, by, "Owner", OURS, lambda: fake.fail(
        "/properties/eown", status, times=500, method="GET"))
    assert "not_as_asked" not in answer, answer
    _props(fake)["Owner"]["relation"].append({"id": THEIRS})
    daemon.mark = len(fake.requests)

    unread = daemon.revert(answer["write_id"])
    fake.clear_failures()
    read = daemon.revert(answer["write_id"])

    assert unread["code"] == "notion_error" and "Owner" in unread["error"], unread
    assert read["code"] == "version_conflict" and "Owner" in read["error"], read
    assert daemon.sent() == []
    assert [x["id"] for x in _props(fake)["Owner"]["relation"]] == [*OURS, THEIRS]


@BY
def test_the_revert_of_another_field_leaves_a_list_that_cannot_be_read_as_it_is(
    daemon: Daemon, fake: FakeNotion, by: str  # noqa: F811
) -> None:
    """It sends the field it wrote alone, so the edit it could not see stays."""
    fake.cut_long_lists()
    _props(fake)["Owner"]["relation"] = [{"id": i} for i in OURS]
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, db.utc_now())
    answer = _written(daemon, fake, by, "Amount", 5, lambda: fake.fail(
        "/properties/eown", 404, times=500, method="GET"))
    _props(fake)["Owner"]["relation"].append({"id": THEIRS})

    back = daemon.revert(answer["write_id"])

    assert back["ok"] is True, back
    assert _props(fake)["Amount"]["number"] != 5
    assert [x["id"] for x in _props(fake)["Owner"]["relation"]] == [*OURS, THEIRS]


# -- a relation to a page in the trash --


def _related(fake: FakeNotion, ids: list[str]) -> None:
    for n, pid in enumerate(ids):
        fake.put_page(DS_PEOPLE, {**person_page(300 + n, []), "id": pid})


SIZE = pytest.mark.parametrize("ids", [OURS[:3], OURS], ids=["short", "long"])


@BY
@SIZE
def test_a_relation_to_a_page_in_the_trash_is_as_asked(
    daemon: Daemon, fake: FakeNotion, by: str, ids: list[str]  # noqa: F811
) -> None:
    fake.cut_long_lists()
    _related(fake, ids)
    before = [] if by == "revert" else _props(fake)["Owner"]["relation"]

    answer = _written(daemon, fake, by, "Owner", ids, lambda: fake.trash(ids[1]))

    assert "not_as_asked" not in answer, answer
    assert ids[1] not in str(daemon.props(P1)["eown"]) and ids[0] in str(daemon.props(P1)["eown"])
    assert daemon.revert(answer["write_id"])["ok"] is True
    # Whether the relation held the link before the write is not known: it is kept.
    assert _props(fake)["Owner"]["relation"] == [*before, {"id": ids[1]}]


def test_a_page_is_asked_about_only_where_a_relation_lacks_it(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    ids = OURS[:4]
    _related(fake, ids)
    fake.trash(ids[0])

    def asked(owner: list[str]) -> list[str]:
        daemon.mark = len(fake.requests)
        answer = _update(daemon, Owner=owner)
        assert answer["ok"] is True and "not_as_asked" not in answer, answer
        return [path for _method, path in daemon.since_mark() if any(i in path for i in ids)]

    assert asked(ids) == [f"/v1/pages/{ids[0]}"]
    assert asked(ids[1:]) == []


@pytest.mark.parametrize("why", ["one taken out", "one not found", "one not to be read",
                                 "one more"])
def test_a_relation_that_differs_by_more_than_the_trash_is_named(
    daemon: Daemon, fake: FakeNotion, why: str  # noqa: F811
) -> None:
    ids = OURS[:3]
    _related(fake, ids)
    fake.trash(ids[0])

    def edit() -> None:
        held = _props(fake)["Owner"]["relation"]
        if why == "one taken out":
            held.pop()
        elif why == "one more":
            held.append({"id": THEIRS})
        else:
            fake.fail(f"^/v1/pages/{ids[0]}$", 404 if why == "one not found" else 500, times=20)

    answer = _written(daemon, fake, "update_page", "Owner", ids, edit)
    fake.clear_failures()

    _stays(daemon, fake, answer, "Owner")


@SIZE
@pytest.mark.parametrize("lost", [False, True], ids=["answered", "lost"])
def test_a_page_made_with_a_relation_to_a_page_in_the_trash_is_as_asked(
    daemon: Daemon, fake: FakeNotion, ids: list[str], lost: bool  # noqa: F811
) -> None:
    fake.cut_long_lists()
    _related(fake, ids)
    fake.trash(ids[1])
    if lost:
        fake.fail("^/v1/pages$", 502, times=1, method="POST", applied=True)

    made = create(daemon, "keeper", properties={"Name": "Made", "Owner": ids})

    assert made["ok"] is True and "not_as_asked" not in made, made
    assert daemon.revert(made["write_id"], profile="keeper")["ok"] is True
    assert fake.page(made["id"])["in_trash"]


def _asked_of(d: Daemon, page: str) -> int:
    return [path for _method, path in d.since_mark()].count(f"/v1/pages/{page}")


@BY
def test_a_429_to_whether_a_page_is_in_the_trash_is_not_waited_out(
    daemon: Daemon, fake: FakeNotion, by: str  # noqa: F811
) -> None:
    ids = OURS[:3]
    _related(fake, ids)

    def edit() -> None:
        fake.trash(ids[0])
        daemon.mark = len(fake.requests)
        fake.fail(f"^/v1/pages/{ids[0]}$", 429, times=20, retry_after="30")

    answer = _written(daemon, fake, by, "Owner", ids, edit)
    fake.clear_failures()

    assert _asked_of(daemon, ids[0]) == 1
    _stays(daemon, fake, answer, "Owner")


@pytest.mark.parametrize(("op", "left", "asks"), [
    ("update_page", -1, False), ("update_page", 1, True),
    ("create_page", 1, False), ("create_page", 5, True),
])
def test_whether_a_page_is_in_the_trash_is_asked_only_in_the_time_of_the_call(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    op: str, left: float, asks: bool
) -> None:
    """The write is done and answered all the same. A create leaves time to read its page's
    body after it."""
    ids = OURS[:3]
    _related(fake, ids)
    fake.trash(ids[0])
    daemon.mark = len(fake.requests)
    monkeypatch.setattr(write_protocol, "ANSWER_TIMEOUT_S",
                        write_protocol.ANSWER_MARGIN_S + REQUEST_S + left)

    if op == "update_page":
        answer = _update(daemon, Owner=ids)
    else:
        fake.fail("^/v1/pages$", 502, times=1, method="POST", applied=True)
        answer = create(daemon, "keeper", properties={"Name": "Made", "Owner": ids})

    assert answer["ok"] is True, answer
    assert answer.get("not_as_asked", []) == ([] if asks else ["Owner"])
    assert (_asked_of(daemon, ids[0]) > 0) is asks


def test_the_revert_of_a_relation_whose_page_came_back_from_the_trash_is_refused(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The relation shows a page more than the write left: who brought it back is not known,
    and nobody is said to have edited the page."""
    ids = OURS[:3]
    _related(fake, ids)
    fake.trash(ids[1])
    answer = _update(daemon, Owner=ids)
    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    fake.restore(ids[1])
    daemon.mark = len(fake.requests)

    refused = daemon.revert(answer["write_id"])

    assert refused.get("code") == "version_conflict" and "Owner" in refused["error"], refused
    assert "person" not in refused["error"] and "someone" not in refused["error"]
    assert daemon.sent() == []
    assert [x["id"] for x in _props(fake)["Owner"]["relation"]] == ids


@SIZE
@pytest.mark.parametrize("as_before", [True, False], ids=["the same request", "another"])
def test_a_retry_with_the_key_takes_the_page_it_made_with_a_relation_to_the_trash(
    daemon: Daemon, fake: FakeNotion, ids: list[str], as_before: bool  # noqa: F811
) -> None:
    """Found long after its answer was lost: held not as asked, it would be another's."""
    fake.cut_long_lists()
    _related(fake, ids)
    fake.trash(ids[1])
    fake.fail("^/v1/pages$", 502, times=1, method="POST", applied=True)
    fake.fail("/query$", 500, times=3)
    asked = {"Name": "Made", "Owner": ids}
    first = create(daemon, "keeper", properties=asked, idempotency_key="k1")
    assert first["code"] == "outcome_unknown", first
    (made,) = created_ids(fake)
    age(daemon, first["write_id"], 600)

    again = create(daemon, "keeper", idempotency_key="k1",
                   properties=asked if as_before else {"Name": "Other"})

    assert again["ok"] is True and again["id"] == made, again
    assert again["created"] is False and "not_as_asked" not in again, again
    assert created_ids(fake) == [made] and len(fake.posts()) == 1


# -- a relation that holds a page twice --


@pytest.mark.parametrize("lost", [False, True], ids=["answered", "lost"])
def test_a_relation_that_held_a_page_twice_is_put_back_as_asked(
    daemon: Daemon, fake: FakeNotion, lost: bool  # noqa: F811
) -> None:
    """Another program wrote it so: the page shows each once, its list read whole both. The
    most a write takes are counted as pages, not as members of that list."""
    fake.cut_long_lists()
    most = [page_id(200 + i) for i in range(RELATION_MAX)]
    _props(fake)["Owner"]["relation"] = [{"id": i} for i in [*most, most[0]]]
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, db.utc_now())

    answer = _update(daemon, Owner=most[:2])
    if lost:
        fake.fail(f"^/v1/pages/{P1}$", 502, times=1, method="PATCH", applied=True)
    back = daemon.revert(answer["write_id"])

    assert answer["ok"] is True and answer["diff"]["Owner"][0].count(most[0]) == 2, answer
    assert back["ok"] is True and "not_as_asked" not in back, back
    assert [x["id"] for x in _props(fake)["Owner"]["relation"]] == most


# -- the link to a page in the trash, which no answer shows --

DUAL = pytest.mark.parametrize("dual", [False, True], ids=["one-way", "two-way"])


def _held(fake: FakeNotion) -> list[str]:
    """What Notion holds in the relation, its pages in the trash too."""
    return [x["id"] for x in _props(fake)["Owner"]["relation"]]


def _start(d: Daemon, fake: FakeNotion, ids: list[str], held: list[str], *,
           dual: bool = False) -> None:
    """The pages `ids`, those of `held` in the relation, and the second of them in the trash."""
    fake.cut_long_lists()
    if dual:
        fake.link_dual(DS_MAIN, "eown", DS_PEOPLE, "pmain")
    _related(fake, ids)
    _props(fake)["Owner"]["relation"] = [{"id": i} for i in held]
    fake.trash(ids[1])
    passes.full_pass(d.conn, d.client, d.settings, MAIN, db.utc_now())


@SIZE
@DUAL
@LOST
def test_a_revert_and_its_revert_keep_the_link_to_a_page_in_the_trash(
    daemon: Daemon, fake: FakeNotion, ids: list[str], dual: bool, lost: bool  # noqa: F811
) -> None:
    *before, added = ids
    _start(daemon, fake, ids, before, dual=dual)

    _loses(fake, lost)
    answer = _update(daemon, Owner=ids)
    for held in (before, ids, before):
        assert answer["ok"] is True and "not_as_asked" not in answer, answer
        assert "Owner" in answer["warning"] and ids[1] in answer["warning"]
        assert ids[1] not in answer["page"]["Owner"]
        fake.clear_failures()
        _loses(fake, lost)
        answer = daemon.revert(answer["write_id"])
        assert set(_held(fake)) == set(held)

    fake.restore(ids[1])
    assert set(_held(fake)) == set(before) and added not in _held(fake)


def test_a_write_that_shows_all_it_set_has_no_word_of_the_trash(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    _start(daemon, fake, OURS[:3], [])
    answer = _update(daemon, Owner=[OURS[0], OURS[2]])
    assert answer["ok"] is True and "warning" not in answer, answer
    (row,) = daemon.writes()
    assert "in_trash" not in json.loads(row["after_json"])


def test_a_lost_write_whose_page_a_person_took_out_since_is_not_taken_for_one_that_landed(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    ids = OURS[:4]
    _start(daemon, fake, ids, [])
    _loses(fake, True)
    ran = _once_written(fake, lambda: _props(fake)["Owner"]["relation"].pop())

    answer = _update(daemon, Owner=ids)

    assert ran and answer.get("code") == "outcome_unknown", answer
    assert len(fake.patches()) == 1


@pytest.mark.parametrize("applied", [True, False])
def test_a_lost_write_that_adds_only_a_page_in_the_trash_is_sent_again(
    daemon: Daemon, fake: FakeNotion, applied: bool  # noqa: F811
) -> None:
    """The page looks the same with the link and without it."""
    ids = OURS[:2]
    _start(daemon, fake, ids, ids[:1])
    fake.fail(f"^/v1/pages/{P1}$", 502, times=1, method="PATCH", applied=applied)

    answer = _update(daemon, Owner=ids)

    assert answer["ok"] is True and ids[1] in answer["warning"], answer
    assert _held(fake) == ids


def test_a_write_lost_twice_that_adds_only_a_page_in_the_trash_is_not_known(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    ids = OURS[:2]
    _start(daemon, fake, ids, ids[:1])
    fake.fail(f"^/v1/pages/{P1}$", 502, times=2, method="PATCH", applied=True)

    answer = _update(daemon, Owner=ids)

    assert answer.get("code") == "outcome_unknown" and "trash" in answer["error"], answer


def test_a_revert_that_would_put_back_over_100_pages_with_those_in_the_trash_is_refused(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    ids = [page_id(200 + i) for i in range(RELATION_MAX + 1)]
    _start(daemon, fake, ids, [ids[0], *ids[2:]])
    answer = _update(daemon, Owner=ids[:2])
    assert answer["ok"] is True, answer
    daemon.mark = len(fake.requests)

    refused = daemon.revert(answer["write_id"])

    assert refused.get("code") == "invalid_value", refused
    assert "101 pages" in refused["error"] and "trash" in refused["error"]
    assert daemon.sent() == []


# -- values at the edge of what is told apart --


@LOST
def test_a_range_of_days_past_the_year_9999_is_put_back_as_asked(
    daemon: Daemon, fake: FakeNotion, lost: bool  # noqa: F811
) -> None:
    """No date of such a year is taken from a caller: only a revert writes one."""
    far = {"start": "2026-11-01", "end": "10000-01-01", "time_zone": None}
    _props(fake)["Due"]["date"] = far
    passes.full_pass(daemon.conn, daemon.client, daemon.settings, MAIN, db.utc_now())
    out = _update(daemon, Due=None)["write_id"]
    _loses(fake, lost)

    answer = daemon.revert(out)

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    assert _props(fake)["Due"]["date"]["end"] == far["end"]


@LOST
def test_a_status_without_options_written_null_is_as_asked(
    daemon: Daemon, fake: FakeNotion, lost: bool  # noqa: F811
) -> None:
    """Seen live: `default_option` is null only where the status has no options."""
    _props(fake)["Stage"] = {"id": "estg", "type": "status", "status": None}
    _again(daemon, fake, Stage={"id": "estg", "name": "Stage", "type": "status",
                                "status": {"options": [], "groups": [], "default_option": None}})
    _loses(fake, lost)

    answer = _update(daemon, Stage=None, Amount=5)

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    assert answer["page"]["Stage"] is None
