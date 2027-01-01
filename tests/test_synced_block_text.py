"""The text of a synced block, its original or a copy, is not in what `read_body` shows, nor is
a page found by it: `<!-- notion:synced_block <id> -->` stands there. So an edit of the original,
which Notion marks on the page of the original alone, leaves no older text on the page of a copy,
only an older `body_version`: a write with it is `version_conflict`, and the read after that is
live.

The server is a real process over stdio, the daemon that of `daemon.py`, the bodies read by the
sync's own worker; Notion is the fake on 127.0.0.1. Every id and text is invented.
"""

from __future__ import annotations

from typing import Any

from daemon import O21, P1, Daemon
from fake_notion import FakeNotion
from test_body import block
from test_conflict_body_copy import _client, _keep, _queue
from test_server_write import Session, _payload, _refusal
from test_write_synced_copy import ORIGINAL, _setup


async def _found(s: Session, text: str) -> list[str]:
    """The pages `search` finds by `text`, and the same by a condition of `query` on `body`."""
    found = _payload(await s.call("search", text=text))
    ids = [one["id"] for one in found["items"]]
    for collection, page in (("example_db", P1), ("other_db", O21)):
        asked = _payload(await s.call(
            "query", collection=collection, where={"body": {"contains": text}}))
        assert [one["id"] for one in asked["items"]] == [page] * (page in ids), asked
    return ids


def _edit_original(fake: FakeNotion, inside: dict[str, Any], copy: dict[str, Any]) -> None:
    """Another client gives the block inside the original a new text: the copy lists it too,
    and its page is not marked edited."""
    edited = {**block("paragraph", "newword here"), "id": inside["id"]}
    for holder in (ORIGINAL, copy["id"]):
        fake.put_children(holder, [edited])


def test_the_text_of_a_synced_block_is_neither_shown_nor_found_and_only_the_version_is_behind(
    daemon: Daemon, fake: FakeNotion
) -> None:
    inside, copy = _setup(fake)
    inside["paragraph"]["rich_text"] = block("paragraph", "oldword here")["paragraph"]["rich_text"]
    _keep(daemon)

    async def body(s: Session) -> None:
        old = _payload(await s.call("read_body", page_id=P1))
        original = _payload(await s.call("read_body", page_id=O21))
        assert (old["source"], old["lossless"]) == ("db", False), old
        assert old["markdown"] == f"mine\n\n<!-- notion:synced_block {copy['id']} -->\n"
        assert original["markdown"] == f"<!-- notion:synced_block {ORIGINAL} -->\n", original
        assert await _found(s, "mine") == [P1] and await _found(s, "oldword") == []

        _edit_original(fake, inside, copy)

        kept = _payload(await s.call("read_body", page_id=P1))
        assert {k: kept[k] for k in ("source", "markdown", "body_version")} == {
            k: old[k] for k in ("source", "markdown", "body_version")}, kept
        live = _payload(await s.call("read_body", page_id=P1, with_ids=True))
        assert copy["id"] in live["markdown"] and "word here" not in live["markdown"], live
        assert live["body_version"] != old["body_version"]

        refused = _refusal(await s.call("append_body", page_id=P1, markdown="more",
                                        expected_body_version=old["body_version"]))
        assert refused.startswith("version_conflict: "), refused
        assert P1 in _queue(daemon)
        now = _payload(await s.call("read_body", page_id=P1))
        assert (now["source"], now["markdown"]) == ("live", old["markdown"]), now
        assert now["body_version"] == live["body_version"]
        done = _payload(await s.call("append_body", page_id=P1, markdown="more",
                                     expected_body_version=now["body_version"]))
        assert done["ok"] is True, done

        _keep(daemon)
        assert await _found(s, "more") == [P1] and await _found(s, "newword") == []

    _client(daemon, body)
