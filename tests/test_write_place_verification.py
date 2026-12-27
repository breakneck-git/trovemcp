"""Writing `verification` and `place` values: through the MCP tools to the body
the fake Notion receives, refusals before any request, a lost answer and a
revert.

The daemon is that of `daemon.py`; its main collection gets two more
properties. Every id, name and value is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from daemon import DS_MAIN, P1, T11, Daemon, _p, main_page, main_schema
from fake_notion import BOT_ID, FakeNotion
from test_server_write import CALLER, _config, _payload, _refusal, _session

START = "2026-11-01T09:00:00+00:00"
END = "2026-12-01T09:00:00+00:00"
SPOT = {"lat": 12.5, "lon": -45.25}
READ_SPOT = {**SPOT, "name": None, "address": None,
             "aws_place_id": None, "google_place_id": None}


@pytest.fixture
def daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    fake.add_source(DS_MAIN, {"title": [], "properties": {
        **main_schema(),
        "Check": _p("echk", "Check", "verification"),
        "Spot": _p("espt", "Spot", "place"),
    }})
    page = main_page(1, link=[T11])
    page["properties"]["Check"] = {"id": "echk", "type": "verification", "verification": {
        "state": "unverified", "date": None, "verified_by": None}}
    page["properties"]["Spot"] = {"id": "espt", "type": "place", "place": None}
    fake.put_page(DS_MAIN, page)
    d = Daemon(short_dir, fake)
    yield d
    d.close()


def update(d: Daemon, **properties: object) -> dict:
    return d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                  properties=properties)


def test_update_page_tool_writes_verification_and_place(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = daemon.version(P1)
    checked = {"state": "verified", "date": {"start": START, "end": END}}
    place = {**SPOT, "name": "Example pier"}

    async def body(s):
        return _payload(await s.call(
            "update_page", page_id=P1, expected_version=version,
            properties={"Check": checked, "Spot": place},
        ))

    done = _session(_config(daemon), body, TROVE_PROFILE="editor", TROVE_CALLER=CALLER)

    assert fake.patches() == [(f"/v1/pages/{P1}", {"properties": {
        "echk": {"verification": checked}, "espt": {"place": place},
    }})]
    assert done["ok"] is True, done
    assert done["page"]["Check"]["state"] == "verified"
    assert done["page"]["Check"]["verified_by"]["id"] == BOT_ID
    assert done["page"]["Spot"] == {**READ_SPOT, "name": "Example pier"}


def test_create_page_tool_writes_verification_and_place(
    daemon: Daemon, fake: FakeNotion
) -> None:
    async def body(s):
        return _payload(await s.call(
            "create_page", parent={"collection": "example_db"},
            properties={"Name": "Fresh", "Check": {"state": "unverified", "date": None},
                        "Spot": SPOT},
        ))

    done = _session(_config(daemon), body, TROVE_PROFILE="editor", TROVE_CALLER=CALLER)

    (sent,) = fake.posts()
    assert sent["properties"]["echk"] == {"verification": {"state": "unverified"}}
    assert sent["properties"]["espt"] == {"place": SPOT}
    assert done["ok"] is True and done["page"]["Spot"] == READ_SPOT, done


@pytest.mark.parametrize("name, value, said", [
    ("Check", None, "unverified"),
    ("Check", "verified", "state"),
    ("Check", {"state": "expired"}, "state"),
    ("Check", {"state": "verified", "verified_by": T11}, "verified_by"),
    ("Check", {"state": "unverified", "date": {"start": START}}, "unverified"),
    ("Check", {"state": "verified", "date": {"start": "2026-11-01"}}, "time"),
    ("Check", {"state": "verified", "date": {"start": START, "end": "2026-12-01"}}, "time"),
    ("Check", {"state": "verified", "date": {"end": END}}, "start"),
    ("Spot", "Example pier", "lat"),
    ("Spot", {"lat": 12.5}, "lon"),
    ("Spot", {"lat": "12.5", "lon": 1}, "lat"),
    ("Spot", {"lat": True, "lon": 1}, "lat"),
    ("Spot", {"lat": 90.5, "lon": 1}, "lat"),
    ("Spot", {"lat": 1, "lon": -180.5}, "lon"),
    ("Spot", {**SPOT, "name": 7}, "name"),
    ("Spot", {**SPOT, "zoom": 3}, "zoom"),
])
def test_a_wrong_value_is_refused_before_notion(
    daemon: Daemon, fake: FakeNotion, name: str, value: object, said: str
) -> None:
    answer = update(daemon, **{name: value})
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert name in answer["error"] and said in answer["error"]
    assert fake.patches() == []


def test_the_tool_passes_the_refusal_on(daemon: Daemon, fake: FakeNotion) -> None:
    version = daemon.version(P1)

    async def body(s):
        return (
            _refusal(await s.call("update_page", page_id=P1, expected_version=version,
                                  properties={"Spot": {"name": "Example pier"}})),
            _refusal(await s.call("create_page", parent={"collection": "example_db"},
                                  properties={"Check": {"state": "expired"}})),
        )

    spot, check = _session(_config(daemon), body, TROVE_PROFILE="editor", TROVE_CALLER=CALLER)

    assert spot.startswith("invalid_value") and "lat" in spot
    assert check.startswith("invalid_value") and "state" in check
    assert fake.patches() == [] and fake.posts() == []


@pytest.mark.parametrize("properties", [
    {"Spot": {"lat": 1, "lon": 2}},
    {"Check": {"state": "verified"}},
    {"Check": {"state": "verified", "date": {"start": START, "end": END}}},
])
def test_a_lost_answer_of_a_landed_write_is_not_sent_again(
    daemon: Daemon, fake: FakeNotion, properties: dict
) -> None:
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)
    answer = update(daemon, **properties)
    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 1


@pytest.mark.parametrize("properties", [
    {"Spot": {"lat": 1, "lon": 2}},
    {"Check": {"state": "verified"}},
    {"Check": {"state": "verified", "date": {"start": START, "end": END}}},
])
def test_a_lost_answer_of_a_write_that_did_not_land_is_sent_again(
    daemon: Daemon, fake: FakeNotion, properties: dict
) -> None:
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=False)
    answer = update(daemon, **properties)
    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 2


def test_a_landed_verification_read_back_expired_is_not_sent_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Written verified until an end already past: Notion reads it `expired`,
    which is the write that landed."""
    fake.expires_before = datetime(2030, 1, 1, tzinfo=UTC)
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=True)
    answer = update(daemon, Check={"state": "verified", "date": {"start": START, "end": END}})
    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 1
    assert fake.page(P1)["properties"]["Check"]["verification"]["state"] == "expired"


