"""What a refusal of Notion carries into a tool's answer: its status, its code
and the start of its words.

Every id, name and value is invented.
"""

from __future__ import annotations

import json

from daemon import P1, Daemon
from fake_notion import FakeNotion


def refused_with(d: Daemon, fake: FakeNotion, words: str) -> dict:
    body = {"object": "error", "status": 400, "code": "validation_error", "message": words}
    fake.fail(f"/v1/pages/{P1}$", 400, times=1, method="PATCH", raw=json.dumps(body).encode())
    return d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                  properties={"Amount": 9})


def test_the_long_words_of_a_refusal_are_cut(
    daemon: Daemon, fake: FakeNotion
) -> None:
    words = "body failed validation: expected one of " + "abcdefgh, " * 5000

    answer = refused_with(daemon, fake, words)

    assert answer["code"] == "notion_error", answer
    mark = f"… (cut: {len(words)} characters in all)"
    assert answer["error"] == (
        f"notion_error: HTTP 400 validation_error: {words[:500 - len(mark)]}{mark}")


def test_words_of_500_characters_are_whole(
    daemon: Daemon, fake: FakeNotion
) -> None:
    words = "x" * 500

    answer = refused_with(daemon, fake, words)

    assert answer["error"] == "notion_error: HTTP 400 validation_error: " + words
