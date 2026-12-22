"""The sync tells a monitor that it is alive.

After a tick the sync GETs the heartbeat URL: `status=up` when every collection
went through without an error and the last export passed the contract gate
(`export.last_error` empty), else `status=down&msg=<the error>`. No URL, nothing
sent. A heartbeat that cannot be delivered is a warning without the URL, and
never breaks the tick. The monitor is a fake HTTP server on 127.0.0.1; the URL
is invented.
"""

from __future__ import annotations

import logging
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from support import FakeClock
from test_sync_runner import (  # noqa: F401 - fixtures
    DS_A,
    T0,
    SpyExporter,
    loan,
    make_runner,
    process_env,
    runner_fake,
    settings_for,
    trove_sync,
)

from trove import db
from trove.notion import NotionUnavailable
from trove.settings import SyncSettings
from trove.sync import export, heartbeat, passes, runner, write
from trove.sync.runner import Runner

SECRET = "your_token_here"
OK = b"HTTP/1.1 200 OK\r\n\r\n"


class Monitor:
    """Records the GETs it gets; answers `status` after `delay` seconds."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.status = 200
        self.delay = 0.0
        monitor = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                monitor.requests.append(self.path)
                time.sleep(monitor.delay)
                try:
                    self.send_response(monitor.status)
                    self.end_headers()
                    self.wfile.write(b"{}")
                except OSError:
                    pass

            def log_message(self, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self._server.server_port}/api/push/{SECRET}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def queries(self) -> list[dict[str, list[str]]]:
        return [parse_qs(urlsplit(p).query, keep_blank_values=True) for p in self.requests]


class RawMonitor:
    """A listener that answers with raw bytes (`reply`). `held`: the answer waits
    for `release`, `HELD_S` at most, so that a sync that waits it out ends with the
    answer and not never; `arrived` says a request has come."""

    HELD_S = 60.0

    def __init__(self, reply: bytes, held: bool = False) -> None:
        self._listener = socket.socket()
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(8)
        self.url = f"http://127.0.0.1:{self._listener.getsockname()[1]}/api/push/{SECRET}"
        self._reply = reply
        self.connections = 0
        self.arrived, self.release = threading.Event(), threading.Event()
        if not held:
            self.release.set()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                peer, _ = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._answer, args=(peer,), daemon=True).start()

    def _answer(self, peer: socket.socket) -> None:
        try:
            peer.recv(4096)
            self.arrived.set()
            self.release.wait(self.HELD_S)
            peer.sendall(self._reply)
        except OSError:
            pass
        finally:
            peer.close()

    def close(self) -> None:
        self._listener.close()


@pytest.fixture(autouse=True)
def _no_heartbeat_left_behind():
    """A dripping monitor leaves its GET running past its test: not into the next."""
    heartbeat._pending = None
    yield
    heartbeat._pending = None


@pytest.fixture
def monitor():
    m = Monitor()
    yield m
    m.close()


def beating(conn, fake, monitor, exporter=None, url="") -> tuple:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, exporter=exporter, heartbeat_url=url or monitor.url)
    r.start()
    return r, clock


def test_up_after_a_pass_without_an_error(conn, fake, monitor) -> None:
    r, _ = beating(conn, fake, monitor)
    r.tick()
    assert monitor.requests[0].startswith(f"/api/push/{SECRET}?")
    assert monitor.queries() == [{"status": ["up"]}]


def test_up_after_an_incremental_pass_once_the_interval_is_over(conn, fake, monitor) -> None:
    r, clock = beating(conn, fake, monitor)
    r.tick()
    clock.advance(SyncSettings().heartbeat_interval_s)
    assert r.tick() == "incremental"
    assert monitor.queries() == [{"status": ["up"]}, {"status": ["up"]}]


def test_ticks_in_one_state_send_once_an_interval(conn, fake, monitor) -> None:
    """Every 15 s a tick, every 60 s (the default) a heartbeat; the first at once."""
    assert SyncSettings().heartbeat_interval_s == 60
    r, clock = beating(conn, fake, monitor)
    for _ in range(11):  # ticks at 0, 15, ... 150 s
        r.tick()
        clock.advance(15)
    assert monitor.queries() == [{"status": ["up"]}] * 3  # at 0, 60 and 120 s


def test_a_change_of_state_is_sent_on_the_tick_it_happens(conn, fake, monitor) -> None:
    r, clock = beating(conn, fake, monitor)
    r.tick()
    clock.advance(15)
    fake.fail(rf"/data_sources/{DS_A}/query$", 404, times=1)
    r.tick()
    clock.advance(15)
    r.tick()
    clock.advance(15)
    r.tick()  # up again, as the one before: within the interval, not sent
    assert [q["status"] for q in monitor.queries()] == [["up"], ["down"], ["up"]]


def test_the_interval_is_read_from_the_settings(conn, fake, monitor) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, heartbeat_url=monitor.url,
                    settings=settings_for(sync=SyncSettings(heartbeat_interval_s=30)))
    r.start()
    for _ in range(5):  # ticks at 0, 15, 30, 45, 60 s
        r.tick()
        clock.advance(15)
    assert len(monitor.queries()) == 3  # at 0, 30 and 60 s


def test_down_with_the_error_after_a_failed_collection(conn, fake, monitor) -> None:
    r, clock = beating(conn, fake, monitor)
    r.tick()
    clock.advance(15)
    fake.fail(rf"/data_sources/{DS_A}/query$", 404, times=1)
    r.tick()
    last = monitor.queries()[-1]
    assert last["status"] == ["down"] and "404" in last["msg"][0]
    assert "loans" in last["msg"][0]
    clock.advance(15)
    r.tick()
    assert monitor.queries()[-1] == {"status": ["up"]}


def test_down_after_an_export_the_gate_refused(conn, fake, monitor) -> None:
    class Refusing(SpyExporter):
        def export(self) -> bool:
            db.set_meta(conn, "export.last_error", "2026-10-17T07:00:00.000Z contract: loans: no done", "x")
            return False

    r, _ = beating(conn, fake, monitor, exporter=Refusing())
    r.tick()
    last = monitor.queries()[-1]
    assert last["status"] == ["down"] and "contract" in last["msg"][0]


# A full tick, which searches for data sources, each 60 s; a heartbeat each tick. The
# pages outside databases are left out: their own search is not the one that fails.
SEARCHING = SyncSettings(full_interval_s=60, heartbeat_interval_s=0, exclude=("pages",))


def said(monitor) -> list[str]:
    """What each heartbeat said: up, or down and why."""
    return [" ".join([*q["status"], *q.get("msg", [])]) for q in monitor.queries()]


def test_down_while_the_data_sources_cannot_be_searched_for_and_none_is_known(
    conn, fake, monitor
) -> None:
    """A first start with a token Notion no longer takes: no collection, so none fails."""
    fake.fail(r".*", 401, times=1000, code="unauthorized")
    clock = FakeClock(T0)
    settings = replace(settings_for(sync=SEARCHING), sources=())
    r = make_runner(conn, fake, clock, settings, heartbeat_url=monitor.url)
    r.start()

    for _ in range(3):
        r.tick()
        clock.advance(15)

    beats = said(monitor)
    assert len(beats) == 3
    assert all(b.startswith("down") and "discovery" in b and "401" in b for b in beats), beats


def test_down_from_a_failed_search_for_data_sources_to_the_next_that_goes_through(
    conn, fake, monitor
) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, settings_for(sync=SEARCHING), heartbeat_url=monitor.url)
    r.start()
    assert r.tick() == "full"
    fake.fail(r"/v1/search$", 400, times=1, code="validation_error")  # once

    kinds = []
    for _ in range(8):
        clock.advance(15)
        kinds.append(r.tick())

    assert kinds == ["incremental"] * 3 + ["full"] + ["incremental"] * 3 + ["full"]
    assert [b.split()[0] for b in said(monitor)] == ["up"] * 4 + ["down"] * 4 + ["up"]


@pytest.mark.parametrize(("fails_again", "says"), [(True, "down"), (False, "up")])
def test_after_a_restart_the_search_made_at_the_start_is_the_one_that_counts(
    conn, fake, monitor, fails_again: bool, says: str
) -> None:
    clock = FakeClock(T0)
    settings = settings_for(sync=SEARCHING)
    r = make_runner(conn, fake, clock, settings, heartbeat_url=monitor.url)
    r.start()
    r.tick()
    fake.fail(r"/v1/search$", 400, times=1 + fails_again, code="validation_error")
    clock.advance(60)
    assert r.tick() == "full"
    assert said(monitor)[-1].startswith("down")

    write.record_process_stop(conn, db.stamp(clock.now))
    clock.advance(15)
    again = make_runner(conn, fake, clock, settings, heartbeat_url=monitor.url)
    again.start()

    assert again.tick() == "incremental"  # makes no search of its own
    assert said(monitor)[-1].split()[0] == says


@pytest.mark.parametrize("back", [3600, 30])  # by more than the interval, and by less
def test_a_clock_set_back_does_not_silence_the_heartbeat(
    conn, fake, monitor, back: int
) -> None:
    r, clock = beating(conn, fake, monitor)
    r.tick()
    clock.advance(-back)
    for _ in range(5):  # 0, 15, ... 60 s after it
        r.tick()
        clock.advance(15)
    assert said(monitor) == ["up"] * 3  # before it, at once after it, and 60 s on


def test_the_message_is_cut_to_200_characters(conn, fake, monitor) -> None:
    class Refusing(SpyExporter):
        def export(self) -> bool:
            db.set_meta(conn, "export.last_error", "e" * 1000, "x")
            return False

    r, _ = beating(conn, fake, monitor, exporter=Refusing())
    r.tick()
    assert len(monitor.queries()[-1]["msg"][0]) <= 200


def test_no_url_no_request(conn, fake, monitor) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, heartbeat_url=None)
    r.start()
    assert r.tick() == "full"
    assert monitor.requests == []


def test_a_monitor_that_answers_500_is_a_warning_without_the_url(
    conn, fake, monitor, caplog
) -> None:
    monitor.status = 500
    r, _ = beating(conn, fake, monitor)
    with caplog.at_level(logging.WARNING):
        assert r.tick() == "full"
    warned = [x.getMessage() for x in caplog.records if "heartbeat" in x.getMessage()]
    assert warned and SECRET not in caplog.text and monitor.url not in caplog.text
    assert conn.execute("SELECT count(*) FROM sync_runs WHERE kind = 'heartbeat'").fetchone()[0] == 0


def test_a_monitor_that_does_not_answer_in_time_is_a_warning(
    conn, fake, caplog, monkeypatch
) -> None:
    """A tick that waited for the held answer would get it, and warn of nothing."""
    monkeypatch.setattr(heartbeat, "TIMEOUT_S", 0.3)
    raw = RawMonitor(OK, held=True)
    try:
        assert _tick_with(conn, fake, raw.url, caplog) == "full"
    finally:
        raw.release.set()
        raw.close()
    assert "heartbeat" in caplog.text and SECRET not in caplog.text


def test_a_monitor_that_is_gone_is_a_warning(conn, fake, monitor, caplog) -> None:
    monitor.close()
    r, _ = beating(conn, fake, monitor)
    with caplog.at_level(logging.WARNING):
        assert r.tick() == "full"
    assert "heartbeat" in caplog.text and SECRET not in caplog.text


def _tick_with(conn, fake, url, caplog):
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, heartbeat_url=url)
    r.start()
    with caplog.at_level(logging.WARNING):
        return r.tick()


def test_a_monitor_that_speaks_no_http_is_a_warning(conn, fake, caplog) -> None:
    raw = RawMonitor(b"SSH-2.0-synthetic\r\n")
    try:
        assert _tick_with(conn, fake, raw.url, caplog) == "full"
    finally:
        raw.close()
    assert "heartbeat" in caplog.text and SECRET not in caplog.text


def test_a_url_with_a_space_is_a_warning_without_the_token(conn, fake, caplog) -> None:
    url = f"http://127.0.0.1:9/api/push/{SECRET} x"
    assert _tick_with(conn, fake, url, caplog) == "full"
    assert "heartbeat" in caplog.text and SECRET not in caplog.text


@pytest.mark.parametrize("url", [f"kuma.example/api/push/{SECRET}", f"ftp://h/{SECRET}", f"http://[{SECRET}"])
def test_a_url_that_is_none_is_a_warning_without_the_token(conn, fake, caplog, url) -> None:
    assert _tick_with(conn, fake, url, caplog) == "full"
    assert "heartbeat" in caplog.text and SECRET not in caplog.text


def _patient_socket(monkeypatch) -> list[str]:
    """The socket waits longer than a held answer takes, as it does for an answer
    dripped with every wait under `TIMEOUT_S`: only the deadline of the whole
    exchange ends the wait for it. Gives the URLs asked for."""
    real = urllib.request.urlopen
    asked: list[str] = []

    def patient(url: str, timeout: float):
        asked.append(url)
        return real(url, timeout=2 * RawMonitor.HELD_S)

    monkeypatch.setattr(urllib.request, "urlopen", patient)
    return asked


def test_a_monitor_that_drips_its_answer_is_cut_at_the_deadline(
    conn, fake, caplog, monkeypatch
) -> None:
    monkeypatch.setattr(heartbeat, "TIMEOUT_S", 0.3)
    _patient_socket(monkeypatch)
    raw = RawMonitor(OK, held=True)
    try:
        assert _tick_with(conn, fake, raw.url, caplog) == "full"
    finally:
        raw.release.set()
        raw.close()
    assert "no answer in 0.3 s" in caplog.text and SECRET not in caplog.text


def test_a_query_already_in_the_url_is_replaced(conn, fake, monitor) -> None:
    r, _ = beating(conn, fake, monitor, url=f"{monitor.url}?status=up&msg=OK&ping=")
    r.tick()
    assert monitor.requests[0].startswith(f"/api/push/{SECRET}?")
    assert monitor.queries() == [{"status": ["up"]}]


@pytest.mark.parametrize(("env", "url"), [
    ({heartbeat.ENV: "   \n"}, None),
    ({}, None),
    ({heartbeat.ENV: " http://kuma.example/api/push/t \n"}, "http://kuma.example/api/push/t"),
], ids=["blank", "unset", "padded"])
def test_a_blank_url_is_no_url_and_another_is_taken_trimmed(env, url) -> None:
    assert heartbeat.url_from(env) == url


def test_a_stop_before_the_last_collection_sends_nothing(conn, fake, monitor, monkeypatch) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, heartbeat_url=monitor.url)
    r.start()
    real = passes.full_pass

    def stop_on_the_first(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            clock.stop.set()

    monkeypatch.setattr(passes, "full_pass", stop_on_the_first)
    r.run(clock.stop)
    assert monitor.requests == []


def test_a_stop_during_the_last_collection_sends_nothing(conn, fake, monitor, monkeypatch) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, heartbeat_url=monitor.url)
    r.start()
    real = passes.full_pass

    def stop_on_the_last(conn, client, settings, source, at):
        try:
            return real(conn, client, settings, source, at)
        finally:
            if source.name == "notices":
                clock.stop.set()

    monkeypatch.setattr(passes, "full_pass", stop_on_the_last)
    r.run(clock.stop)
    assert monitor.requests == []


def test_the_export_error_key_is_the_one_the_exporter_writes(conn, fake, monitor) -> None:
    """The runner reads the key the exporter writes: one name, in export.py."""
    assert export.ERROR_KEY == "export.last_error"


def test_a_monitor_that_drips_gets_one_connection_not_one_per_tick(
    caplog, monkeypatch
) -> None:
    """The monitor holds its answer until the test lets it go, and the socket waits
    that long: no clock decides when the GET ends, only how long a tick waits for
    it."""
    monkeypatch.setattr(heartbeat, "TIMEOUT_S", 0.3)
    asked = _patient_socket(monkeypatch)
    raw = RawMonitor(OK, held=True)
    try:
        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                assert heartbeat.send(raw.url, True) is False
        assert raw.arrived.wait(30)
        assert len(asked) == 1 and raw.connections == 1
    finally:
        raw.release.set()
        raw.close()
    assert "previous heartbeat still pending" in caplog.text and SECRET not in caplog.text


def test_the_other_parameters_of_the_url_query_are_kept(conn, fake, monitor) -> None:
    r, _ = beating(conn, fake, monitor, url=f"{monitor.url}?token=abc&status=up&ping=")
    r.tick()
    assert monitor.queries() == [{"token": ["abc"], "status": ["up"]}]


def _hanging() -> tuple[threading.Thread, threading.Event]:
    """A GET still running, as a monitor that has not answered yet leaves it."""
    release = threading.Event()
    worker = threading.Thread(target=release.wait, daemon=True)
    worker.start()
    return worker, release


def test_a_down_skipped_for_a_pending_get_goes_on_the_next_free_tick(
    conn, fake, monitor
) -> None:
    r, clock = beating(conn, fake, monitor)
    r.tick()  # 0 s: up
    fake.fail(rf"/data_sources/{DS_A}/query$", 404, times=10)
    heartbeat._pending, release = _hanging()
    clock.advance(15)
    r.tick()  # 15 s: down, but the GET of before still runs: not sent
    release.set()
    heartbeat._pending.join()
    clock.advance(15)
    r.tick()  # 30 s: down, nothing pending: sent now, not an interval later
    assert [q["status"] for q in monitor.queries()] == [["up"], ["down"]]


def test_an_up_skipped_for_a_pending_get_does_not_stretch_the_pause(
    conn, fake, monitor
) -> None:
    r, clock = beating(conn, fake, monitor)
    r.tick()  # 0 s: up
    heartbeat._pending, release = _hanging()
    clock.advance(60)
    r.tick()  # 60 s: due, but the GET of before still runs: not sent
    release.set()
    heartbeat._pending.join()
    clock.advance(15)
    r.tick()  # 75 s: still due: sent, not at 120 s
    assert monitor.queries() == [{"status": ["up"]}] * 2


def test_a_down_the_monitor_answered_5xx_to_goes_again_on_the_next_tick(
    conn, fake, monitor
) -> None:
    r, clock = beating(conn, fake, monitor)
    r.tick()  # 0 s: up, 200
    fake.fail(rf"/data_sources/{DS_A}/query$", 404, times=10)
    monitor.status = 503
    clock.advance(15)
    r.tick()  # 15 s: down, the monitor answers 503: not delivered
    monitor.status = 200
    clock.advance(15)
    r.tick()  # 30 s: down again, sent again
    assert [q["status"] for q in monitor.queries()] == [["up"], ["down"], ["down"]]


def test_a_heartbeat_that_timed_out_goes_again_once_its_get_has_ended(
    conn, fake, monitor, monkeypatch
) -> None:
    monkeypatch.setattr(heartbeat, "TIMEOUT_S", 0.3)
    monitor.delay = 1.0
    r, clock = beating(conn, fake, monitor)
    r.tick()  # 0 s: up, no answer in time: not delivered
    monitor.delay = 0.0
    pending = heartbeat._pending
    assert pending is not None
    pending.join()  # the slow answer ends
    clock.advance(15)
    r.tick()  # 15 s: up again, within the interval, but the first was not delivered
    assert monitor.queries() == [{"status": ["up"]}] * 2


# -- the database fails, and the process with it ----------------------------------------


def crashed(conn, fake, monitor, clock) -> None:
    """A process that read everything, said `up`, and ended on no one's asking."""
    before = make_runner(conn, fake, clock, heartbeat_url=monitor.url)
    before.start()
    before.tick()
    assert said(monitor) == ["up"]
    monitor.requests.clear()
    clock.advance(15)


