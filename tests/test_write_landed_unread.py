"""A write Notion took, and a read after it that fails: nobody is told that it did not land.

What the daemon does once the request of a write is answered may still read Notion, a
list of 25 or more among it. Where the daemon stops in that read the write is in Notion all
the same. The answer says that the outcome is not known, and the revert says to look.

Every id, name and value is invented.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

import pytest
from daemon import P4, Daemon, may_have_landed
from fake_notion import FakeNotion
from test_write_create import daemon  # noqa: F401 - a fixture
from test_write_update_window import crowd, update


def _title(fake: FakeNotion) -> str:
    return fake.page(P4)["properties"]["Name"]["title"][0]["text"]["content"]


def _stops_once_patched(daemon: Daemon, fake: FakeNotion,  # noqa: F811
                        monkeypatch: pytest.MonkeyPatch, *, page_too: bool) -> Callable[[], None]:
    """Once a PATCH of the page landed no read of its long list is answered, nor, with
    `page_too`, one of the page, and the daemon stops in the wait to read again. What it
    gives ends all that."""
    stop = threading.Event()
    monkeypatch.setattr(daemon.client, "_stop", stop)
    real = fake._patch_page

    def patched(page_id: str, body: dict) -> Any:
        done = real(page_id, body)
        if page_too:
            fake.fail(f"^/v1/pages/{P4}$", 500, times=9, method="GET", then=stop.set)
        fake.fail(f"^/v1/pages/{P4}/properties/", 500, times=9, method="GET", then=stop.set)
        return done

    monkeypatch.setattr(fake, "_patch_page", patched)

    def over() -> None:
        stop.clear()
        fake.clear_failures()
        monkeypatch.setattr(fake, "_patch_page", real)

    return over


def _said_unknown(daemon: Daemon, answer: dict, row: dict) -> str:  # noqa: F811
    """The answer and the row say that the outcome is not known; what the revert says."""
    may_have_landed(answer)
    assert (row["state"], row["reason"]) == ("unknown", "outcome_unknown"), row
    assert answer["write_id"] == row["id"]
    refused = daemon.revert(row["id"])
    assert refused["code"] == "invalid_value", refused
    assert "did not land" not in refused["error"], refused
    said: str = refused["error"]
    return said


@pytest.mark.parametrize("by", ["an update", "a revert"])
def test_a_page_written_and_not_read_since_is_not_said_not_to_have_landed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, by: str  # noqa: F811
) -> None:
    crowd(daemon, fake)
    before = _title(fake)
    if by == "a revert":
        first = update(daemon, P4, Name="Ours")
        assert first["ok"], first
    over = _stops_once_patched(daemon, fake, monkeypatch, page_too=True)

    answer = update(daemon, P4, Name="Ours") if by == "an update" \
        else daemon.revert(first["write_id"])
    over()

    assert _title(fake) == ("Ours" if by == "an update" else before)
    row = daemon.writes()[-1]
    said = _said_unknown(daemon, answer, row)
    assert f"write {row['id']} is unknown: it may or may not have landed; look at the page" in said
    assert "a revert again is refused all the same" in said, said


def test_a_page_read_since_whose_long_list_is_not_is_said_to_have_landed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    crowd(daemon, fake)
    over = _stops_once_patched(daemon, fake, monkeypatch, page_too=False)

    answer = update(daemon, P4, Name="Ours")
    over()

    may_have_landed(answer)
    row = daemon.writes()[-1]
    assert (_title(fake), row["state"]) == ("Ours", "failed")
    assert row["reason"] == "after the write landed: Stopped"
    refused = daemon.revert(row["id"])
    assert f"write {row['id']} landed in Notion" in refused["error"], refused
