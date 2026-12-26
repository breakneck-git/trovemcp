"""A bug of ours in the daemon before any request of a write was sent to Notion.

Nothing was written: the caller is answered `internal_error` and told so, the row is
`failed` with the type of the error, the error is in the log. Once a request of the write
has gone, the caller is still told `outcome_unknown`: it may have landed.

The writes of a page and of its body are those of `test_write_place_repeat`; those of
level `admin`, the moves and the new pages are in `test_write_bug_unsent_admin`. Every
id, name and value is invented.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from typing import Any

import daemon as write_daemon
import pytest
from daemon import NOW, P2, Daemon
from failing_database import FailingDatabase, assert_honest_at_every_step
from fake_notion import FakeNotion
from test_write_broken_look import _logged
from test_write_create import create
from test_write_files import BRIEF, HOSTED
from test_write_move import move_daemon  # noqa: F401 - fixtures
from test_write_place_repeat import WRITES, Case, _holds, _ready

from trove.notion import NotionClient
from trove.sync import passes
from trove.write_access import ask
from trove.write_base import (
    Refused,
)

# What breaks: `when` is armed by `breaks`, and the daemon fails in the next call that
# writes (not the read of the body a write of a body asks for first).
_ARMED: dict[str, str] = {}


def heard(path: Any, request: dict, within_s: float = write_daemon.ANSWER_S) -> dict:
    """The answer as the server hears it: a call whose connection the daemon closed is
    `outcome_unknown` there, and says so here."""
    op = str(request.get("op"))
    if op != "read_body" and "when" in _ARMED:
        _ARMED["now"] = _ARMED.pop("when")
    try:
        return ask(path, request, reading=False, op=op, timeout=within_s)
    except Refused as exc:
        return {"ok": False, "code": exc.code, "error": f"{exc.code}: {exc.message}"}
    finally:
        _ARMED.pop("now", None)


@pytest.fixture(name="breaks")
def _breaks(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    """`breaks(when)`: the next call that writes fails once in the daemon — at its first
    request of any kind, before it is sent (`first`), or as soon as its first request
    that writes was sent (`sent`). The server hears the answer as it would (`heard`)."""
    real = NotionClient._send
    monkeypatch.setattr(write_daemon, "ask", heard)

    def send(self: NotionClient, method: str, path: str, body: dict | None,
             attempt: int, write: bool = False) -> dict:
        when = _ARMED.get("now")
        if when is None or (when == "sent" and not write):
            return real(self, method, path, body, attempt, write)
        del _ARMED["now"]
        if when == "sent":
            real(self, method, path, body, attempt, write)
        raise RuntimeError("a bug of ours")

    monkeypatch.setattr(NotionClient, "_send", send)

    def arm(when: str) -> None:
        _ARMED["when"] = when

    yield arm
    _ARMED.clear()


def assert_nothing_written(daemon: Daemon, answer: dict, caplog: pytest.LogCaptureFixture
                           ) -> None:
    """`internal_error`, said to have written nothing, its row `failed` with the type of
    the error, the error logged once."""
    assert answer.get("code") == "internal_error", answer
    error = answer["error"]
    assert error.startswith("internal_error: internal error: RuntimeError"), error
    assert "nothing was written" in error, error
    last = daemon.writes()[-1]
    assert (last["id"], last["state"], last["reason"]) == \
        (answer.get("write_id"), "failed", "RuntimeError"), last
    assert _logged(caplog) == 1


def _update(c: Case) -> dict:
    return c.call("update_page", expected_version=c.daemon.version(P2),
                  properties={"Amount": 7})


def _host_a_file(c: Case) -> None:
    """Its Files hold a file Notion hosts, which only the destructive write drops: put
    there in Notion, and read by a pass of the sync."""
    c.fake.page(P2)["properties"]["Files"]["files"] = [HOSTED]
    d = c.daemon
    passes.full_pass(d.conn, d.client, d.settings, d.settings.sources[0], NOW)


def _drop_a_file(c: Case) -> dict:
    return c.call("update_page_destructive", expected_version=c.daemon.version(P2),
                  properties={"Files": [BRIEF]})


def _new_row(c: Case) -> dict:
    return create(c.daemon, c.profile, properties={"Name": "Made by us"})


# The writes of a page `WRITES` does not hold: what is done first, what is sent.
MORE: dict[str, tuple[Callable[[Case], None] | None, Callable[[Case], dict]]] = {
    "update_page": (None, _update),
    "update_page_destructive": (_host_a_file, _drop_a_file),
    "create_page": (None, _new_row),
}
EVERY = [*WRITES, *MORE]


def _sent_case(daemon: Daemon, fake: FakeNotion, what: str) -> tuple[Case, Callable[[], dict]]:
    if what in MORE:
        case = Case(daemon, fake)
        first, send = MORE[what]
        if first is not None:
            first(case)
        daemon.mark = len(fake.requests)
        return case, lambda: send(case)
    case = _ready(daemon, fake, what)
    return case, lambda: WRITES[what][1](case)


@pytest.mark.parametrize("what", EVERY)
def test_a_bug_before_the_first_request_is_answered_and_says_nothing_was_written(
    daemon: Daemon, fake: FakeNotion, breaks, caplog: pytest.LogCaptureFixture, what: str,
) -> None:
    case, send = _sent_case(daemon, fake, what)
    before = _holds(fake, case.page_id)
    breaks("first")

    with caplog.at_level(logging.ERROR, logger="trove.sync.write"):
        answer = send()

    assert_nothing_written(daemon, answer, caplog)
    assert daemon.sent() == []
    assert _holds(fake, case.page_id) == before
    again = send()
    assert again.get("ok") is True, again


@pytest.mark.parametrize("what", EVERY)
def test_a_bug_once_a_request_was_sent_is_an_outcome_unknown(
    daemon: Daemon, fake: FakeNotion, breaks, what: str,
) -> None:
    _case, send = _sent_case(daemon, fake, what)
    breaks("sent")

    answer = send()

    assert answer.get("code") == "outcome_unknown", answer
    assert len(daemon.sent()) == 1
    assert daemon.writes()[-1]["state"] in ("failed", "unknown")


@pytest.mark.parametrize("what", EVERY)
def test_a_database_that_fails_at_any_step_leaves_an_honest_answer(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, what: str,
) -> None:
    case, send = _sent_case(daemon, fake, what)

    assert_honest_at_every_step(daemon, FailingDatabase(monkeypatch), send, lambda: _holds(fake, case.page_id))
