"""Bodies kept by the sync: a page the sync reads with a new `last_edited_time`
is queued, and the queue is worked between ticks within `[bodies] rpm`; the row
in `bodies` is what a live `read_body` of the same tree answers.

Notion is the fake on 127.0.0.1 and the database a fresh file per test. Every id
and text is invented.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from fake_notion import FakeNotion
from test_body import block

from trove import body, db
from trove.notion import NotionClient
from trove.settings import BodySettings, Host, Settings, Source, SyncSettings
from trove.sync import body_read
from trove.sync.runner import Runner

DS_A = "00000000-0000-4000-8000-0000000000d1"
DS_B = "00000000-0000-4000-8000-0000000000d2"
OLD_EDIT = "2026-10-16T10:00:00.000Z"
T0 = datetime(2026, 10, 17, 7, 0, tzinfo=timezone.utc)

LOANS = Source(name="loans", data_source_id=DS_A)
NOTICES = Source(name="notices", data_source_id=DS_B)


def page_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def loan(n: int, edited: str = OLD_EDIT) -> dict:
    return {
        "id": page_id(n),
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": edited,
        "properties": {"Fee": {"id": "pts", "type": "number", "number": n}},
    }


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def settings_for(*sources: Source, enabled: bool = True, rpm: float = 600) -> Settings:
    chosen = sources or (LOANS,)
    left_out = tuple(s.data_source_id for s in (LOANS, NOTICES)
                     if s.data_source_id not in {c.data_source_id for c in chosen})
    return Settings(
        sync=SyncSettings(exclude=left_out),
        host=Host(name="example-host", role="primary", db_path=Path("unused.db"),
                  incremental_interval_s=15, integration="Trove test"),
        sources=chosen,
        bodies=BodySettings(enabled=enabled, rpm=rpm),
    )


class FakeClock:
    """Wall time that only `sleep` and `advance` move."""

    def __init__(self) -> None:
        self.now = T0
        self.sleeps: list[float] = []
        self.stop = threading.Event()

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)
        self.stop.set()

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def fake():
    with FakeNotion() as fake:
        fake.add_source(DS_A, {"title": [], "properties": {}})
        fake.add_source(DS_B, {"title": [], "properties": {}})
        yield fake


@pytest.fixture
def conn(tmp_path: Path):
    conn = db.open_writer(tmp_path / "trove.db")
    yield conn
    conn.close()


def client_for(fake: FakeNotion) -> NotionClient:
    return NotionClient("synthetic-token-0000", version="2026-03-11",
                        base_url=fake.base_url, sleep=lambda s: None)


def put_body(fake: FakeNotion, parent: str, blocks: list[dict]) -> None:
    """The blocks under `parent` in the fake, each one's children under it."""
    fake.put_children(parent, [{k: v for k, v in b.items() if k != "children"} for b in blocks])
    for b in blocks:
        if b.get("children"):
            put_body(fake, b["id"], b["children"])


def runner_for(conn, fake, clock: FakeClock, settings: Settings) -> Runner:
    runner = Runner(conn, client_for(fake), settings, clock=clock, sleep=clock.sleep)
    runner.start()
    return runner


def run_once(runner: Runner, clock: FakeClock) -> None:
    """One tick and the pause after it: the loop ends at its first sleep."""
    clock.stop = threading.Event()
    runner.run(clock.stop)


def stored(conn: sqlite3.Connection, n: int) -> Any:
    row = conn.execute("SELECT * FROM bodies WHERE page_id = ?", (page_id(n),)).fetchone()
    return dict(row) if row is not None else None


def queued(conn: sqlite3.Connection) -> dict[str, dict]:
    return {r["page_id"]: dict(r) for r in conn.execute("SELECT * FROM body_queue")}


def body_gets(fake: FakeNotion, mark: int = 0) -> list[str]:
    paths = [path.split("?")[0] for method, path, *_ in fake.requests[mark:] if method == "GET"]
    return [path for path in paths if path.endswith("/children")]


def live(conn, fake, n: int) -> dict:
    return body_read.read_body(conn, client_for(fake), page_id(n))


