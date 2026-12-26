"""`dry_run` of a `create_page` or an `add_comment` with an `idempotency_key` some write
holds: it says what the call would, and changes neither the row of the key nor Notion.

The call with the same key is in `test_write_create.py` and `test_comments.py`. Notion is
the fake on 127.0.0.1; every id, name and value is invented.
"""

from __future__ import annotations

from typing import Any

import pytest
from daemon import P2, Daemon
from fake_notion import FakeNotion
from test_comments import _broken_comment, _closed_without_its_id, _comment
from test_write_create import (  # noqa: F401 - a fixture
    _broken_create,
    create,
    daemon,
)

KINDS = ["page", "comment"]
# The field of an answer with the id of what the write made.
MADE = {"page": "id", "comment": "comment_id"}
# Markdown one part of which is written otherwise than it says.
CODE = "```nosuchlang\nx = 1\n```"


def _call(kind: str, d: Daemon, said: str = "One", **more: Any) -> dict[str, Any]:
    if kind == "page":
        return create(d, properties={"Name": said}, **more)
    return _comment(d, said, **more)


def _row(d: Daemon, write_id: int) -> dict[str, Any]:
    return next(row for row in d.writes() if row["id"] == write_id)


def _lost(kind: str, d: Daemon, fake: FakeNotion, **more: Any) -> dict[str, Any]:
    """The row of a write with the key k1 whose answer was lost, and that did not land."""
    fake.fail("/v1/pages$" if kind == "page" else "/v1/comments$", 504, times=1, method="POST")
    answer = _call(kind, d, idempotency_key="k1", **more)
    assert answer["code"] == "outcome_unknown", answer
    return _row(d, answer["write_id"])


def _looked_for(write_id: int, kind: str) -> str:
    return (f"write {write_id}, which holds this idempotency_key, was left without an outcome: "
            f"the call looks for the {kind} it may have made first, and sends this request only "
            "when there is none.")


@pytest.mark.parametrize("kind", KINDS)
def test_a_dry_run_with_the_key_of_a_write_done_says_nothing_would_be_made(
    daemon: Daemon, fake: FakeNotion, kind: str  # noqa: F811
) -> None:
    made = _call(kind, daemon, idempotency_key="k1")
    assert made["ok"] is True, made
    held, posts = _row(daemon, made["write_id"]), len(fake.posts())

    dry = _call(kind, daemon, idempotency_key="k1", dry_run=True)
    real = _call(kind, daemon, idempotency_key="k1")

    assert dry["dry_run"] is True and dry.get("created") is False, dry
    assert dry[MADE[kind]] == made[MADE[kind]]
    # All that the call answers, but the row: a dry run has one of its own.
    assert {**dry, "write_id": real["write_id"]} == {**real, "dry_run": True}
    assert _row(daemon, dry["write_id"])["state"] == "dry_run"
    assert _row(daemon, made["write_id"]) == held and len(fake.posts()) == posts


@pytest.mark.parametrize("kind", KINDS)
def test_a_dry_run_with_the_key_of_another_request_is_refused_as_the_call_is(
    daemon: Daemon, fake: FakeNotion, kind: str  # noqa: F811
) -> None:
    _call(kind, daemon, idempotency_key="k1")

    dry = _call(kind, daemon, "Other", idempotency_key="k1", dry_run=True)
    real = _call(kind, daemon, "Other", idempotency_key="k1")

    assert dry.get("code") == real["code"] == "idempotency_mismatch", dry
    assert dry["error"] == real["error"]


@pytest.mark.parametrize("state", ["done", "lost"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_dry_run_with_the_key_of_a_write_of_another_kind_is_refused_as_the_call_is(
    daemon: Daemon, fake: FakeNotion, kind: str, state: str  # noqa: F811
) -> None:
    other = "comment" if kind == "page" else "page"
    if state == "done":
        _call(other, daemon, idempotency_key="k1")
    else:
        _lost(other, daemon, fake)

    dry = _call(kind, daemon, idempotency_key="k1", dry_run=True)
    real = _call(kind, daemon, idempotency_key="k1")

    assert dry.get("code") == real["code"] == "idempotency_mismatch", dry


def test_a_dry_run_of_a_comment_with_the_key_of_a_lost_one_elsewhere_is_refused(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The call would look on the page of that comment, whose rights it did not weigh."""
    _lost("comment", daemon, fake)
    asked = {"op": "add_comment", "profile": "editor", "page_id": P2, "text": "One",
             "idempotency_key": "k1"}

    dry, real = daemon.call(**asked, dry_run=True), daemon.call(**asked)

    assert dry.get("code") == real["code"] == "idempotency_mismatch", dry


@pytest.mark.parametrize("said", ["One", "Other"], ids=["the same request", "another request"])
@pytest.mark.parametrize("kind", KINDS)
def test_a_dry_run_with_the_key_of_a_lost_write_says_it_is_looked_for_first(
    daemon: Daemon, fake: FakeNotion, kind: str, said: str  # noqa: F811
) -> None:
    lost = _lost(kind, daemon, fake)
    sent = len(fake.posts())

    dry = _call(kind, daemon, said, idempotency_key="k1", dry_run=True)

    assert dry["ok"] is True and dry["notion_request"]["method"] == "POST", dry
    assert dry.get("warning") == _looked_for(lost["id"], kind)
    assert _row(daemon, lost["id"]) == lost and len(fake.posts()) == sent


def test_a_dry_run_with_the_key_of_a_write_broken_once_it_was_sent_says_it_is_looked_for(
    daemon: Daemon, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    row = _closed_without_its_id(daemon, monkeypatch, "One", "k1")
    assert row["state"] == "failed"

    dry = _comment(daemon, "One", idempotency_key="k1", dry_run=True)

    assert dry["ok"] is True and dry.get("warning") == _looked_for(row["id"], "comment"), dry


@pytest.mark.parametrize("kind", KINDS)
def test_a_dry_run_with_the_key_of_a_write_never_sent_shows_the_request_alone(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, kind: str  # noqa: F811
) -> None:
    broken = _broken_create if kind == "page" else _broken_comment
    broken(daemon, monkeypatch, lands=False)
    (row,) = daemon.writes()
    said, key = ("Draft one", "k-bug") if kind == "page" else ("a **note**", "note-bug")

    dry = _call(kind, daemon, said, idempotency_key=key, dry_run=True)

    assert dry["ok"] is True and "notion_request" in dry and "warning" not in dry, dry
    assert _row(daemon, row["id"]) == row


def test_a_dry_run_says_both_that_a_lost_page_is_looked_for_and_what_its_body_changes(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    alone = _call("page", daemon, body=CODE, dry_run=True)["warning"]
    assert "nosuchlang" in alone
    lost = _lost("page", daemon, fake, body=CODE)

    dry = _call("page", daemon, body=CODE, idempotency_key="k1", dry_run=True)

    assert dry["warning"] == f"{_looked_for(lost['id'], 'page')} {alone}"
