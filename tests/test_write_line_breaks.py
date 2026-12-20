"""Line breaks in text a write sends: Notion keeps "\\r\\n" in a rich text as "\\n",
so a write takes every line break as "\\n" on the way in, and what it sends is what
Notion reads back. A page found after a lost answer is then not told apart from the
one asked for by its line breaks alone; nor a page whose icon came from a template."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from fake_notion import BOT_ID, FakeNotion
from test_write_create import OTHERS, create, daemon  # noqa: F401
from test_write_daemon import DS_MAIN, Daemon, text

from trove import db
from trove.notion import NotionClient


def test_the_fake_keeps_a_crlf_of_a_rich_text_as_notion_does(fake: FakeNotion) -> None:
    client = NotionClient("secret-xyz", version="2026-03-11", base_url=fake.base_url)
    made = client.create_page({
        "parent": {"data_source_id": DS_MAIN},
        "properties": {"Name": {"title": [{"type": "text", "text": {"content": "a\r\nb"}}]}},
    })

    assert fake.page(made["id"])["properties"]["Name"]["title"][0]["plain_text"] == "a\nb"


def test_a_lost_post_finds_its_page_as_asked_with_crlf_in_its_text(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)

    answer = create(daemon, "keeper",
                    properties={"Name": "one\r\ntwo\rthree", "Notes": "four\r\nfive"},
                    body="six\r\nseven", idempotency_key="k-crlf")

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    (w,) = daemon.writes()
    assert json.loads(w["after_json"])["body_version"] != "unknown"
    sent = json.dumps(fake.posts()[0])
    assert "\\r" not in sent and "one\\ntwo\\nthree" in sent and "four\\nfive" in sent, sent
    reverted = daemon.call(op="revert", profile="keeper", write_id=answer["write_id"])
    assert reverted["ok"] is True, reverted


def test_an_update_sends_a_crlf_as_a_line_feed(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    made = create(daemon, properties={"Name": "Mine"})
    assert made["ok"] is True, made

    answer = daemon.call(op="update_page", profile="editor", page_id=made["id"],
                         expected_version=daemon.version(made["id"]), properties={"Notes": "a\r\nb"})

    assert answer["ok"] is True, answer
    assert answer["diff"]["Notes"][1] == "a\nb", answer
    (patch,) = [body for method, path, body, _ in fake.requests
                if method == "PATCH" and path.startswith("/v1/pages/")]
    assert json.dumps(patch["properties"]).count("a\\nb") == 1, patch
    assert fake.page(made["id"])["properties"]["Notes"]["rich_text"][0]["plain_text"] == "a\nb"


def test_an_icon_a_template_put_on_the_page_found_is_not_named(
    daemon: Daemon, fake: FakeNotion  # noqa: F811
) -> None:
    """The create asked for no icon, and the page found has one, as a template that
    sets an icon leaves it: no icon was asked, so none is held against the page."""
    when = db.stamp(datetime.now(UTC))
    fake.put_page(DS_MAIN, {
        "id": OTHERS, "created_time": when, "last_edited_time": when,
        "created_by": {"object": "user", "id": BOT_ID},
        "icon": {"type": "emoji", "emoji": "\u2764"},
        "properties": {"Name": {"id": "enam", "type": "title", "title": text("Mine")}},
    })
    fake.fail("^/v1/pages$", 503, times=1, method="POST")

    answer = create(daemon, properties={"Name": "Mine"}, template="default",
                    idempotency_key="k-tpl")

    assert answer["ok"] is True and answer["id"] == OTHERS, answer
    assert "not_as_asked" not in answer, answer
