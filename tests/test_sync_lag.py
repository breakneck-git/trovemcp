"""How late an edit shows in query: `seen_lag_max_s`.

A pass on the host's base interval without a gap writes to `sync_runs` the
largest `started_at − last_edited_time` over the pages it read with a new
`version`. Whether the pass is such a one is the scheduler's to say
(`baseline_ok`); every other pass writes NULL. Notion is the fake on 127.0.0.1
and the database a fresh file per test. Every id and value is invented.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fake_notion import FakeNotion
from support import NOTION_VERSION

from trove import db
from trove.notion import NotionClient
from trove.settings import Host, Settings, Source, SyncSettings
from trove.sync import passes

DS = "00000000-0000-4000-8000-0000000000e1"

T0 = "2026-10-17T07:00:00.000Z"
T1 = "2026-10-17T07:01:00.000Z"
T2 = "2026-10-17T07:01:15.000Z"
OLD_EDIT = "2026-10-16T10:00:00.000Z"

LOANS = Source(name="loans", data_source_id=DS)
SETTINGS = Settings(
    sync=SyncSettings(overlap_s=120),
    host=Host(
        name="test",
        role="primary",
        db_path=Path("unused.db"),
        incremental_interval_s=30,
        integration="Trove test",
    ),
    sources=(LOANS,),
)

TITLE = {"id": "title", "name": "Name", "type": "title", "title": {}}
SCHEMA = {"Name": TITLE, "Fee": {"id": "pts", "name": "Fee", "type": "number", "number": {}}}


def page_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def loan(n: int, edited: str = OLD_EDIT, points: int | None = None) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": edited,
        "properties": {
            "Name": {"id": "title", "type": "title",
                     "title": [{"type": "text", "text": {"content": f"Row {n}", "link": None},
                                "annotations": {}, "plain_text": f"Row {n}"}]},
            "Fee": {"id": "pts", "type": "number", "number": n if points is None else points},
        },
    }


@pytest.fixture
def fake():
    with FakeNotion() as fake:
        fake.add_source(DS, {"title": [], "properties": dict(SCHEMA)})
        yield fake


@pytest.fixture
def conn(tmp_path: Path):
    conn = db.open_writer(tmp_path / "trove.db")
    yield conn
    conn.close()


def client_for(fake: FakeNotion) -> NotionClient:
    return NotionClient("t", version=NOTION_VERSION, base_url=fake.base_url, sleep=lambda s: None)


def runs(conn, kind: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM sync_runs WHERE kind = ? ORDER BY id", (kind,)
    )]


def baseline(fake: FakeNotion, conn, client: NotionClient) -> None:
    for n in (1, 2, 3):
        fake.put_page(DS, loan(n))
    passes.full_pass(conn, client, SETTINGS, LOANS, T0)


def test_lag_written_on_steady_pass(fake, conn) -> None:
    client = client_for(fake)
    baseline(fake, conn, client)
    # Edited 40 s and 10 s before the pass began: the larger is the lag.
    fake.put_page(DS, loan(1, edited="2026-10-17T07:00:20.000Z", points=11))
    fake.put_page(DS, loan(2, edited="2026-10-17T07:00:50.000Z", points=12))

    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1, baseline_ok=True)

    assert counters.seen_lag_max_s == 40.0
    (run,) = runs(conn, "incremental")
    assert run["seen_lag_max_s"] == 40.0


def test_lag_null_after_gap(fake, conn) -> None:
    # The scheduler says the last successful pass is too far back: the pass
    # catches up hours of edits, which is no lag of query.
    client = client_for(fake)
    baseline(fake, conn, client)
    fake.put_page(DS, loan(1, edited="2026-10-17T06:59:00.000Z", points=11))

    counters = passes.incremental_pass(
        conn, client, SETTINGS, LOANS, "2026-10-17T10:00:00.000Z", baseline_ok=False
    )

    assert counters.pages_upserted == 1
    assert counters.seen_lag_max_s is None
    (run,) = runs(conn, "incremental")
    assert run["seen_lag_max_s"] is None


def test_lag_null_in_backoff(fake, conn) -> None:
    # A 429 the client waited out: the scheduler is in backoff and says so.
    client = client_for(fake)
    baseline(fake, conn, client)
    fake.put_page(DS, loan(1, edited="2026-10-17T07:00:20.000Z", points=11))
    fake.fail(r"/query$", 429, times=1, retry_after="1", code="rate_limited")

    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T1, baseline_ok=False)

    assert counters.http_429 == 1 and counters.pages_upserted == 1
    assert counters.seen_lag_max_s is None
    (run,) = runs(conn, "incremental")
    assert run["seen_lag_max_s"] is None


def test_lag_ignores_unchanged_versions(fake, conn) -> None:
    client = client_for(fake)
    baseline(fake, conn, client)
    # Page 1 is written by the first pass; the overlap lists it again in the
    # second, at the same version: a repeat, not a new edit.
    fake.put_page(DS, loan(1, edited="2026-10-17T07:00:20.000Z", points=11))
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T1, baseline_ok=True)
    # Page 2's edit time moves but its properties do not (a body edit): the
    # page is written, yet its version is the stored one.
    fake.put_page(DS, loan(2, edited="2026-10-17T07:00:30.000Z"))
    # Page 3 has a new version, 5 s before the second pass.
    fake.put_page(DS, loan(3, edited="2026-10-17T07:01:10.000Z", points=13))

    counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, T2, baseline_ok=True)

    assert counters.pages_upserted == 2
    assert counters.seen_lag_max_s == 5.0
    assert runs(conn, "incremental")[-1]["seen_lag_max_s"] == 5.0


def test_lag_null_when_only_repeats(fake, conn) -> None:
    # A steady pass that meets no new version has no lag to tell: the hour's
    # idle row keeps NULL, it is not 0 and not a sum.
    client = client_for(fake)
    baseline(fake, conn, client)
    fake.put_page(DS, loan(1, edited="2026-10-17T07:00:20.000Z", points=11))
    passes.incremental_pass(conn, client, SETTINGS, LOANS, T1, baseline_ok=True)

    for at in (T2, "2026-10-17T07:01:30.000Z"):
        counters = passes.incremental_pass(conn, client, SETTINGS, LOANS, at, baseline_ok=True)
        assert counters.pages_upserted == 0 and counters.seen_lag_max_s is None

    (idle,) = runs(conn, "incremental_idle")
    assert idle["seen_lag_max_s"] is None
