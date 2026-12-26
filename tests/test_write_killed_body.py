"""An append_body whose process was killed among its requests, or whose last answer was lost:
what its revert does then.

The process is a real one, the daemon of `daemon.py` started by another Python and killed by
SIGKILL as Notion, the fake on 127.0.0.1, takes a request of the write. The next daemon opens
the same database. Every id and text is invented.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from daemon import P1, Daemon
from fake_notion import FakeNotion
from test_append_body import _append
from test_body import block
from test_read_body import _put
from test_write_place_repeat import _going_on
from test_write_stopped import _row, started  # noqa: F401 - a fixture
from test_write_trash_window import break_reads

APPENDS = rf"^/v1/blocks/{P1}/children$"
LANDS = pytest.mark.parametrize("landed", [True, False], ids=["landed", "not_landed"])
TEXT = "\n\n".join(f"line {n}" for n in range(101)) + "\n"  # two requests: 100 and 1

_CHILD = """
import sys, time
from pathlib import Path
from types import SimpleNamespace
from daemon import Daemon
Daemon(Path(sys.argv[1]), SimpleNamespace(base_url=sys.argv[2], requests=[]))
print("ready", flush=True)
time.sleep(60)
"""


def _killed(daemons: list[Daemon], root: Path, fake: FakeNotion, method: str, path: str,
            nth: int, landed: bool, **request: object) -> tuple[Daemon, int]:
    """The daemon started after another process was killed as its `nth` request of `method`
    to `path` came to Notion, `landed` or not, and the row of the write."""
    version = daemons[-1].read_ok()["body_version"]
    daemons[-1].close()
    child = subprocess.Popen([sys.executable, "-c", _CHILD, str(root), fake.base_url],
                             stdout=subprocess.PIPE, text=True)

    def kill() -> None:
        child.kill()
        child.wait()  # before Notion answers: the process never sees the answer

    try:
        assert child.stdout is not None and child.stdout.readline() == "ready\n"
        fake.fail(path, 502, 1, method=method, after=nth - 1, applied=landed, then=kill)
        try:
            Daemon.call(daemons[-1], profile="wide", page_id=P1,
                        expected_body_version=version, **request)
        except (OSError, ValueError):
            pass  # the socket of a process killed answers nothing
        assert child.wait(timeout=20) == -9
    finally:
        child.kill()
        child.wait()
        assert child.stdout is not None
        child.stdout.close()
    daemons.append(Daemon(root, fake))
    row = daemons[-1].writes()[-1]
    assert (row["state"], row["reason"]) == ("unknown", "daemon_stopped"), row
    return daemons[-1], row["id"]


def _undone(d: Daemon, write_id: int) -> None:
    """The write reverted, by as many calls as it takes."""
    for _ in range(5):
        answer = d.revert(write_id, profile="wide")
        assert answer["ok"] is True, answer
        if not answer["left"]:
            return
    raise AssertionError(answer)


def _sent(d: Daemon) -> list[str]:
    return [m for m, _path in d.since_mark() if m != "GET"]


# -- append_body -----------------------------------------------------------------------


def test_the_row_of_an_append_holds_what_landed_after_each_answer(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    kept: list[dict] = []
    real = daemon.client.append_block_children

    def seen(parent: str, request: dict) -> dict:
        kept.append(json.loads(daemon.writes()[-1]["after_json"] or "{}"))
        return real(parent, request)

    monkeypatch.setattr(daemon.client, "append_block_children", seen)
    done = _append(daemon, TEXT)

    assert done["ok"] is True, done
    assert [k.get("written") for k in kept] == [None, 100]
    assert kept[1]["of"] == 101 and len(kept[1]["made"]) == 100 and kept[1]["made_whole"]
    assert "left_as" not in json.loads(_row(daemon, done["write_id"])["after_json"])


def test_an_append_killed_before_its_second_request_landed_is_reverted(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    before = started[-1].read_ok()["markdown"]
    d, write_id = _killed(started, short_dir, fake, "PATCH", APPENDS, 2, False,
                          op="append_body", markdown=TEXT)
    assert "line 99" in d.read_ok()["markdown"]

    _undone(d, write_id)

    assert d.read_ok()["markdown"] == before
    assert _row(d, write_id)["reverted_by"] is not None


@pytest.mark.parametrize("nth", [2, 3])
def test_an_append_killed_at_a_nested_request_is_reverted_whole(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, nth: int  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    before = started[-1].read_ok()["markdown"]
    d, write_id = _killed(started, short_dir, fake, "PATCH", r"^/v1/blocks/[^/]+/children$", nth,
                          False, op="append_body",
                          markdown="".join(f"{'  ' * n}- level {n}\n" for n in range(7)))
    assert json.loads(_row(d, write_id)["after_json"])["written"] == 3 * (nth - 1)

    _undone(d, write_id)

    assert d.read_ok()["markdown"] == before


def test_an_append_killed_as_its_second_request_landed_names_the_blocks_known(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    d, write_id = _killed(started, short_dir, fake, "PATCH", APPENDS, 2, True,
                          op="append_body", markdown=TEXT)
    made = json.loads(_row(d, write_id)["after_json"])["made"]
    d.mark = len(fake.requests)

    for _ in range(2):
        answer = d.revert(write_id, profile="wide")
        assert answer["code"] == "invalid_value", answer
        assert "100 of 101 blocks" in answer["error"], answer
        assert "one more request of it may have landed" in answer["error"], answer
        assert made[0] in answer["error"] and made[-1] in answer["error"], answer
    assert _sent(d) == [] and _row(d, write_id)["state"] == "unknown"


def test_an_append_killed_then_edited_inside_is_not_reverted(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    d, write_id = _killed(started, short_dir, fake, "PATCH", APPENDS, 2, False,
                          op="append_body", markdown=TEXT)
    made = json.loads(_row(d, write_id)["after_json"])["made"]
    edited = d.call(op="update_block", profile="wide", page_id=P1, block_id=made[3],
                    markdown="a person's words",
                    expected_body_version=d.read_ok()["body_version"])
    assert edited["ok"] is True, edited
    d.mark = len(fake.requests)

    answer = d.revert(write_id, profile="wide")

    assert answer["code"] == "invalid_value" and made[3] in answer["error"], answer
    assert _sent(d) == []


@LANDS
def test_an_append_killed_at_its_first_request(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, landed: bool  # noqa: F811
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    d, write_id = _killed(started, short_dir, fake, "PATCH", APPENDS, 1, landed,
                          op="append_body", markdown="x\n")
    d.mark = len(fake.requests)

    answer = d.revert(write_id, profile="wide")

    row = _row(d, write_id)
    assert answer["code"] == "invalid_value" and _sent(d) == [], answer
    if landed:
        assert "is unknown" in answer["error"] and row["state"] == "unknown", answer
    else:
        assert "did not land" in answer["error"], answer
        assert (row["state"], row["reason"]) == ("failed", "not_landed"), row


def test_an_append_whose_second_answer_was_lost_and_its_body_not_read_is_reverted(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.read_ok()["markdown"]
    fake.fail(APPENDS, 502, 1, method="PATCH", after=1,
              then=lambda: break_reads(daemon, fake, r"^/v1/blocks/", "stops"))
    lost = _append(daemon, TEXT)
    assert lost["code"] == "outcome_unknown", lost
    _going_on(daemon, fake)

    _undone(daemon, lost["write_id"])

    assert daemon.read_ok()["markdown"] == before


def test_what_an_append_writes_to_the_disk(daemon: Daemon, fake: FakeNotion) -> None:
    """One row changed for each of its ten requests, by its ids alone, whatever the text."""
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.conn.total_changes
    done = _append(daemon, "\n\n".join(f"line {n} {'x' * 200}" for n in range(1000)) + "\n")
    assert done["ok"] is True, done
    assert daemon.conn.total_changes - before <= 10 + 10
    assert len(_row(daemon, done["write_id"])["after_json"]) < 45_000