def test_a_page_the_sync_reads_gets_the_body_a_live_read_body_answers(conn, fake) -> None:
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [
        block("heading_1", "Plan", is_toggleable=False),
        block("bulleted_list_item", "a", children=[block("to_do", "deep", checked=True)]),
        block("paragraph", "end"),
    ])
    clock = FakeClock()

    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    row = stored(conn, 1)
    answer = live(conn, fake, 1)
    assert (row["markdown"], row["body_version"], bool(row["lossless"])) == (
        answer["markdown"], answer["body_version"], answer["lossless"])
    assert "- [x] deep" in row["markdown"]
    assert (row["page_edited_at"], row["synced_at"]) == (OLD_EDIT, stamp(T0))
    assert row["render_rev"] == body.RENDER_REV
    assert (row["too_large"], row["error"]) == (None, None)
    assert queued(conn) == {}


def test_an_edited_page_has_its_body_read_again_and_an_unedited_one_not(conn, fake) -> None:
    for n in (1, 2):
        fake.put_page(DS_A, loan(n))
        put_body(fake, page_id(n), [block("paragraph", f"first {n}")])
    clock = FakeClock()
    runner = runner_for(conn, fake, clock, settings_for())
    run_once(runner, clock)

    edited = stamp(clock.now)
    put_body(fake, page_id(1), [block("paragraph", "second")])
    fake.put_page(DS_A, loan(1, edited=edited))
    mark = len(fake.requests)
    run_once(runner, clock)

    assert stored(conn, 1)["markdown"] == "second\n"
    assert stored(conn, 1)["page_edited_at"] == edited
    assert stored(conn, 2)["markdown"] == "first 2\n"
    assert body_gets(fake, mark) == [f"/v1/blocks/{page_id(1)}/children"]


def test_with_bodies_off_no_body_is_read_or_queued(conn, fake) -> None:
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", "text")])
    clock = FakeClock()

    run_once(runner_for(conn, fake, clock, settings_for(enabled=False)), clock)

    assert conn.execute("SELECT count(*) FROM pages WHERE id = ?", (page_id(1),)).fetchone()[0]
    assert body_gets(fake) == []
    assert queued(conn) == {} and stored(conn, 1) is None


def test_a_collection_left_out_of_bodies_has_none_read(conn, fake) -> None:
    fake.put_page(DS_A, loan(1))
    fake.put_page(DS_B, loan(2))
    clock = FakeClock()

    settings = settings_for(LOANS, replace(NOTICES, bodies=False))
    run_once(runner_for(conn, fake, clock, settings), clock)

    assert stored(conn, 1) is not None
    assert stored(conn, 2) is None and page_id(2) not in queued(conn)
    assert f"/v1/blocks/{page_id(2)}/children" not in body_gets(fake)


def test_pages_stored_before_bodies_were_on_are_queued_first_at_the_start(conn, fake) -> None:
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", "kept")])
    clock = FakeClock()
    run_once(runner_for(conn, fake, clock, settings_for(enabled=False)), clock)

    runner = runner_for(conn, fake, clock, settings_for())

    assert {k: v["reason"] for k, v in queued(conn).items()} == {page_id(1): "first"}
    # A second start queues nothing twice.
    runner_for(conn, fake, clock, settings_for())
    assert len(queued(conn)) == 1
    run_once(runner, clock)
    assert stored(conn, 1)["markdown"] == "kept\n"
    assert queued(conn) == {}


def test_the_queue_spends_no_more_than_rpm_and_reads_the_freshest_first(conn, fake) -> None:
    # Each empty body is one request; a pause of 15 s at 60 a minute allows 15.
    for n in range(1, 21):
        fake.put_page(DS_A, loan(n, edited=f"2026-10-16T10:{n:02d}:00.000Z"))
    clock = FakeClock()

    run_once(runner_for(conn, fake, clock, settings_for(rpm=60)), clock)

    read = {r["page_id"] for r in conn.execute("SELECT page_id FROM bodies")}
    assert read == {page_id(n) for n in range(6, 21)}
    assert len(body_gets(fake)) == 15
    assert set(queued(conn)) == {page_id(n) for n in range(1, 6)}
    assert sum(clock.sleeps) == 15


