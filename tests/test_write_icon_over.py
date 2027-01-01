"""An icon uploaded in Notion that a person puts on a page while a write of its icon is under way:
after a lost answer the write does not go again over it. Notion gives such an image a link signed
anew in every read, whose path stays: it alone tells one from another.

Every id, name and link is invented.
"""

from __future__ import annotations

from typing import Any

import pytest
from daemon import Daemon
from fake_notion import FakeNotion
from test_write_create import create, daemon  # noqa: F401 - the fixture

OURS = {"type": "emoji", "emoji": "🌱"}
THEIRS = {"type": "emoji", "emoji": "🌵"}
LOOK = "look in Notion"


def uploaded(name: str, signed: int = 1) -> dict[str, Any]:
    return {"type": "file", "file": {
        "url": f"https://files.example.com/{name}.png?sig={signed}",
        "expiry_time": "2026-10-17T08:00:00.000Z"}}


def _page(d: Daemon, fake: FakeNotion, icon: dict | None) -> dict:
    page = create(d, "keeper", properties={"Name": "Made"})
    fake.page(page["id"])["icon"] = icon
    return page


def _write(d: Daemon, page: dict, op: str = "update_page_destructive") -> dict:
    return d.call(op=op, profile="keeper", page_id=page["id"], icon="🌱",
                  expected_version=page["version"])


def _person(fake: FakeNotion, page: dict, icon: dict | None, after: int = 1) -> None:
    """Puts the `icon` on the page between the PATCH number `after` of it and the read next."""
    ran: list[bool] = []

    def hook() -> None:
        if not ran and _patches(fake, page) == after:
            ran.append(True)
            fake.page(page["id"])["icon"] = icon

    fake.slow("GET", hook)


def _patches(fake: FakeNotion, page: dict) -> int:
    return sum(1 for m, p, _b, _h in fake.requests
               if m == "PATCH" and p == f"/v1/pages/{page['id']}")


NOW = pytest.mark.parametrize("now", [uploaded("b"), None, THEIRS], ids=["other", "none", "emoji"])
APPLIED = pytest.mark.parametrize("applied", [True, False], ids=["landed", "missed"])


@APPLIED
@NOW
def test_an_icon_put_there_after_a_lost_answer_stays(
        daemon: Daemon, fake: FakeNotion, applied: bool, now: dict | None) -> None:  # noqa: F811
    page = _page(daemon, fake, uploaded("a"))
    fake.fail(f"^/v1/pages/{page['id']}$", 502, 1, method="PATCH", applied=applied)
    _person(fake, page, now)

    answer = _write(daemon, page)

    assert answer["code"] == "outcome_unknown", answer
    assert (LOOK in answer["error"]) is (now == uploaded("b")), answer
    assert "files.example.com" not in str(answer) + str(daemon.writes()[-1])
    assert fake.page(page["id"])["icon"] == now
    assert _patches(fake, page) == 1
    assert daemon.writes()[-1]["state"] == "unknown"


def test_the_same_image_signed_anew_is_written_over_again(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    page = _page(daemon, fake, uploaded("a"))
    fake.fail(f"^/v1/pages/{page['id']}$", 502, 1, method="PATCH")
    _person(fake, page, uploaded("a", 2))

    answer = _write(daemon, page)

    assert answer["ok"] is True, answer
    assert fake.page(page["id"])["icon"] == OURS
    assert _patches(fake, page) == 2


@NOW
def test_an_icon_put_there_before_the_write_goes_a_third_time_stays(
        daemon: Daemon, fake: FakeNotion, now: dict | None) -> None:  # noqa: F811
    """The look after the lost answer found the icon as it was; the repeat met a 429, and the
    image was uploaded in its pause."""
    page = _page(daemon, fake, uploaded("a"))
    path = f"^/v1/pages/{page['id']}$"
    fake.fail(path, 502, 1, method="PATCH")
    fake.fail(path, 429, 1, method="PATCH", retry_after="0", code="rate_limited")
    _person(fake, page, now, after=2)

    answer = _write(daemon, page)

    assert answer["code"] == "outcome_unknown", answer
    assert (LOOK in answer["error"]) is (now == uploaded("b")), answer
    assert fake.page(page["id"])["icon"] == now
    assert _patches(fake, page) == 2


def test_an_image_uploaded_where_none_was_stays(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    page = _page(daemon, fake, None)
    fake.fail(f"^/v1/pages/{page['id']}$", 502, 1, method="PATCH")
    _person(fake, page, uploaded("b"))

    answer = _write(daemon, page, "update_page")

    assert answer["code"] == "outcome_unknown", answer
    assert fake.page(page["id"])["icon"] == uploaded("b")
    assert _patches(fake, page) == 1


def test_the_icon_found_after_a_pause_is_the_one_before(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    """Uploaded in the pause of a 429, before anything of the write could land."""
    page = _page(daemon, fake, uploaded("a"))
    path = f"^/v1/pages/{page['id']}$"
    fake.fail(path, 429, 1, method="PATCH", retry_after="0", code="rate_limited")
    fake.fail(path, 502, 1, method="PATCH")
    _person(fake, page, uploaded("b"))

    answer = _write(daemon, page)

    assert answer["ok"] is True, answer
    assert fake.page(page["id"])["icon"] == OURS
    assert _patches(fake, page) == 3
    row = daemon.writes()[-1]
    assert '"icon":{' in row["before_json"] and "files.example.com" not in row["before_json"]


def test_a_revert_whose_answer_was_lost_is_not_told_that_nothing_was_written(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    page = _page(daemon, fake, THEIRS)
    done = _write(daemon, page, "update_page")
    assert done["ok"] is True, done
    path = f"^/v1/pages/{page['id']}$"
    fake.fail(path, 502, 1, method="PATCH")
    fake.fail(path, 429, 1, method="PATCH", retry_after="0", code="rate_limited")
    _person(fake, page, {"type": "emoji", "emoji": "🍀"}, after=3)

    answer = daemon.revert(done["write_id"], profile="keeper")

    assert answer["code"] == "outcome_unknown", answer
    assert "nothing was written" not in answer["error"], answer
    assert _patches(fake, page) == 3


def test_a_write_of_a_field_alone_goes_again_whoever_changed_the_icon(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    page = _page(daemon, fake, uploaded("a"))
    fake.fail(f"^/v1/pages/{page['id']}$", 502, 1, method="PATCH")
    _person(fake, page, uploaded("b"))

    answer = daemon.call(op="update_page", profile="keeper", page_id=page["id"],
                         properties={"Name": "Ours"}, expected_version=page["version"])

    assert answer["ok"] is True, answer
    assert fake.page(page["id"])["icon"] == uploaded("b")
    assert _patches(fake, page) == 2
