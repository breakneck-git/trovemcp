"""Whose a row of `writes` is that a call of a second account goes on with, by its
`idempotency_key` or with the same file: the one whose request to make it went last. One
that only finds what the earlier call made leaves the row that one's.

Every id, name and value is invented; the second account is a uid no account holds.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from daemon import P1, Daemon, sha
from fake_notion import FakeNotion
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


@pytest.mark.parametrize("write", ["create_page", "add_comment"])
def test_the_row_of_a_lost_write_names_the_account_that_made_it_in_the_end(
    of_two: Daemon, fake: FakeNotion, write: str
) -> None:
    asked = (dict(op=write, parent={"collection": "example_db"}, properties={"Name": "Draft"})
             if write == "create_page" else dict(op=write, page_id=P1, text="Draft"))
    asked["idempotency_key"] = "k-two"
    fake.fail("^/v1/(pages|comments)$", 503, times=1, method="POST")
    lost = of_two.call(caller="first", profile="editor", **asked)
    assert lost["code"] == "outcome_unknown", lost
    first = _by(_row(of_two))
    age(of_two, lost["write_id"], 3600)
    now = _second_calls(of_two)

    made = of_two.call(caller="second", profile="wide", **asked)

    assert (made["ok"], made["write_id"]) == (True, lost["write_id"]), made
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
    of_two.profiles_path.write_text("".join(
        f'[profiles.{name}]\nwrite = ["example_db"]\nupload_from = ["{of_two.root}"]\n'
        for name in ("editor", "sender")))

    def send(**said: str) -> dict:
        one = Sender(of_two, **said)
        try:
            answer = one.heard()
            if answer != write_protocol.GO:
                return answer
            one.send(PDF)
            return one.heard()
        finally:
            one.leave()

    fake.fail("/children$", 503, times=1, method="PATCH", applied=landed)
    fake.fail("/file_uploads/[^/]+$", 503, times=99, method="GET")
    lost = send(caller="first", profile="editor")
    fake.clear_failures()
    assert lost["code"] == "outcome_unknown", lost
    first = _by(_row(of_two))
    now = _second_calls(of_two)

    answer = send(caller="second", profile="sender")

    assert (answer["ok"], answer["created"]) == (True, not landed), answer
    (row,) = of_two.writes()
    assert row["state"] == "done"
    assert _by(row) == (first if landed else (STRANGER, "second", "sender", now))


def test_the_row_of_a_page_found_made_stays_that_of_the_account_that_made_it(
    of_two: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
    asked = {"properties": {"Name": "Draft"}, "idempotency_key": "k-made"}
    lost = create(of_two, caller="first", **asked)
    before = _by(_row(of_two))
    _second_calls(of_two)

    found = create(of_two, "wide", caller="second", **asked)

    assert (found["ok"], found["created"]) == (True, False), (lost, found)
    (row,) = of_two.writes()
    assert row["state"] == "done" and _by(row) == before
