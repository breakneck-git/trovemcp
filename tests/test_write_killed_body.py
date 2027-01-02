"""An append_body and a delete_blocks whose process was killed among their requests, or whose
last answer was lost: what their revert does then.

The process is a real one, the daemon of `daemon.py` started by another Python and killed by
SIGKILL as Notion, the fake on 127.0.0.1, takes a request of the write. The next daemon opens
the same database. Every id and text is invented.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from daemon import P1, P2, Daemon
from fake_notion import FakeNotion
from test_append_body import _append
from test_body import block
from test_delete_blocks import HISTORY, SEE, _delete
from test_read_body import _put
from test_write_place_repeat import _going_on
from test_write_stopped import _restart, _row, started  # noqa: F401 - a fixture
from test_write_trash_window import break_reads

from trove.settings import bare
from trove.sync import write_journal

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
    if request["op"] != "revert":  # which is given the write, and no page
        request |= {"page_id": P1,
                    "expected_body_version": daemons[-1].read_ok()["body_version"]}
    daemons[-1].close()
    # pytest puts the directory of the tests on its own path: the child is given that path.
    child = subprocess.Popen([sys.executable, "-c", _CHILD, str(root), fake.base_url],
                             env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
                             stdout=subprocess.PIPE, text=True)

    def kill() -> None:
        child.kill()
        child.wait()  # before Notion answers: the process never sees the answer

    try:
        assert child.stdout is not None and child.stdout.readline() == "ready\n"
        fake.fail(path, 502, 1, method=method, after=nth - 1, applied=landed, then=kill)
        try:
            Daemon.call(daemons[-1], profile="wide", **request)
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


def test_an_update_killed_as_it_read_the_body_is_told_as_any_that_may_not_have_landed(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    """Its row names no block yet: that is how the write leaves it, nothing spoiled it."""
    _put(fake, P1, [block("paragraph", "kept")])
    d, write_id = _killed(started, short_dir, fake, "GET", f"^/v1/blocks/{P1}/children", 1, False,
                          op="update_block", block_id=fake.block_ids(P1)[0], markdown="new\n")
    assert _row(d, write_id)["after_json"] is None

    for dry_run in (True, False):
        answer = d.revert(write_id, profile="wide", dry_run=dry_run)
        assert answer["code"] == "invalid_value", answer
        assert f"write {write_id} is unknown: it may or may not have landed" in answer["error"]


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
        assert "then there is nothing more to revert" in answer["error"], answer
        assert ("delete_blocks those nobody edited since, themselves or a block inside them, of "
                "the blocks the write wrote") in answer["error"], answer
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
    assert ("is unknown" if landed else "did not land so far") in answer["error"], answer
    assert (row["state"], row["reason"]) == ("unknown", "daemon_stopped"), row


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


# -- delete_blocks ---------------------------------------------------------------------


def _five(fake: FakeNotion) -> list[dict]:
    blocks = [block("paragraph", text) for text in ("a", "b", "c", "d", "e")]
    _put(fake, P1, blocks)
    return blocks


@LANDS
def test_a_delete_killed_with_a_block_left_after_those_trashed_says_they_stay_in_the_trash(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, landed: bool  # noqa: F811
) -> None:
    ids = [b["id"] for b in _five(fake)]
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 2, landed,
                          op="delete_blocks", block_ids=ids[2:])
    went = ids[2:4] if landed else ids[2:3]

    answer = d.revert(write_id, profile="wide")

    # `e` and, not landed, `d` stood after what went: Notion brings a block back to the end.
    assert answer["code"] == "invalid_value", answer
    assert "did not stand at the end" in answer["error"], answer
    # Nor were they read there: someone may have moved one to another page.
    assert f"they stay in the trash: {SEE}{HISTORY}" in answer["error"], answer
    row = _row(d, write_id)
    assert row["state"] == "failed" and json.loads(row["after_json"])["trashed_ids"] == went, row


@LANDS
def test_a_delete_killed_at_its_last_request_is_reverted_with_an_edit_elsewhere_kept(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, landed: bool  # noqa: F811
) -> None:
    ids = [b["id"] for b in _five(fake)]
    before = started[-1].read_ok()["markdown"]
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 2, landed,
                          op="delete_blocks", block_ids=[ids[4], ids[3]])
    edited = d.call(op="update_block", profile="wide", page_id=P1, block_id=ids[0],
                    markdown="a person's words",
                    expected_body_version=d.read_ok()["body_version"])
    assert edited["ok"] is True, edited

    _undone(d, write_id)

    assert d.read_ok()["markdown"] == before.replace("a\n", "a person's words\n", 1)
    assert _row(d, write_id)["reverted_by"] is not None


def test_a_delete_killed_before_its_first_request_landed_has_nothing_to_revert_so_far(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    ids = [b["id"] for b in _five(fake)]
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 1, False,
                          op="delete_blocks", block_ids=ids[3:])

    answer = d.revert(write_id, profile="wide")

    assert answer["code"] == "invalid_value" and "did not land so far" in answer["error"], answer
    assert f"if block {ids[3]} goes there, bring it back from the page history" \
        in answer["error"], answer
    row = _row(d, write_id)
    assert (row["state"], row["reason"]) == ("unknown", "daemon_stopped"), row


@pytest.mark.parametrize("changed", ["moved", "added after"])
def test_a_delete_killed_then_its_blocks_moved_is_not_reverted(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, changed: str,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """A block of it that stands on another page is not in the body, and not in the trash."""
    ids = [b["id"] for b in _five(fake)]
    d, write_id = _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", 2, False,
                          op="delete_blocks", block_ids=[ids[4], ids[3]])
    if changed == "moved":
        real = d.client.get_block
        monkeypatch.setattr(d.client, "get_block", lambda block_id: {
            **real(block_id), **({"in_trash": False} if block_id == ids[4] else {})})
    else:
        assert _append(d, "a person's words\n")["ok"] is True
    d.mark = len(fake.requests)

    answer = d.revert(write_id, profile="wide")

    assert answer["code"] == "invalid_value" and "is unknown" in answer["error"], answer
    assert ids[4] in answer["error"] and _sent(d) == [], answer
    assert _row(d, write_id)["state"] == "unknown"


def _nested(fake: FakeNotion) -> dict[str, str]:
    """The ids of a body with children under a block of it, by their texts."""
    inner = [block("paragraph", text) for text in ("x", "y")]
    blocks = [block("paragraph", "a"), {**block("toggle", "t"), "has_children": True,
                                        "children": inner},
              block("paragraph", "c"), block("paragraph", "d")]
    _put(fake, P1, blocks)
    return dict(zip("atcdxy", [b["id"] for b in blocks + inner], strict=True))


# The blocks trashed, to the last of their parents, all of them landed.
ENDS = {"of the page": "d", "of a block": "y", "all of a block": "yx", "of two parents": "dy",
        "all of the page": "dcta"}


def _all_trashed(started: list[Daemon], short_dir: Path, fake: FakeNotion,  # noqa: F811
                 block_ids: list[str]) -> tuple[Daemon, int]:
    return _killed(started, short_dir, fake, "DELETE", r"^/v1/blocks/", len(block_ids), True,
                   op="delete_blocks", block_ids=block_ids)


@pytest.mark.parametrize("names", ENDS.values(), ids=ENDS)
def test_a_delete_killed_with_all_of_it_landed_is_reverted(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, names: str  # noqa: F811
) -> None:
    ids = _nested(fake)
    before = started[-1].read_ok()["markdown"]
    d, write_id = _all_trashed(started, short_dir, fake, [ids[n] for n in names])

    _undone(d, write_id)

    assert d.read_ok()["markdown"] == before


@pytest.mark.parametrize(("names", "parent", "edit"), [
    ("d", "page", "added"), ("d", "page", "deleted"), ("d", "page", "moved"),
    ("y", "t", "added"), ("y", "t", "replaced"),
    ("yx", "t", "added"), ("dcta", "page", "added"),
    ("dy", "page", "added"), ("dy", "t", "added"),
])
def test_a_delete_killed_with_all_of_it_landed_then_the_end_edited_is_not_reverted(
    started: list[Daemon], short_dir: Path, fake: FakeNotion, names: str,  # noqa: F811
    parent: str, edit: str
) -> None:
    """The blocks would come back after what a person put there, not where they stood."""
    ids = _nested(fake)
    d, write_id = _all_trashed(started, short_dir, fake, [ids[n] for n in names])
    under = P1 if parent == "page" else ids[parent]
    stand = d.client.block_children(under)["results"]
    if edit == "added":
        stand.append(block("paragraph", "a person's words"))
    elif edit == "replaced":
        stand[-1] = block("paragraph", "a person's words")
    elif edit == "deleted":
        stand.pop()
    else:
        stand.insert(0, stand.pop())
    fake.put_children(under, stand)
    if parent == "t":  # as Notion says of a block that has children
        fake.put_children(P1, [{**b, "has_children": True} if b["id"] == ids["t"] else b
                               for b in d.client.block_children(P1)["results"]])
    left = d.read_ok()["markdown"]
    d.mark = len(fake.requests)

    answer = d.revert(write_id, profile="wide")

    assert answer["code"] == "invalid_value" and "is unknown" in answer["error"], answer
    assert all(ids[n] in answer["error"] for n in names) and _sent(d) == [], answer
    assert _row(d, write_id)["state"] == "unknown"
    assert d.read_ok()["markdown"] == left


def test_a_delete_journaled_without_what_stood_before_its_blocks_is_refused(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    d, write_id = _all_trashed(started, short_dir, fake, [_nested(fake)["d"]])
    with d.conn:
        d.conn.execute("UPDATE writes SET after_json = json_remove(after_json, '$.stood_after') "
                       "WHERE id = ?", (write_id,))
    d.mark = len(fake.requests)

    answer = d.revert(write_id, profile="wide")

    assert answer["code"] == "invalid_value", answer
    assert "is unknown: it may or may not have landed" in answer["error"], answer
    assert _sent(d) == []


@pytest.mark.parametrize("said", [{}, {P1: None, P2: None}], ids=["lacks one", "has one more"])
def test_a_delete_whose_row_tells_what_stood_before_the_blocks_of_other_parents_is_refused(
    started: list[Daemon], short_dir: Path, fake: FakeNotion,  # noqa: F811
    said: dict[str, None]
) -> None:
    ids = [b["id"] for b in _five(fake)]
    d, write_id = _all_trashed(started, short_dir, fake, ids)
    with d.conn:
        d.conn.execute("UPDATE writes SET after_json = json_set(after_json, '$.stood_after', "
                       "json(?)) WHERE id = ?", (json.dumps(said), write_id))
    d.mark = len(fake.requests)

    answer = d.revert(write_id, profile="wide")

    assert answer["code"] == "invalid_value", answer
    assert "'stood_after'" in answer["error"] and "by hand" in answer["error"], answer
    assert _sent(d) == [] and _row(d, write_id)["state"] == "unknown"


def test_what_stood_before_the_blocks_is_known_by_the_id_of_their_parent_with_no_dashes_too(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    ids = _nested(fake)
    d, write_id = _all_trashed(started, short_dir, fake, [ids["d"], ids["y"]])
    after = json.loads(_row(d, write_id)["after_json"])
    after["stood_after"] = {bare(parent): held for parent, held in after["stood_after"].items()}
    with d.conn:
        d.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                       (json.dumps(after), write_id))

    _undone(d, write_id)


def test_a_delete_of_an_older_version_whose_outcome_is_unknown_is_refused_as_before(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    ids = [b["id"] for b in _five(fake)]
    d = started[-1]
    done = _delete(d, ids[3:])
    with d.conn:  # as that version left the row: where the blocks stood, and no `left`
        d.conn.execute("UPDATE writes SET state = 'pending', reason = NULL, version_after = NULL, "
                       "after_json = json_remove(after_json, '$.left', '$.trashed_ids') "
                       "WHERE id = ?", (done["write_id"],))
    d = _restart(started, short_dir, fake)

    answer = d.revert(done["write_id"], profile="wide")

    assert answer["code"] == "invalid_value", answer
    assert "is unknown: it may or may not have landed" in answer["error"], answer


def test_a_row_that_cannot_take_what_landed_does_not_stop_the_append(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])
    real = write_journal.Journal.update

    def update(self: write_journal.Journal, **fields: object) -> None:
        if "left_as" in str(fields.get("after_json")):
            raise sqlite3.OperationalError("database is locked")
        real(self, **fields)

    monkeypatch.setattr(write_journal.Journal, "update", update)

    done = _append(daemon, TEXT)

    assert done["ok"] is True, done
    assert "line 99" in daemon.read_ok()["markdown"]


def test_an_append_whose_second_answer_was_lost_and_its_body_read_is_reverted(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its row keeps the version of the body read then: the revert goes by that."""
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.read_ok()["markdown"]
    fake.fail(APPENDS, 502, 9, method="PATCH", after=1)
    lost = _append(daemon, TEXT)
    fake.clear_failures()
    assert _row(daemon, lost["write_id"])["state"] == "unknown", lost

    answer = daemon.revert(lost["write_id"])

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["markdown"] == before