def test_after_a_crash_up_is_said_only_once_a_full_pass_went_through(
    conn, fake, monitor
) -> None:
    clock = FakeClock(T0)
    crashed(conn, fake, monitor, clock)
    r = make_runner(conn, fake, clock, heartbeat_url=monitor.url)
    r.start()

    assert r.tick() == "incremental"
    assert said(monitor) == []  # it read only what was edited since
    assert r.tick() == "full"
    assert said(monitor) == ["up"]


def _heard_over_four_full_ticks(conn, fake, monitor, clock) -> list[list[str]]:
    """What a process started now says after each tick, four full ones among them."""
    r = make_runner(conn, fake, clock, heartbeat_url=monitor.url)
    r.start()
    heard, full = [], 0
    while full < 4:
        monitor.requests.clear()
        full += r.tick() == "full"
        heard.append([s.split()[0] for s in said(monitor)])
        clock.advance(SyncSettings().full_interval_s / 3)
    return heard


@pytest.mark.parametrize("always", ["full pass", "writeback", "source refused", "nothing"])
def test_what_always_fails_is_said_after_a_crash_as_it_is_without_one(
    conn, fake, monitor, monkeypatch: pytest.MonkeyPatch, always: str
) -> None:
    """From the first full tick on: a failure that leaves the ticks between two full
    ones their `up` does not silence it for good after a crash."""
    clock = FakeClock(T0)
    crashed(conn, fake, monitor, clock)
    if always == "full pass":
        def fails(*_args, **_kwargs):
            raise NotionUnavailable("HTTP 503", reached=True)
        monkeypatch.setattr(passes, "full_pass", fails)
    elif always == "writeback":
        monkeypatch.setattr(Runner, "_writeback", lambda self: [("writeback", "a bug")])
    elif always == "source refused":
        fake.fail(rf"/data_sources/{DS_A}", 404, times=10**6)
    after_crash = _heard_over_four_full_ticks(conn, fake, monitor, clock)
    write.record_process_stop(conn, db.stamp(clock.now))
    after_stop = _heard_over_four_full_ticks(conn, fake, monitor, clock)

    assert after_crash[1:] == after_stop[1:]
    if always == "source refused":
        assert after_crash[0] == after_stop[0] == ["down"]
    else:
        assert (after_crash[0], after_stop[0]) == ([], ["up"])
        assert ["up"] in after_crash


