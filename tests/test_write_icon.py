"""The icon of a write: what is plainly no emoji is refused before Notion.

Every id, name and value is invented.
"""

from __future__ import annotations

import pytest
from fake_notion import FakeNotion
from test_write_admin import (  # noqa: F401 - fixtures
    daemon,
    db_patches,
    schema_call,
    source_patches,
)
from test_write_daemon import Daemon, fake, short_dir  # noqa: F401 - fixtures

NOT_EMOJI = [
    "",
    " ",
    "🌱 🌵",
    "🌱\n",
    "https://example.com/icon.png",
    "例え://例え",
    "data:image/png;base64,AAAA",
    "seedling",
    ":seedling:",
    "7",
    "1️",
    "🌱a",
    "🌱" * 65,
    5,
]

# One of each shape: plain, with a variation selector, a skin tone in a joined
# sequence, a flag pair, the keycaps (ASCII at their start), a tag sequence.
EMOJI = [
    "🧪",
    "🗂️",
    "👩🏽‍💻",
    "🇫🇷",
    "1️⃣",
    "#⃣",
    "*️⃣",
    "\U0001F3F4\U000E0067\U000E0062\U000E0073\U000E0063\U000E0074\U000E007F",
]

SAYS = "icon takes one emoji; a file or a link is not supported here"


def set_icon(d: Daemon, icon: object, *, dry_run: bool = False) -> dict:
    return schema_call(d, [{"op": "set_icon", "icon": icon}], dry_run=dry_run)


def update_database(d: Daemon, icon: object, **request: object) -> dict:
    return d.call(op="update_database", profile="owner", collection="example_db",
                  icon=icon, **request)


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("call", [set_icon, update_database])
@pytest.mark.parametrize("icon", NOT_EMOJI)
def test_a_database_or_collection_icon_that_is_no_emoji_is_refused(
    daemon: Daemon, fake: FakeNotion, call, icon: object, dry_run: bool  # noqa: F811
) -> None:
    answer = call(daemon, icon, dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert SAYS in answer["error"], answer
    assert source_patches(fake) == [] and db_patches(fake) == []


@pytest.mark.parametrize("icon", EMOJI)
def test_a_collection_icon_of_one_emoji_is_sent_as_it_is(
    daemon: Daemon, fake: FakeNotion, icon: str  # noqa: F811
) -> None:
    answer = set_icon(daemon, icon)

    assert answer["ok"] is True, answer
    assert source_patches(fake) == [{"icon": {"type": "emoji", "emoji": icon}}]


def test_a_database_icon_of_one_emoji_is_sent_as_it_is(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    answer = update_database(daemon, "1️⃣")

    assert answer["ok"] is True, answer
    assert db_patches(fake) == [{"icon": {"type": "emoji", "emoji": "1️⃣"}}]
