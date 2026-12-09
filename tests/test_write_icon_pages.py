"""The icon of a page write: what is plainly no emoji is refused before Notion.

Every id, name and value is invented.
"""

from __future__ import annotations

import pytest
from fake_notion import FakeNotion
from test_write_create import MAIN_PARENT
from test_write_daemon import (  # noqa: F401 - fixtures
    P1,
    Daemon,
    daemon,
    fake,
    short_dir,
)
from test_write_icon import NOT_EMOJI, SAYS


def update_page(d: Daemon, icon: object, **request: object) -> dict:
    return d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                  icon=icon, **request)


def create_page(d: Daemon, icon: object, **request: object) -> dict:
    return d.call(op="create_page", profile="editor", parent=MAIN_PARENT,
                  properties={"Name": "Example"}, icon=icon, **request)


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("call", [update_page, create_page])
@pytest.mark.parametrize("icon", NOT_EMOJI)
def test_a_page_icon_that_is_no_emoji_is_refused(
    daemon: Daemon, fake: FakeNotion, call, icon: object, dry_run: bool  # noqa: F811
) -> None:
    answer = call(daemon, icon, dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert SAYS in answer["error"], answer
    assert fake.patches() == []
    assert fake.posts() == []


@pytest.mark.parametrize("call", [update_page, create_page])
def test_a_page_icon_of_a_keycap_is_taken(
    daemon: Daemon, fake: FakeNotion, call  # noqa: F811
) -> None:
    answer = call(daemon, "1️⃣")

    assert answer["ok"] is True, answer