def test_the_first_start_on_a_new_database_is_after_no_crash(conn, fake, monitor) -> None:
    clock = FakeClock(T0)
    r = make_runner(conn, fake, clock, heartbeat_url=monitor.url)
    r.start()

    assert not write.up_withheld(conn)
    assert r.tick() == "full"
    assert said(monitor) == ["up"]


def test_a_failure_while_up_is_withheld_says_down_at_once(conn, fake, monitor) -> None:
    clock = FakeClock(T0)
    crashed(conn, fake, monitor, clock)
    r = make_runner(conn, fake, clock, heartbeat_url=monitor.url)
    r.start()
    fake.fail(rf"/v1/data_sources/{DS_A}/query", 503, times=3)

    assert r.tick() == "incremental"
    assert [s.split()[0] for s in said(monitor)] == ["down"]


def test_a_stop_before_the_full_pass_owed_after_a_crash_leaves_it_owed(
    conn, fake, monitor
) -> None:
    clock = FakeClock(T0)
    crashed(conn, fake, monitor, clock)
    stopped = make_runner(conn, fake, clock, heartbeat_url=monitor.url)
    stopped.start()
    stopped.tick()
    write.record_process_stop(conn, db.stamp(clock.now))
    clock.advance(15)
    r = make_runner(conn, fake, clock, heartbeat_url=monitor.url)
    r.start()

    assert r.tick() == "incremental"
    assert said(monitor) == []
    assert r.tick() == "full"
    assert said(monitor) == ["up"]


