"""A body read while its page goes to the trash, out of what the profile holds, or both.

What became of a page the profile does not hold is not told: not that it is in the trash
either. So each read of a body that finds it cut by the trash looks at the place of the page
first (`body_read.cut_by_trash`). Once a write went, its answer is of the write.

`P2` is a row of a collection the profile holds, and goes to one it does not. The same of the
pages outside databases is in `test_write_last_look`. Every id and text is invented.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from daemon import DS_MAIN, P2, Daemon
from fake_notion import FakeNotion, database_of
from test_body import block
from test_read_body import _put
from test_write_live_place import MOVED, _body_version
from test_write_move import move_daemon  # noqa: F401 - a fixture
from test_write_place_repeat import _wait_out
from test_write_read_last import Send, _as_asked

BODY = "^/v1/blocks/{}/children"
LONG = "\n\n".join(f"n{n}" for n in range(150))  # two requests


def _call(d: Daemon, op: str, **asked: Any) -> dict:
    return d.call(op=op, profile="old_only", **asked)


def _versioned(d: Daemon, op: str, **asked: Any) -> Send:
    version = _body_version(d)
    return lambda: _call(d, op, page_id=P2, expected_body_version=version, **asked)


def _revert(d: Daemon, first: dict) -> Send:
    return lambda: _call(d, "revert", write_id=first["write_id"])


def _unread(fake: FakeNotion, send: Send) -> dict:
    """The answer of `send`, its body not read after."""
    fake.fail(BODY.format(P2), 401, 99, method="GET", after=1)
    first = send()
    fake.clear_failures()
    return first


def _append(d: Daemon, _fake: FakeNotion) -> tuple[Send, str]:
    return _versioned(d, "append_body", markdown="mine"), P2


def _template(d: Daemon, _fake: FakeNotion) -> tuple[Send, str]:
    return _versioned(d, "apply_template_destructive", template="default"), P2


def _settled(d: Daemon, fake: FakeNotion) -> tuple[Send, str]:
    first = _unread(fake, _append(d, fake)[0])
    assert first["ok"] is True and first["body_version"] is None, first
    return _revert(d, first), P2


def _known_append(d: Daemon, fake: FakeNotion) -> tuple[Send, str]:
    """The answer to the second of its requests was lost, and it did not land."""
    send = _versioned(d, "append_body", markdown=LONG)
    fake.fail(BODY.format(P2), 502, 9, method="PATCH", after=1)
    first = _unread(fake, send)
    assert first.get("code") == "outcome_unknown", first
    return _revert(d, first), P2


def _created(d: Daemon, _fake: FakeNotion) -> tuple[Send, str]:
    made = _call(d, "create_page", parent={"collection": "example_db"},
                 properties={"Name": "Mine"}, body="mine")
    assert made["ok"] is True, made
    return _revert(d, made), made["id"]


def _comment(d: Daemon, _fake: FakeNotion) -> tuple[Send, str]:
    return lambda: _call(d, "add_comment", page_id=P2, text="note", anchor="p1"), P2


READS: dict[str, Callable[[Daemon, FakeNotion], tuple[Send, str]]] = {
    "a write before": _append,
    "a template that erases before": _template,
    "a write not read after, its revert": _settled,
    "an append with no outcome, its revert": _known_append,
    "a page made, its revert": _created,
    "a comment on a block": _comment,
}


def _goes(fake: FakeNotion, page_id: str, where: str) -> None:
    if "trash" in where:
        fake.trash(page_id)
    if "out" in where:
        fake.set_parent(page_id, MOVED)


WHERE = pytest.mark.parametrize(("where", "code"), [
    ("trash and out", "forbidden"), ("trash", "body_not_kept"), ("out", "forbidden")])


def _ready(fake: FakeNotion) -> None:
    fake.set_parent(P2, {"type": "data_source_id", "data_source_id": DS_MAIN})
    _put(fake, P2, [block("paragraph", "p0"), block("paragraph", "p1")])


@WHERE
@pytest.mark.parametrize("what", READS)
def test_a_page_that_goes_while_its_body_is_read_before_a_write(
    daemon: Daemon, fake: FakeNotion, what: str, where: str, code: str
) -> None:
    _ready(fake)
    send, page_id = READS[what](daemon, fake)
    daemon.mark = len(fake.requests)
    _as_asked(fake, f"/v1/blocks/{page_id}/children", lambda: _goes(fake, page_id, where))

    answer = send()

    assert answer.get("code") == code, answer
    assert ("trash" in answer["error"]) == (code == "body_not_kept"), answer
    assert daemon.sent() == []
    # The row says what stopped the write, whatever the answer does.
    if "trash" in where:
        row = daemon.writes()[-1]
        assert (row["state"], row["reason"]) == ("failed", "body_not_kept"), dict(row)


@pytest.mark.parametrize("what", [
    "a write before", "a template that erases before", "a write not read after, its revert",
    "an append with no outcome, its revert"])
def test_a_body_listed_empty_under_a_database_that_goes_while_it_is_read_is_not_gone_by(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """Notion lists nothing under such a page, with no word of the trash: the text is no other
    than the write left, and the refusal does not say that someone changed it."""
    _ready(fake)
    database = database_of(DS_MAIN)
    fake.set_parent(P2, {"type": "data_source_id", "data_source_id": DS_MAIN,
                         "database_id": database})
    send, page_id = READS[what](daemon, fake)
    daemon.mark = len(fake.requests)
    _as_asked(fake, f"/v1/blocks/{page_id}/children",
              lambda: fake.database(database).update(in_trash=True))

    answer = send()

    assert answer.get("code") == "body_not_kept", answer
    assert f"restore database {database} from the trash" in answer["error"], answer
    assert daemon.sent() == []


@WHERE
def test_a_page_that_goes_while_its_body_is_read_before_a_repeat(
    daemon: Daemon, fake: FakeNotion, where: str, code: str
) -> None:
    """The body is read again once the pause of a 429 is over, after the look at the place."""
    _ready(fake)
    send = _versioned(daemon, "replace_body", markdown="mine")
    daemon.mark = len(fake.requests)
    _wait_out(fake, "PATCH", lambda: _as_asked(
        fake, f"/v1/blocks/{P2}/children", lambda: _goes(fake, P2, where)))

    answer = send()

    assert answer.get("code") == code, answer
    assert ("trash" in answer["error"]) == (code == "body_not_kept"), answer
    assert len(daemon.sent()) == 1, daemon.sent()


def test_a_page_in_the_trash_and_in_another_collection_the_profile_holds_is_told_of(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _ready(fake)
    version = _body_version(daemon)
    daemon.mark = len(fake.requests)
    _as_asked(fake, f"/v1/blocks/{P2}/children", lambda: _goes(fake, P2, "trash and out"))

    answer = daemon.call(op="append_body", profile="mover", page_id=P2, markdown="mine",
                         expected_body_version=version)

    assert answer.get("code") == "body_not_kept", answer
    assert f"restore {P2} from the trash" in answer["error"], answer
    assert daemon.sent() == []


def test_a_page_gone_whose_place_nothing_tells_is_not_said_to_be_in_the_trash_for_sure(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its body is listed empty, and the page itself is not given any more: so it is of one
    the integration may not read too."""
    _ready(fake)
    database = database_of(DS_MAIN)
    fake.set_parent(P2, {"type": "data_source_id", "data_source_id": DS_MAIN,
                         "database_id": database})
    send, _page = _append(daemon, fake)

    def gone() -> None:
        fake.database(database).update(in_trash=True)
        fake.fail(f"^/v1/pages/{P2}$", 404, 99, method="GET", code="object_not_found")

    daemon.mark = len(fake.requests)
    _as_asked(fake, f"/v1/blocks/{P2}/children", gone)

    answer = send()

    assert answer.get("code") == "body_not_kept", answer
    assert (f"{P2}, the page or one above it, is in the trash, or the integration has no access "
            "to the page any more: ") in answer["error"], answer
    assert "give the integration access" in answer["error"], answer
    assert daemon.sent() == []


@pytest.mark.parametrize("where", ["trash and out", "trash", "out"])
def test_a_page_that_goes_while_its_body_is_read_after_a_write_is_told_of_the_write(
    daemon: Daemon, fake: FakeNotion, where: str
) -> None:
    _ready(fake)
    send, _page = _append(daemon, fake)
    daemon.mark = len(fake.requests)
    _as_asked(fake, f"/v1/blocks/{P2}/children", lambda: _goes(fake, P2, where), nth=2)

    answer = send()

    assert answer["ok"] is True and answer["written"] == 1, answer
    assert (answer["body_version"] is None) == ("trash" in where), answer
    assert "trash" not in str(answer) and "forbidden" not in str(answer), answer
    assert daemon.writes()[-1]["state"] == "done"
