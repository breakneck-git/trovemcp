"""Whose a row of `writes` is that a call of a second account goes on with, by its
`idempotency_key` or with the same file: the one whose request made it, or may have, for its
answer was lost. One that only finds what the earlier call made, or whose own request Notion
refused, leaves the row that one's.

Every id, name and value is invented; the second account is a uid no account holds.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from daemon import P1, Daemon, sha
from fake_notion import FakeNotion
from support import REFUSED_PORT
from test_attach_file import PDF, Sender
from test_write_accounts import STRANGER, _row
from test_write_create import _broken_create, age, create
from test_write_peer import _with_peer

from trove import write_protocol
from trove.sync import accounts


@pytest.fixture
def of_two(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    """A daemon two accounts write through, that of `os.getuid()` the first to call."""
    d = Daemon(short_dir, fake, accounts=accounts.Accounts(
        {os.getuid(): ("editor",), STRANGER: ("wide", "sender")}))
    yield d
    d.close()


def _by(row: dict) -> tuple[int, str, str, str]:
    return row["peer_uid"], row["caller"], row["profile"], row["profiles_sha"]


def _second_calls(d: Daemon) -> str:
    """The calls from now on come from the other account, and the file of profiles was
    changed meanwhile: its hash now."""
    _with_peer(d, lambda _sock: STRANGER)
    with d.profiles_path.open("a") as file:
        file.write("# changed\n")
    return sha(d.profiles_path)


def _asked(write: str) -> dict[str, Any]:
    return {"op": write, "idempotency_key": "k-two", **(
        {"parent": {"collection": "example_db"}, "properties": {"Name": "Draft"}}
        if write == "create_page" else {"page_id": P1, "text": "Draft"})}


def _lost_post(d: Daemon, fake: FakeNotion, write: str) -> tuple[int, str, str, str]:
    """The POST of the first account lost its answer an hour ago, and made nothing: whose
    its row is."""
    fake.fail("^/v1/(pages|comments)$", 503, times=1, method="POST")
    lost = d.call(caller="first", profile="editor", **_asked(write))
    assert lost["code"] == "outcome_unknown", lost
    age(d, lost["write_id"], 3600)
    return _by(_row(d))


def _send(d: Daemon, **said: str) -> dict:
    one = Sender(d, **said)
    try:
        answer = one.heard()
        if answer != write_protocol.GO:
            return answer
        one.send(PDF)
        return one.heard()
    finally:
        one.leave()


def _lost_file(d: Daemon, fake: FakeNotion, *, landed: bool = False) -> tuple[int, str, str, str]:
    """The first account's request to put its file on the page lost its answer, `landed` or
    not yet: whose its row is. Both accounts may send files from here on."""
    d.profiles_path.write_text("".join(
        f'[profiles.{name}]\nwrite = ["example_db"]\nupload_from = ["{d.root}"]\n'
        for name in ("editor", "sender")))
    fake.fail("/children$", 503, times=1, method="PATCH", applied=landed)
    fake.fail("/file_uploads/[^/]+$", 503, times=99, method="GET")
    lost = _send(d, caller="first", profile="editor")
    fake.clear_failures()
    assert lost["code"] == "outcome_unknown", lost
    return _by(_row(d))


def _lands(d: Daemon) -> None:
    """The request of the first account comes to the page late."""
    upload_id = json.loads(_row(d)["after_json"])["upload_id"]
    d.client.append_block_children(P1, {"children": [{"type": "pdf", "pdf": {
        "type": "file_upload", "file_upload": {"id": upload_id}}}]})


def _committed(d: Daemon) -> tuple[str, tuple[int, str, str, str]]:
    """The state and the names of the one row, as a daemon started now would find it."""
    conn = sqlite3.connect(d.root / "t.db")
    conn.row_factory = sqlite3.Row
    try:
        (row,) = conn.execute("SELECT * FROM writes").fetchall()
        return row["state"], _by(row)
    finally:
        conn.close()


@pytest.mark.parametrize("write", ["create_page", "add_comment"])
def test_the_row_of_a_lost_write_names_the_account_that_made_it_in_the_end(
    of_two: Daemon, fake: FakeNotion, write: str
) -> None:
    asked = _asked(write)
    first = _lost_post(of_two, fake, write)
    now = _second_calls(of_two)

    made = of_two.call(caller="second", profile="wide", **asked)

    assert made["ok"], made
    assert made.get("created") is not False, made
    (row,) = of_two.writes()
    assert first[:3] == (os.getuid(), "first", "editor") and first[3] != now
    assert _by(row) == (STRANGER, "second", "wide", now)


def test_the_row_of_a_write_that_sent_nothing_names_the_account_that_made_it(
    of_two: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    lost = _broken_create(of_two, monkeypatch, lands=False)
    assert lost["code"] == "internal_error" and _row(of_two)["peer_uid"] == os.getuid()
    now = _second_calls(of_two)

    made = create(of_two, "wide", caller="second", properties={"Name": "Draft one"},
                  idempotency_key="k-bug")

    assert (made["ok"], made["created"], made["write_id"]) == (True, True, lost["write_id"]), made
    (row,) = of_two.writes()
    assert _by(row) == (STRANGER, "second", "wide", now)


@pytest.mark.parametrize("landed", [False, True])
def test_the_row_of_a_file_names_the_account_that_put_it_there(
    of_two: Daemon, fake: FakeNotion, landed: bool
) -> None:
    """The one whose request did, not the one that found it there."""
    first = _lost_file(of_two, fake, landed=landed)
    now = _second_calls(of_two)

    answer = _send(of_two, caller="second", profile="sender")

    assert (answer["ok"], answer["created"]) == (True, not landed), answer
    (row,) = of_two.writes()
    assert row["state"] == "done"
    assert _by(row) == (first if landed else (STRANGER, "second", "sender", now))


def test_the_row_of_a_page_found_made_stays_that_of_the_account_that_made_it(
    of_two: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    asked: dict[str, Any] = {"properties": {"Name": "Draft"}, "idempotency_key": "k-made"}
    lost = create(of_two, caller="first", **asked)
    before = _by(_row(of_two))
    _second_calls(of_two)

    found = create(of_two, "wide", caller="second", **asked)

    assert (found["ok"], found["created"]) == (True, False), (lost, found)
    (row,) = of_two.writes()
    assert row["state"] == "done" and _by(row) == before


@pytest.mark.parametrize("waited_after", ["a 429 to its request", "a 503 to its look"])
def test_a_file_that_lands_as_the_second_call_waits_leaves_the_row_the_first_ones(
    of_two: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, waited_after: str
) -> None:
    first = _lost_file(of_two, fake)
    _second_calls(of_two)
    ask, asked = of_two.client.get_file_upload, []

    def lands_after_the_last_look(upload_id: str) -> dict[str, Any]:
        asked.append(upload_id)
        if len(asked) != 2:
            return ask(upload_id)
        fake.fail("/file_uploads/[^/]+$", 503, times=1, method="GET")
        waits_still = ask(upload_id)
        with ThreadPoolExecutor(1) as beside:  # the pauses and looks of a call are its thread's
            beside.submit(_lands, of_two).result()
        return waits_still

    if waited_after == "a 429 to its request":
        fake.fail("/children$", 429, times=1, retry_after="1", method="PATCH",
                  then=lambda: _lands(of_two))
    else:
        monkeypatch.setattr(of_two.client, "get_file_upload", lands_after_the_last_look)

    answer = _send(of_two, caller="second", profile="sender")

    assert (answer["ok"], answer["created"]) == (True, False), answer
    (row,) = of_two.writes()
    assert row["state"] == "done" and _by(row) == first
    assert len(fake.block_ids(P1)) == 1


@pytest.mark.parametrize("stop", ["429", "400", "never sent"])
def test_a_file_the_second_call_could_not_put_there_leaves_the_row_the_first_ones(
    of_two: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    """The first request lands after that, and the next call finds the file: the row that is
    done then names no account whose request did nothing."""
    first = _lost_file(of_two, fake)
    _second_calls(of_two)
    if stop == "never sent":
        put = of_two.client.append_block_children

        def refused_port(block_id: str, body: dict) -> dict:
            with monkeypatch.context() as patch:
                patch.setattr(of_two.client, "_base_url", f"http://127.0.0.1:{REFUSED_PORT}/v1")
                return put(block_id, body)

        monkeypatch.setattr(of_two.client, "append_block_children", refused_port)
    else:
        fake.fail("/children$", int(stop), times=99, retry_after="1", method="PATCH")

    not_put = _send(of_two, caller="second", profile="sender")

    fake.clear_failures()
    monkeypatch.undo()
    assert not_put["code"] == "outcome_unknown", not_put
    assert "nothing was put on the page by this call" in not_put["error"]
    (row,) = of_two.writes()
    assert row["state"] == "unknown" and _by(row) == first
    _second_calls(of_two)
    _lands(of_two)
    found = _send(of_two, caller="third", profile="sender")
    assert (found["ok"], found["created"]) == (True, False), found
    (row,) = of_two.writes()
    assert row["state"] == "done" and _by(row) == first


def test_the_row_names_the_second_account_only_while_its_request_is_on_its_way(
    of_two: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What a daemon started after a `kill -9` would close `unknown` as it is: during the
    request, which may land, the second's; during the pause after its 429, which did
    nothing, the first's. Its last request lost its answer: the row stays the second's."""
    first = _lost_file(of_two, fake)
    second = (STRANGER, "second", "sender", _second_calls(of_two))
    seen: list[tuple[str, Any]] = []
    fake.fail("/children$", 429, times=1, retry_after="7", method="PATCH",
              then=lambda: seen.append(("on its way", _committed(of_two))))
    fake.fail("/children$", 503, times=1, method="PATCH",
              then=lambda: seen.append(("on its way", _committed(of_two))))

    def sleep(seconds: float) -> None:
        if seconds == 7:
            seen.append(("waits", _committed(of_two)))

    monkeypatch.setattr(of_two.client, "_sleep", sleep)

    lost = _send(of_two, caller="second", profile="sender")

    assert lost["code"] == "outcome_unknown", lost
    assert seen == [("on its way", ("pending", second)), ("waits", ("pending", first)),
                    ("on its way", ("pending", second))]
    assert _committed(of_two) == ("unknown", second)