def test_an_append_whose_last_answer_was_lost_after_it_landed_and_its_body_read_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its row keeps no body left to tell the block of that request by."""
    _put(fake, P1, [block("paragraph", "kept")])
    fake.fail(APPENDS, 502, 1, method="PATCH", after=1, applied=True)
    lost = _append(daemon, TEXT)
    daemon.mark = len(fake.requests)

    answer = daemon.revert(lost["write_id"])

    assert answer["code"] == "invalid_value" and "100 of 101" in answer["error"], answer
    assert daemon.sent() == []


def test_a_delete_killed_that_landed_whole_is_kept_as_done_with_no_reason(
    started: list[Daemon], short_dir: Path, fake: FakeNotion  # noqa: F811
) -> None:
    d, write_id = _all_trashed(started, short_dir, fake, [_nested(fake)["d"]])

    d.revert(write_id, profile="wide", dry_run=True)

    row = _row(d, write_id)
    assert (row["state"], row["reason"]) == ("done", None)


def test_what_an_append_writes_to_the_disk(daemon: Daemon, fake: FakeNotion) -> None:
    """One row changed for each of its ten requests, by its ids alone, whatever the text."""
    _put(fake, P1, [block("paragraph", "kept")])
    before = daemon.conn.total_changes
    done = _append(daemon, "\n\n".join(f"line {n} {'x' * 200}" for n in range(1000)) + "\n")
    assert done["ok"] is True, done
    assert daemon.conn.total_changes - before <= 10 + 10
    assert len(_row(daemon, done["write_id"])["after_json"]) < 45_000
