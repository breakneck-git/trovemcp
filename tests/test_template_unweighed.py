"""What a template puts in a page is not weighed: Notion applies it after it
answers, and no write sees the body it leaves. The tools that take a template
say what follows where that body is more than one call reads, and each write
of a body named there does refuse it. Notion is the fake on 127.0.0.1; every
id and text is invented.
"""

from __future__ import annotations

import pytest
from fake_notion import FakeNotion
from test_delete_blocks import _delete
from test_replace_body import _old, _read, _replace
from test_server_write import CALLER, _config, _session
from test_update_block import _update
from test_write_daemon import P1, Daemon

from trove.sync import body_read
from trove.write_access import CALL_GETS_MAX

SAID = (
    f"The template's content is not weighed: the body it leaves may take more than "
    f"{CALL_GETS_MAX} requests to Notion to read, more than one call makes. read_body then "
    "answers only from the sync's copy (body_too_large without one), and append_body, "
    "replace_body, update_block and delete_blocks refuse the page with body_too_large: "
    "such a body is edited in Notion."
)


def test_the_tools_that_take_a_template_say_that_its_content_is_not_weighed(
    daemon: Daemon,
) -> None:
    async def body(s):
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="editor", TROVE_CALLER=CALLER)

    for op in ("create_page", "apply_template", "apply_template_destructive"):
        assert SAID in (tools[op].description or ""), op


def _append(daemon: Daemon, version: str, _first: str) -> dict:
    return daemon.call(op="append_body", profile="editor", page_id=P1, markdown="a\n",
                       expected_body_version=version)


WRITES = {
    "append_body": _append,
    "replace_body": lambda daemon, version, _first: _replace(
        daemon, "a\n", expected_body_version=version),
    "update_block": lambda daemon, version, first: _update(
        daemon, first, "a\n", expected_body_version=version),
    "delete_blocks": lambda daemon, version, first: _delete(
        daemon, [first], expected_body_version=version),
}


@pytest.mark.parametrize("op", sorted(WRITES))
def test_each_write_of_a_body_one_call_does_not_read_is_body_too_large(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """The writes of a body the tools name: each reads the body before it sends
    anything, and one a call does not read is refused there."""
    _old(fake)
    version = _read(daemon)["body_version"]
    first = fake.block_ids(P1)[0]
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 1)  # the body takes three
    sent = len(fake.requests)

    answer = WRITES[op](daemon, version, first)

    assert answer["code"] == "body_too_large", answer
    assert {method for method, _path, _body, _ in fake.requests[sent:]} <= {"GET"}
    assert (fake.appends(), fake.deletes()) == ([], [])
