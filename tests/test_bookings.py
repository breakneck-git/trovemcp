"""A collection closed by its status alone (no archive, no relations), over a
synthetic database: its status closes a booking, and nothing else does;
its bookings are selected and counted by a date field.

Every id and value here is invented.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any

from db_fixtures import NOW, page_id

from trove import db
from trove.catalog import Catalog
from trove.config import Scenarios
from trove.server import Tools
from trove.settings import Source, load_settings
from trove.sync import write
from trove.version import page_version

EXAMPLE_TOML = Path(__file__).resolve().parents[1] / "trove.example.toml"
NOW_DT = datetime(2026, 10, 18, 8, 0, tzinfo=UTC)
CLOSED = ("Completed", "Declined", "Lapsed")
OPEN = ("Requested", "Confirmed", "Waitlisted")
# When each booking above arrives, in the same order.
ARRIVAL = ("2026-09-20", "2026-10-05", "2026-10-15", "2026-10-20", "2026-11-01", "2026-11-02")
STATUS = "bkStat"
ARRIVES_ON = "bkArr"
BOOKINGS = Source(
    name="bookings",
    data_source_id="00000000-0000-4000-8000-0000000000f1",
    status_field=STATUS,
    closed_status=CLOSED,
    date_fields=MappingProxyType(
        {ARRIVES_ON: "start", "created_time": "", "last_edited_time": ""}
    ),
)


def _bookings(tmp_path: Path) -> Tools:
    settings = load_settings(EXAMPLE_TOML, "laptop")
    settings = dataclasses.replace(settings, sources=(BOOKINGS,))
    source, status, arrival = BOOKINGS, STATUS, ARRIVES_ON
    path = tmp_path / "trove.db"
    conn = db.open_writer(path)
    write.ensure_source(conn, source, title="Bookings")
    write.store_schema(conn, source, {"object": "data_source", "properties": {
        "Name": {"id": "title", "name": "Name", "type": "title", "title": {}},
        "Status": {"id": status, "name": "Status", "type": "select", "select": {}},
        "Arrival": {"id": arrival, "name": "Arrival", "type": "date", "date": {}},
    }}, NOW)
    for n, (state, day) in enumerate(zip((*OPEN, *CLOSED), ARRIVAL, strict=True)):
        props: dict[str, Any] = {
            "title": {"id": "title", "type": "title", "title": [
                {"type": "text", "text": {"content": f"Booking {n}", "link": None},
                 "annotations": {}, "plain_text": f"Booking {n}"}]},
            status: {"id": status, "type": "select", "select": {"id": f"opt-{n}", "name": state}},
            arrival: {"id": arrival, "type": "date",
                        "date": {"start": day, "end": None, "time_zone": None}},
        }
        page = {"id": page_id(70 + n), "created_time": NOW, "last_edited_time": NOW}
        write.upsert_page(conn, source, page, props, page_version(props), None, NOW)
    write.record_attempt(conn, "bookings", "full", NOW, None)
    write.record_success(conn, "bookings", NOW)
    write.record_full(conn, "bookings", NOW, None)
    conn.close()
    host = dataclasses.replace(settings.host, db_path=path)
    return Tools(Catalog(dataclasses.replace(settings, host=host), now=lambda: NOW_DT), Scenarios())


def test_the_collection_is_listed_and_closes_on_its_status(tmp_path: Path) -> None:
    tools = _bookings(tmp_path)

    assert "bookings" in tools.describe()["collections"]
    active = tools.query("bookings", state="active", fields=["Status"])
    closed = tools.query("bookings", state="closed", fields=["Status"])

    assert {item["Status"] for item in active["items"]} == set(OPEN)
    assert {item["Status"] for item in closed["items"]} == set(CLOSED)
    assert tools.query("bookings")["count"] == len(OPEN) + len(CLOSED)


def test_bookings_are_selected_and_counted_by_when_they_arrive(tmp_path: Path) -> None:
    tools = _bookings(tmp_path)

    since = tools.query("bookings", where={"Arrival": {"on_or_after": "2026-10-10"}})
    by_month = tools.aggregate("bookings", "Arrival", bucket="month")

    assert since["count"] == 4
    assert by_month["groups"] == [
        {"key": "2026-09", "value": 1},
        {"key": "2026-10", "value": 3},
        {"key": "2026-11", "value": 2},
    ]
