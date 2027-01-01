"""What a write makes or changes, moved or edited while a read of the write waits, before
its first request: a page made under a page, every write of level `admin`, a comment on
a block.

As for the writes of a page (`test_write_first_request`), what was looked at before the
first request is looked at again where the client had to wait on a read since, and with
no wait the requests are those there were. The admin writes are those of
`test_write_admin_repeat`. Every id, name and value is invented.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from daemon import DS_MAIN, O21, P2, Daemon
from fake_notion import FakeNotion
from test_body import block
from test_create_database import make
from test_read_body import _put
from test_write_admin import schema_call
from test_write_admin_repeat import (
    COUNTING,
    DATABASES,
    DB_OTHER,
    REVERTED_DATABASES,
    Ready,
    Write,
    _assert_not_sent_again,
    _done,
    _plain,
    _put_into,
    _read_by_look,
    _state,
)
from test_write_admin_repeat import PROFILES as ADMIN_PROFILES
from test_write_admin_repeat import WRITES as ADMIN_WRITES
from test_write_create import create
from test_write_first_request import (
    OF_PAGE,
    PAGE,
    PROFILES,
    UNDER_STRAY,
    _assert_not_sent,
)
from test_write_nested_place import _pause
from test_write_outside import outside_daemon  # noqa: F401
from test_write_place_repeat import _assert_failed, _wait_out

from trove.notion import LOOKS_MAX

# A data source Trove does not sync.
STRANGER = "00000000-0000-4000-8000-0000000000e9"

# Writes whose look reads more than one thing, so that a change can come after it is read.
UNDER_PAGE = {
    "create_page": Write("POST", _plain(
        lambda d, profile: create(d, profile, parent={"page_id": PAGE},
                                  properties={"title": "New"}), PAGE), "area"),
    "create_database in a page in a page": Write("POST", _plain(
        lambda d, profile: make(d, profile, parent=PAGE), PAGE), "root_admin"),
}
LOSING = {
    "delete_property": {"op": "delete_property", "property": "Files"},
    "change_type": {"op": "change_type", "property": "Files", "type": "rich_text"},
}


def _losing(change: dict) -> Write:
    return Write("PATCH", _plain(lambda d, profile: schema_call(
        d, [change], profile=profile, op="update_schema_destructive"), DS_MAIN))


WITH_FILES = {f"{op} of files": _losing(change) for op, change in LOSING.items()}
WRITES = UNDER_PAGE | WITH_FILES | ADMIN_WRITES


def _ready(d: Daemon, fake: FakeNotion, what: str, profile: str | None = None) -> Ready:
    d.profiles_path.write_text(ADMIN_PROFILES + PROFILES.replace("[profiles.both]",
                                                                 "[profiles.area_both]"))
    write = WRITES[what]
    ready = write.ready(d, profile or write.profile)
    d.mark = len(fake.requests)
    return ready


def _is_read(method: str, path: str) -> bool:
    return method == "GET" or path.endswith("/query")


def _asked(d: Daemon, fake: FakeNotion) -> list[str]:
    """What was read before the first request that writes, by id; a query is `query`."""
    out: list[str] = []
    for method, path, _body, _headers in d.requests():
        if not _is_read(method, path):
            break
        out.append(path.rpartition("/")[2])
    return out


def _writes(d: Daemon, fake: FakeNotion) -> list[str]:
    return [p for m, p, _b, _h in d.requests() if not _is_read(m, p)]


def _look(fake: FakeNotion, what: str, target: str) -> list[str]:
    """What one look of the write reads."""
    if what in UNDER_PAGE:
        return [PAGE, OF_PAGE.removesuffix("$").rpartition("/")[2], PAGE]
    if what in WITH_FILES:
        return [DS_MAIN, "query", DS_MAIN]
    look = _read_by_look(what, target)
    if look[0] == "":  # the data source of the database made by the test
        look[0] = fake.database(target)["data_sources"][0]["id"]
    return look


def _count(fake: FakeNotion, what: str, target: str) -> list[str]:
    """What the write reads once more, after its first look: a page of the rows of each
    data source of the database it trashes."""
    return ["query"] * len(fake.database(target)["data_sources"]) if what in COUNTING else []


def _wait_on(fake: FakeNotion, read: str, then: Callable[[], object] = lambda: None, *,
             status: int = 429, after: int = 0) -> None:
    """The read of `read` is answered `status` once, and `then` runs meanwhile."""
    fake.fail(f"/{read}$", status, 1, code="rate_limited", retry_after="30", then=then,
              method="POST" if read == "query" else "GET", after=after)


def _refused(d: Daemon, fake: FakeNotion, ready: Ready, code: str) -> dict:
    answer = ready.send()
    _assert_failed(d, answer, code)
    assert _writes(d, fake) == []
    return answer


# -- what changed while a read waited -------------------------------------------------


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("what", UNDER_PAGE)
def test_nothing_is_made_under_a_page_that_left_the_area_while_a_read_waited(
    daemon: Daemon, fake: FakeNotion, what: str, status: int
) -> None:
    """The first look sees it: the page is read again after the one above it."""
    ready = _ready(daemon, fake, what)
    _wait_on(fake, _look(fake, what, PAGE)[1], lambda: fake.set_parent(PAGE, UNDER_STRAY),
             status=status)

    answer = ready.send()

    assert answer.get("code") == "forbidden", answer
    assert daemon.writes()[-1]["state"] == "refused"
    assert _writes(daemon, fake) == []


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("what", sorted(REVERTED_DATABASES))
def test_a_database_the_level_left_while_a_read_waited_is_not_reverted(
    daemon: Daemon, fake: FakeNotion, what: str, status: int
) -> None:
    """A revert reads the database by the id its row names, and takes the level on
    what it holds: a data source Trove does not sync came in while that read waited.
    The look is that one read, so it sees the change: refused, nothing written."""
    ready = _ready(daemon, fake, what)
    _stranger(fake)
    held: list[object] = []

    def come_in() -> None:
        _put_into(fake, STRANGER, ready.target)
        held.append(_state(fake))

    _wait_on(fake, ready.target, come_in, status=status)

    answer = ready.send()

    assert answer["code"] == "forbidden" and STRANGER in answer["error"], answer
    assert daemon.writes()[-1]["state"] == "refused"
    assert _writes(daemon, fake) == []
    assert [_state(fake)] == held
    assert set(_asked(daemon, fake)) == {ready.target}


@pytest.mark.parametrize("what", sorted(REVERTED_DATABASES))
def test_a_revert_waiting_to_be_sent_again_reads_the_database_by_its_id_again(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """The level is taken anew on what the database holds after the wait: a data
    source Trove does not sync came in, so it is not sent again."""
    ready = _ready(daemon, fake, what)
    _stranger(fake)

    error = _assert_not_sent_again(daemon, fake, what, ready,
                                   lambda: _put_into(fake, STRANGER, ready.target),
                                   "forbidden")

    assert STRANGER in error
    reads = [p.rpartition("/")[2] for m, p, _b, _h in daemon.requests()
             if m == "GET"]
    # Before the count of the rows and after it, and after the wait.
    assert reads == [ready.target] * (3 if what in COUNTING else 2), reads


@pytest.mark.parametrize("what", COUNTING)
def test_a_database_changed_while_its_rows_are_counted_is_not_trashed(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    """The rights are checked again after the count."""
    ready = _ready(daemon, fake, what)
    _stranger(fake)
    held: list[object] = []

    def come_in() -> None:
        if fake.requests[-1][1].endswith("/query") and not held:
            _put_into(fake, STRANGER, ready.target)
            held.append(_state(fake))

    fake.slow("POST", come_in)

    answer = _refused(daemon, fake, ready, "forbidden")

    assert STRANGER in answer["error"]
    assert [_state(fake)] == held


def _stranger(fake: FakeNotion) -> None:
    fake.add_source(STRANGER, {"title": [], "properties": {
        "Name": {"id": "snam", "name": "Name", "type": "title", "title": {}}}})


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("what", sorted(set(DATABASES) - REVERTED_DATABASES))
def test_a_database_the_collection_left_while_a_read_waited_is_not_written(
    daemon: Daemon, fake: FakeNotion, what: str, status: int
) -> None:
    ready = _ready(daemon, fake, what)
    ds_id = _look(fake, what, ready.target)[0]
    held: list[object] = []

    def leave() -> None:
        _put_into(fake, ds_id, DB_OTHER)
        held.append(_state(fake))

    _wait_on(fake, ready.target, leave, status=status)

    answer = _refused(daemon, fake, ready, "version_conflict")

    assert DB_OTHER in answer["error"]
    assert [_state(fake)] == held


@pytest.mark.parametrize("what", WITH_FILES)
def test_a_schema_edited_while_the_read_of_the_files_waited_is_not_written(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    ready = _ready(daemon, fake, what)
    extra = {"id": "eext", "name": "Extra", "type": "checkbox", "checkbox": {}}
    _wait_on(fake, "query", lambda: fake.source(DS_MAIN)["properties"].update(Extra=extra))

    answer = ready.send()

    assert answer.get("code") == "version_conflict" and "Extra" in answer["error"], answer
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"]) == ("refused", "version_conflict"), row
    assert _writes(daemon, fake) == []


# -- a wait with nothing changed, and no wait -----------------------------------------


@pytest.mark.parametrize("what", WRITES)
def test_a_write_nothing_stands_against_goes_after_one_more_look(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    ready = _ready(daemon, fake, what)
    look, count = _look(fake, what, ready.target), _count(fake, what, ready.target)
    _wait_on(fake, look[-1], after=look.count(look[-1]) - 1)

    _done(ready.send())

    assert _asked(daemon, fake) == [*look, look[-1], *count, *look]
    assert len(_writes(daemon, fake)) == 1


@pytest.mark.parametrize("what", WRITES)
def test_with_no_wait_the_requests_are_those_there_were(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    ready = _ready(daemon, fake, what)
    look, count = _look(fake, what, ready.target), _count(fake, what, ready.target)

    _done(ready.send())

    # After the count the look is taken again.
    assert _asked(daemon, fake) == [*look, *count, *(look if count else [])]
    assert len(_writes(daemon, fake)) == 1


@pytest.mark.parametrize("what", WRITES)
def test_a_look_that_waits_every_time_stops_the_write_before_it_is_sent(
    daemon: Daemon, fake: FakeNotion, what: str
) -> None:
    ready = _ready(daemon, fake, what)
    look, count = _look(fake, what, ready.target), _count(fake, what, ready.target)
    waits = look.count(look[-1])
    for n in range((1 + LOOKS_MAX) * waits):
        _wait_on(fake, look[-1], after=n)

    answer = _refused(daemon, fake, ready, "notion_error")

    assert "waited" in answer["error"], answer
    assert len(_asked(daemon, fake)) == (1 + LOOKS_MAX) * (len(look) + waits) + len(count)


# -- a comment on a block --------------------------------------------------------------


def _blocks(d: Daemon, fake: FakeNotion) -> list[dict]:
    """The body of P2: `a`, and after it a toggle, whose children are read after `a`."""
    d.profiles_path.write_text(PROFILES)
    blocks = [block("paragraph", "a"), block("toggle", "b", children=[block("paragraph", "c")])]
    _put(fake, P2, blocks)
    d.mark = len(fake.requests)
    return fake._children[P2]


def _note(d: Daemon, **asked: object) -> dict:
    return d.call(op="add_comment", profile="area", page_id=P2, text="note", anchor="a",
                  **asked)


def _to_another_page(fake: FakeNotion) -> None:
    fake._children.setdefault(O21, []).append(fake._children[P2].pop(0))


def test_a_block_moved_to_another_page_while_a_read_waited_gets_no_comment(
    daemon: Daemon, fake: FakeNotion
) -> None:
    toggle = _blocks(daemon, fake)[1]["id"]
    _pause(fake, f"^/v1/blocks/{toggle}/children", lambda: _to_another_page(fake))

    answer = _note(daemon)

    _assert_not_sent(daemon, fake, answer, "version_conflict")
    assert "no longer in the body" in answer["error"], answer
    assert fake.comments() == []


def test_a_block_moved_where_the_integration_cannot_read_it_gets_no_comment(
    daemon: Daemon, fake: FakeNotion
) -> None:
    at, toggle = (b["id"] for b in _blocks(daemon, fake))

    def away() -> None:
        _to_another_page(fake)
        fake.fail(f"^/v1/blocks/{at}$", 404, times=10, code="object_not_found",
                  method="GET")

    _pause(fake, f"^/v1/blocks/{toggle}/children", away)

    answer = _note(daemon)

    _assert_not_sent(daemon, fake, answer, "version_conflict")
    assert "no longer in the body" in answer["error"], answer
    assert fake.comments() == []


def test_a_block_moved_while_its_comments_were_read_gets_no_reply(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _blocks(daemon, fake)
    first = _done(_note(daemon))
    daemon.mark = len(fake.requests)
    _pause(fake, "^/v1/comments", lambda: _to_another_page(fake))

    answer = _note(daemon, discussion_id=first["discussion_id"])

    _assert_not_sent(daemon, fake, answer, "version_conflict")
    assert len(fake.comments()) == 1


def test_a_block_moved_while_the_comment_waits_to_be_sent_again_gets_none(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _blocks(daemon, fake)
    _wait_out(fake, "POST", lambda: _to_another_page(fake))

    answer = _note(daemon)

    _assert_failed(daemon, answer, "version_conflict")
    assert len(_writes(daemon, fake)) == 1
    assert fake.comments() == []


def test_the_key_of_a_comment_on_a_block_that_moved_is_free(
    daemon: Daemon, fake: FakeNotion
) -> None:
    toggle = _blocks(daemon, fake)[1]["id"]
    _pause(fake, f"^/v1/blocks/{toggle}/children", lambda: _to_another_page(fake))
    refused = _note(daemon, idempotency_key="note-1")
    fake._children[P2].insert(0, fake._children[O21].pop())

    answer = _done(_note(daemon, idempotency_key="note-1"))

    assert refused["code"] == "version_conflict", refused
    assert [c["id"] for c in fake.comments()] == [answer["comment_id"]]


@pytest.mark.parametrize("waits", [False, True])
def test_the_block_is_looked_at_again_only_after_a_wait(
    daemon: Daemon, fake: FakeNotion, waits: bool
) -> None:
    """The page once more besides, right before the comment."""
    at, toggle = (b["id"] for b in _blocks(daemon, fake))
    if waits:
        _pause(fake, f"^/v1/blocks/{toggle}/children")

    _done(_note(daemon))

    asked = [p for _m, p, _b, _h in daemon.requests()]
    assert asked.count(f"/v1/blocks/{at}") == waits
    assert asked.count(f"/v1/pages/{P2}") == 2 + waits
    assert len(_writes(daemon, fake)) == 1