@pytest.mark.parametrize("status", [429, 400])
@pytest.mark.parametrize("write", ["create_page", "add_comment"])
def test_the_row_of_a_lost_write_made_again_and_refused_stays_the_first_ones(
    of_two: Daemon, fake: FakeNotion, write: str, status: int
) -> None:
    first = _lost_post(of_two, fake, write)
    _second_calls(of_two)
    fake.fail("^/v1/(pages|comments)$", status, times=99, retry_after="1", method="POST")

    refused = of_two.call(caller="second", profile="wide", **_asked(write))

    assert (refused["ok"], refused["code"]) == (False, "notion_error"), refused
    (row,) = of_two.writes()
    assert row["state"] == "failed" and _by(row) == first


def test_the_row_of_a_write_that_sent_nothing_made_again_and_refused_stays_the_first_ones(
    of_two: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broken_create(of_two, monkeypatch, lands=False)
    first = _by(_row(of_two))
    _second_calls(of_two)
    fake.fail("^/v1/pages$", 400, times=1, method="POST")

    refused = create(of_two, "wide", caller="second", properties={"Name": "Draft one"},
                     idempotency_key="k-bug")

    assert (refused["ok"], refused["code"]) == (False, "notion_error"), refused
    (row,) = of_two.writes()
    assert row["state"] == "failed" and _by(row) == first