def test_after_a_stop_on_being_asked_to_the_first_tick_says_up(conn, fake, monitor) -> None:
    clock = FakeClock(T0)
    crashed(conn, fake, monitor, clock)
    write.record_process_stop(conn, db.stamp(clock.now))
    r = make_runner(conn, fake, clock, heartbeat_url=monitor.url)
    r.start()

    assert r.tick() == "incremental"
    assert said(monitor) == ["up"]


def ran(env: dict[str, str], *, until=lambda: False) -> subprocess.CompletedProcess:
    """`trove-sync` until it ends by itself, or is asked to once `until` holds."""
    proc = subprocess.Popen([trove_sync()], env=env, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 30
        while proc.poll() is None and time.monotonic() < deadline and not until():
            time.sleep(0.05)
        proc.terminate()
        _out, err = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    return subprocess.CompletedProcess(proc.args, proc.returncode, None, err)


def _smash_a_page_of_pages(path: Path) -> None:
    """Bytes of no meaning over one leaf in the middle of the table `pages`."""
    raw = bytearray(path.read_bytes())
    size = int.from_bytes(raw[16:18], "big")
    leaves = [at for at in range(size, len(raw), size)  # 0x0d: a leaf of a table
              if raw[at] == 0x0D and b"2026-10-01T09:00:00.000Z" in raw[at:at + size]]
    assert len(leaves) > 5
    middle = leaves[len(leaves) // 2]
    raw[middle:middle + size] = b"\xa5" * size
    path.write_bytes(raw)


def _smash_the_header(path: Path) -> None:
    path.write_bytes(b"\xa5" * 100 + path.read_bytes()[100:])


@pytest.mark.parametrize(("smash", "why"), [
    (_smash_a_page_of_pages, "malformed"), (_smash_the_header, "not a database")])
def test_a_sync_its_damaged_database_ends_says_down_and_no_up_when_started_again(
    tmp_path: Path, fake, monitor, smash, why: str
) -> None:
    for n in range(10, 300):
        fake.put_page(DS_A, loan(n))
    env = process_env(tmp_path, fake.base_url, TROVE_HEARTBEAT_URL=monitor.url)
    assert ran(env, until=lambda: said(monitor)).returncode == 0
    assert said(monitor) == ["up"]
    smash(tmp_path / "t.db")

    # The process before was asked to stop: a tick that meets no damage may say up.
    first = ran(env)
    assert first.returncode == 1, first.stderr
    assert said(monitor)[-1].startswith("down database: ") and why in said(monitor)[-1]
    monitor.requests.clear()
    for start in (1, 2):
        ended = ran(env)
        assert ended.returncode == 1, ended.stderr
        assert len(said(monitor)) == start
        assert all(s.startswith("down database: ") and why in s for s in said(monitor))
        assert SECRET not in ended.stderr


def test_a_failed_database_is_told_without_it_and_in_one_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A monitor that takes the GET and never answers holds the exit no longer."""
    monkeypatch.setattr(heartbeat, "TIMEOUT_S", 0.5)
    _patient_socket(monkeypatch)
    raw = RawMonitor(OK, held=True)
    env = process_env(tmp_path, "http://127.0.0.1:9/v1", TROVE_HEARTBEAT_URL=raw.url)
    for key, value in env.items():
        if key.startswith("TROVE_"):
            monkeypatch.setenv(key, value)
    failed: list[float] = []

    def no_more(*_args, **_kwargs):
        raise AssertionError("the database is opened again")

    def fails(*_args, **_kwargs):
        monkeypatch.setattr(sqlite3, "connect", no_more)
        failed.append(time.monotonic())
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(sys, "argv", ["trove-sync"])
    monkeypatch.setattr(runner, "_stop_on_signals", lambda stop: None)
    monkeypatch.setattr(runner, "_sync", fails)
    try:
        with pytest.raises(sqlite3.DatabaseError, match="malformed"):
            runner.main()
        took = time.monotonic() - failed[0]
        assert raw.arrived.wait(5) and raw.connections == 1
    finally:
        raw.release.set()
        raw.close()
    assert 0.5 <= took < 1.5


@pytest.mark.parametrize(("path", "why"), [
    ("missing/t.db", "No such file or directory"), ("closed/t.db", "Permission denied"),
    ("file/t.db", "Not a directory")])
def test_a_database_that_cannot_be_made_is_told_without_its_path(
    tmp_path: Path, fake, monitor, path: str, why: str
) -> None:
    if path.startswith("closed/") and os.geteuid() == 0:
        pytest.skip("root writes into a read-only directory")
    (tmp_path / "file").write_text("")
    (tmp_path / "closed").mkdir(mode=0o500)
    env = process_env(tmp_path, fake.base_url, TROVE_HEARTBEAT_URL=monitor.url)
    env["TROVE_DB"] = str(tmp_path / path)

    ended = ran(env)

    assert ended.returncode == 1, ended.stderr
    assert said(monitor) == [f"down database: {why}"]
    assert path in ended.stderr  # the log says where