def test_an_expiration_read_back_is_not_a_write_without_a_date(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Verified until an end, then written verified without a date: a page that
    still reads the end did not take the write."""
    assert update(daemon, Check={"state": "verified",
                                 "date": {"start": START, "end": END}})["ok"] is True
    fake.fail(f"/v1/pages/{P1}$", 503, times=1, method="PATCH", applied=False)
    answer = update(daemon, Check={"state": "verified"})
    assert answer["ok"] is True, answer
    assert len(fake.patches()) == 3


def test_a_page_verified_without_a_date_reads_since_when_it_is(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Notion gives the time it was verified, and no end; a revert puts it back by it."""
    first = update(daemon, Check={"state": "verified"})
    assert first["ok"] is True, first
    date = first["page"]["Check"]["date"]
    assert date["start"] and date["end"] is None, first
    second = update(daemon, Check={"state": "unverified"})
    assert second["ok"] is True, second

    back = daemon.call(op="revert", profile="editor", write_id=second["write_id"])

    assert back["ok"] is True, back
    assert back["page"]["Check"]["state"] == "verified"
    assert back["page"]["Check"]["date"]["start"] == date["start"], back
    undone = daemon.call(op="revert", profile="editor", write_id=first["write_id"])
    assert undone["ok"] is True, undone
    assert undone["page"]["Check"]["state"] == "unverified"


def test_revert_puts_back_what_the_page_held(daemon: Daemon, fake: FakeNotion) -> None:
    first = update(daemon, Check={"state": "verified", "date": {"start": START}}, Spot=SPOT)
    assert first["ok"] is True, first
    second = update(daemon, Check={"state": "unverified"}, Spot=None)
    assert second["ok"] is True and second["page"]["Spot"] is None, second

    back = daemon.call(op="revert", profile="editor", write_id=second["write_id"])
    assert back["ok"] is True, back
    assert back["page"]["Spot"] == READ_SPOT
    assert back["page"]["Check"]["state"] == "verified"
    assert fake.patches()[-1][1]["properties"] == {
        "echk": {"verification": {"state": "verified", "date": {"start": START}}},
        "espt": {"place": SPOT},
    }

    # The page is again as the first write left it, so that one reverts too.
    undone = daemon.call(op="revert", profile="editor", write_id=first["write_id"])
    assert undone["ok"] is True, undone
    assert fake.patches()[-1][1]["properties"] == {
        "echk": {"verification": {"state": "unverified"}}, "espt": {"place": None},
    }