def test_a_read_that_fails_part_way_keeps_the_old_body_and_is_tried_again(
    conn, fake
) -> None:
    toggle = block("toggle", "open", children=[block("paragraph", "inside")])
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [toggle])
    clock = FakeClock()
    runner = runner_for(conn, fake, clock, settings_for())
    run_once(runner, clock)
    before = stored(conn, 1)

    edited = stamp(clock.now)
    changed = block("toggle", "open", children=[block("paragraph", "changed")])
    put_body(fake, page_id(1), [changed])
    fake.put_page(DS_A, loan(1, edited=edited))
    fake.fail(rf"/v1/blocks/{changed['id']}/children", 404, times=1)
    run_once(runner, clock)

    assert stored(conn, 1)["markdown"] == before["markdown"]
    assert stored(conn, 1)["page_edited_at"] == OLD_EDIT
    assert "404" in stored(conn, 1)["error"]
    entry = queued(conn)[page_id(1)]
    assert (entry["reason"], entry["attempts"]) == ("edited", 1)
    assert "404" in entry["last_error"]
    assert entry["not_before"] > stamp(clock.now - timedelta(seconds=15))

    clock.advance(120)
    run_once(runner, clock)

    after = stored(conn, 1)
    assert after["markdown"] == live(conn, fake, 1)["markdown"]
    assert (after["page_edited_at"], after["error"]) == (edited, None)
    assert queued(conn) == {}


def test_a_body_too_large_to_read_is_kept_as_a_row_without_text(conn, fake) -> None:
    fake.put_page(DS_A, loan(1))
    put_body(fake, page_id(1), [block("paragraph", f"line {i}")
                                for i in range(body_read.BLOCKS_MAX + 1)])
    clock = FakeClock()

    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    row = stored(conn, 1)
    assert (row["markdown"], row["body_version"], row["lossless"]) == (None, None, None)
    assert json.loads(row["too_large"]) == {"blocks": body_read.BLOCKS_MAX + 1, "gets": 11}
    assert queued(conn) == {}


def test_a_body_the_sync_cannot_render_is_kept_queued_and_the_rest_are_read(
    conn, fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in (1, 2):
        fake.put_page(DS_A, loan(n, edited=f"2026-10-16T10:0{n}:00.000Z"))
        put_body(fake, page_id(n), [block("paragraph", f"text {n}")])
    real = body.render

    def render(tree: list[dict]):
        if tree and tree[0]["paragraph"]["rich_text"][0]["plain_text"] == "text 2":
            raise KeyError("an answer of a shape we do not expect")
        return real(tree)

    monkeypatch.setattr(body, "render", render)
    clock = FakeClock()

    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    assert stored(conn, 1)["markdown"] == "text 1\n"
    assert stored(conn, 2) is None
    entry = queued(conn)[page_id(2)]
    assert entry["attempts"] == 1 and "KeyError" in entry["last_error"]


def test_a_page_outside_databases_has_its_body_kept_too(conn, fake) -> None:
    loose = page_id(501)
    fake.put_loose_page({"id": loose, "last_edited_time": OLD_EDIT,
                         "properties": {"title": {"id": "title", "type": "title", "title": []}}})
    put_body(fake, loose, [block("paragraph", "outside")])
    clock = FakeClock()

    run_once(runner_for(conn, fake, clock, settings_for()), clock)

    assert stored(conn, 501)["markdown"] == "outside\n"


@pytest.mark.parametrize("status", [429, 503])
def test_a_read_that_gets_no_answer_ends_the_round_and_leaves_the_queue_as_it_was(
    conn, fake, status: int
) -> None:
    for n in (1, 2):
        fake.put_page(DS_A, loan(n))
        put_body(fake, page_id(n), [block("paragraph", f"text {n}")])
    clock = FakeClock()
    run_once(runner_for(conn, fake, clock, settings_for(enabled=False)), clock)
    runner = runner_for(conn, fake, clock, settings_for())
    before = queued(conn)
    fake.fail(r"/v1/blocks/.*/children", status, times=1000, retry_after="0")
    mark = len(fake.requests)

    run_once(runner, clock)

    assert queued(conn) == before
    assert stored(conn, 1) is None and stored(conn, 2) is None
    # The round ended at the first body: the second was not asked for.
    assert {p.split("/")[3] for p in body_gets(fake, mark)} == {page_id(1)}
