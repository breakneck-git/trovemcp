"""Line breaks in the title and description of a database a write sends: each as
"\\n", the form Notion keeps a rich text in."""

from __future__ import annotations

import json

from daemon import Daemon
from test_create_database import d, make, posted  # noqa: F401 - fixtures
from test_write_outside import outside_daemon  # noqa: F401 - fixtures


def test_a_database_is_made_with_each_line_break_of_its_title_as_a_line_feed(
    d: Daemon,  # noqa: F811
) -> None:
    answer = make(d, "star_admin", title="Reading\r\nlist")

    assert answer["ok"] is True, answer
    (body,) = posted(d)
    assert body["title"] == [{"type": "text", "text": {"content": "Reading\nlist"}}]


def test_a_database_takes_its_title_and_description_with_line_feeds(
    d: Daemon,  # noqa: F811
) -> None:
    made = make(d, "star_admin")
    assert made["ok"] is True, made
    db_id = made["database"]["id"]

    answer = d.call(op="update_database", profile="star_admin", collection=made["collection"],
                    title="Read\r\nlater", description="To\r\nread")

    assert answer["ok"] is True, answer
    (patch,) = [body for m, p, body, _h in d.fake.requests
                if m == "PATCH" and p == f"/v1/databases/{db_id}"]
    assert "\\r" not in json.dumps(patch), patch
    assert patch["title"] == [{"type": "text", "text": {"content": "Read\nlater"}}]
    assert patch["description"] == [{"type": "text", "text": {"content": "To\nread"}}]
