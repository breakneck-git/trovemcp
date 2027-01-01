"""`add_comment` through the sync daemon: a comment
on a page by `POST /v1/comments`, its text markdown of one paragraph
(`trove.body.inline`). The rights are the page's, as `update_page`'s. A comment
has no revert: the journal keeps its text. Notion is the fake on 127.0.0.1;
every id and text is invented.
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

import pytest
from daemon import P1, P2, Daemon, may_have_landed, reopen
from fake_notion import PERSON_ID, FakeNotion
from test_body import block, other, text
from test_body_after_write import CUT
from test_server_write import Stub, _config, _session, _text
from test_write_create import age

from trove import body
from trove.body import render
from trove.notion import LOOKS_MAX
from trove.server import fragment
from trove.sync import body_read
from trove.write_base import rich_text
from trove.write_protocol import no_operation


def _comment(daemon: Daemon, text: str = "a **note**", **extra: object) -> dict:
    return daemon.call(op="add_comment", profile="editor", page_id=P1, text=text, **extra)


def _rows(daemon: Daemon) -> list[dict]:
    return [r for r in daemon.writes() if r["op"] in ("add_comment", "revert")]


def test_a_comment_longer_than_one_request_is_refused_unsent(daemon: Daemon) -> None:
    """Within the 200 000 signs a text may be, and 510 KB of them."""
    answer = _comment(daemon, "\u5b57" * 170_000)

    assert answer["code"] == "invalid_value", str(answer)[:300]
    assert "500000 bytes" in answer["error"] and daemon.sent() == [], answer


def test_a_comment_is_made_on_the_page_and_its_text_kept_in_the_journal(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = _comment(daemon)

    (made,) = fake.comments()
    assert made["parent"] == {"type": "page_id", "page_id": P1}
    assert [(r["plain_text"], r["annotations"]["bold"]) for r in made["rich_text"]] == [
        ("a ", False), ("note", True)]
    assert answer == {"ok": True, "write_id": answer["write_id"], "comment_id": made["id"],
                      "discussion_id": made["discussion_id"]}
    (row,) = _rows(daemon)
    assert row["state"] == "done" and row["target_id"] == P1
    assert json.loads(row["after_json"]) == {
        "comment_id": made["id"], "discussion_id": made["discussion_id"], "text": "a **note**"}


def test_block_markup_is_refused_by_its_line_and_nothing_is_sent(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = _comment(daemon, "ok\n\n- item\n")

    assert answer["code"] == "invalid_value" and "text line 3" in answer["error"], answer
    assert fake.comments() == []


def test_a_text_that_is_not_a_string_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = _comment(daemon, text=None)  # type: ignore[arg-type]

    assert answer["code"] == "invalid_value" and "text" in answer["error"], answer


def test_a_profile_without_write_on_the_page_s_collection_is_forbidden(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = daemon.call(op="add_comment", profile="bystander", page_id=P1, text="x")

    assert answer["code"] == "forbidden", answer
    assert fake.comments() == []


def test_a_page_in_the_trash_is_not_commented(daemon: Daemon, fake: FakeNotion) -> None:
    assert daemon.call(op="trash_page", profile="wide", page_id=P1)["ok"] is True

    answer = _comment(daemon)

    assert answer["code"] == "invalid_value" and "trash" in answer["error"], answer
    assert fake.comments() == []


def test_a_dry_run_shows_the_request_and_sends_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = _comment(daemon, dry_run=True)

    assert list(answer) == ["ok", "dry_run", "write_id", "notion_request"]
    assert answer["ok"] is True and answer["dry_run"] is True, answer
    assert answer["notion_request"]["method"] == "POST"
    assert answer["notion_request"]["path"] == "/v1/comments"
    assert answer["notion_request"]["body"]["parent"] == {"page_id": P1}
    assert fake.comments() == []
    assert _rows(daemon)[0]["state"] == "dry_run"


def test_a_comment_has_no_revert(daemon: Daemon, fake: FakeNotion) -> None:
    done = _comment(daemon)

    answer = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert answer["code"] == "invalid_value" and "has no revert" in answer["error"], answer
    assert len(fake.comments()) == 1


def test_a_refusal_of_notion_is_a_failed_row(daemon: Daemon, fake: FakeNotion) -> None:
    fake.fail("/v1/comments$", 403, 1, method="POST", code="restricted_resource")

    answer = _comment(daemon)

    assert answer["code"] == "notion_error" and "HTTP 403 restricted_resource" in answer["error"]
    (row,) = _rows(daemon)
    assert row["state"] == "failed" and json.loads(row["after_json"]) == {
        "discussion_id": None, "text": "a **note**"}


def test_a_lost_answer_is_unknown_and_not_sent_again(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)

    answer = _comment(daemon)

    assert answer["code"] == "outcome_unknown", answer
    assert len(fake.comments()) == 1
    (row,) = _rows(daemon)
    # What to look for before adding it again: a new discussion (None), its text.
    assert row["state"] == "unknown" and json.loads(row["after_json"]) == {
        "discussion_id": None, "text": "a **note**"}


# -- a retry with an idempotency key ---------------------------------------------------


def _comment_posts(fake: FakeNotion) -> int:
    return sum(1 for method, path, _body, _ in fake.requests
               if method == "POST" and urlsplit(path).path == "/v1/comments")


@pytest.mark.parametrize("key", [{}, {"idempotency_key": "note-0"}], ids=["no key", "key"])
def test_a_comment_whose_every_look_before_the_repeat_waited_is_not_made(
    daemon: Daemon, fake: FakeNotion, key: dict
) -> None:
    """The POST is refused by a 429, and each look at the page before it goes again waits
    out one of its own: it ends the call, and the key is free for the next."""
    fake.fail("^/v1/comments$", 429, 1, method="POST", code="rate_limited", retry_after="1")
    for look in range(LOOKS_MAX):
        fake.fail(f"^/v1/pages/{P1}$", 429, 1, method="GET", code="rate_limited",
                  retry_after="1", after=1 + look)  # one read before the POST

    stopped = _comment(daemon, **key)

    assert stopped["ok"] is False and stopped["code"] == "notion_error", stopped
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"], row["idempotency_key"]) == (
        "failed", "notion_error", None), row
    assert _comment_posts(fake) == 1 and fake.comments() == []

    again = _comment(daemon, **key)

    assert again["ok"] is True, again
    assert len(fake.comments()) == 1
    if key:
        assert _comment(daemon, **key)["created"] is False
        assert len(fake.comments()) == 1


def test_a_retry_with_the_key_of_a_comment_made_answers_it_from_the_journal(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = _comment(daemon, idempotency_key="note-1")
    again = _comment(daemon, idempotency_key="note-1")

    (made,) = fake.comments()
    assert first["ok"] is True and first["comment_id"] == made["id"], first
    assert again == {"ok": True, "write_id": first["write_id"], "comment_id": made["id"],
                     "discussion_id": made["discussion_id"], "created": False}
    assert _comment_posts(fake) == 1
    (row,) = _rows(daemon)
    assert row["idempotency_key"] == "note-1"


def test_a_retry_with_the_key_after_a_lost_answer_finds_the_comment_it_made(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)

    lost = _comment(daemon, idempotency_key="note-2")
    again = _comment(daemon, idempotency_key="note-2")

    assert lost["code"] == "outcome_unknown", lost
    (made,) = fake.comments()
    assert again["ok"] is True and again["comment_id"] == made["id"], again
    assert again["created"] is False and again["write_id"] == lost["write_id"], again
    # Its text as asked, marks and all: nothing named as differing.
    assert "not_as_asked" not in again
    assert _comment_posts(fake) == 1
    (row,) = _rows(daemon)
    assert row["state"] == "done" and json.loads(row["after_json"])["comment_id"] == made["id"]
    assert "not_as_asked" not in json.loads(row["after_json"])


def test_a_retry_with_the_key_of_a_comment_that_did_not_land_posts_once_notion_lists_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST")

    lost = _comment(daemon, idempotency_key="note-3")
    soon = _comment(daemon, idempotency_key="note-3")

    assert lost["code"] == "outcome_unknown", lost
    assert soon["code"] == "outcome_unknown" and "retry not before" in soon["error"], soon
    assert fake.comments() == []
    age(daemon, lost["write_id"], 61)
    again = _comment(daemon, idempotency_key="note-3")
    (made,) = fake.comments()
    assert again["ok"] is True and again["comment_id"] == made["id"], again
    assert _comment_posts(fake) == 2
    (row,) = _rows(daemon)
    assert row["state"] == "done" and row["id"] == lost["write_id"]


def test_a_retry_that_cannot_read_the_comments_makes_none_and_the_next_finds_the_one_made(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    lost = _comment(daemon, idempotency_key="note-3b")
    fake.fail("/v1/comments", 403, 1, method="GET", code="restricted_resource")

    unread = _comment(daemon, idempotency_key="note-3b")
    again = _comment(daemon, idempotency_key="note-3b")

    assert lost["code"] == unread["code"] == "outcome_unknown", (lost, unread)
    assert f"the comments of {P1} could not be read to see whether it was made" in unread["error"]
    assert "HTTP 403" in unread["error"], unread
    (made,) = fake.comments()
    assert (again["ok"], again["comment_id"], again["created"]) == (True, made["id"], False), again
    assert _comment_posts(fake) == 1


@pytest.mark.parametrize("spelled", [str, str.upper, lambda held: held.replace("-", "")],
                         ids=["as Notion spells it", "in capitals", "with no dashes"])
def test_the_look_passes_over_a_comment_another_write_made_and_one_of_another_author(
    daemon: Daemon, fake: FakeNotion, spelled: Callable[[str], str]
) -> None:
    earlier = _comment(daemon, "an earlier note")
    kept = json.loads(_rows(daemon)[0]["after_json"])
    assert kept["comment_id"] == earlier["comment_id"]
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?", (
            json.dumps({**kept, "comment_id": spelled(kept["comment_id"])}), earlier["write_id"]))
    # Made in Notion by a person, not through the daemon: no row of the journal
    # passes over it, only its author does.
    fake._create_comment({"parent": {"page_id": P1}, "rich_text": [
        {"type": "text", "text": {"content": "a person's note"}}]})["created_by"] = {
        "object": "user", "id": PERSON_ID}
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    lost = _comment(daemon, idempotency_key="note-4")

    again = _comment(daemon, idempotency_key="note-4")

    assert lost["code"] == "outcome_unknown", lost
    assert again["ok"] is True and again["comment_id"] == fake.comments()[-1]["id"], again


def test_two_comments_a_lost_answer_may_have_made_are_an_ambiguous_retry(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 2, method="POST", applied=True)
    _comment(daemon, "keyless, lost too")
    lost = _comment(daemon, idempotency_key="note-5")

    again = _comment(daemon, idempotency_key="note-5")

    assert lost["code"] == "outcome_unknown", lost
    assert again["code"] == "ambiguous_retry", again
    assert len(fake.comments()) == 2 and _comment_posts(fake) == 2


@pytest.mark.parametrize("where", [{}, {"anchor": "nested **line**"}],
                         ids=["the page", "a block"])
def test_a_comment_another_lost_write_may_have_made_is_an_ambiguous_retry(
    daemon: Daemon, fake: FakeNotion, where: dict
) -> None:
    inner = _nested(fake)
    # The keyless one landed and lost its answer; the keyed one did not land.
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    keyless = _comment(daemon, "keyless, landed", **where)
    fake.fail("/v1/comments$", 502, 1, method="POST")
    lost = _comment(daemon, idempotency_key="note-7", **where)
    age(daemon, keyless["write_id"], 61)
    age(daemon, lost["write_id"], 61)

    again = _comment(daemon, idempotency_key="note-7", **where)

    assert keyless["code"] == lost["code"] == "outcome_unknown", (keyless, lost)
    (made,) = fake.comments()
    assert made["parent"] == ({"type": "block_id", "block_id": inner["id"]} if where
                              else {"type": "page_id", "page_id": P1})
    assert again["code"] == "ambiguous_retry", again
    assert f"comment {made['id']} could be" in again["error"], again
    assert f"another write {keyless['write_id']}" in again["error"], again
    assert _comment_posts(fake) == 2
    row = next(r for r in _rows(daemon) if r["id"] == lost["write_id"])
    assert row["state"] == "unknown" and "comment_id" not in json.loads(row["after_json"])


def test_a_lost_write_on_another_page_or_lost_long_before_does_not_hold_the_retry(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST")
    long_before = _comment(daemon, "lost long before")
    age(daemon, long_before["write_id"], 600)
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    elsewhere = daemon.call(op="add_comment", profile="editor", page_id=P2,
                            text="on another page")
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    lost = _comment(daemon, idempotency_key="note-8")

    again = _comment(daemon, idempotency_key="note-8")

    assert long_before["code"] == elsewhere["code"] == lost["code"] == "outcome_unknown"
    assert again["ok"] is True and again["comment_id"] == fake.comments()[-1]["id"], again


@pytest.mark.parametrize("spoiled", ["null", '{"comment_id": ', "[" * 200_000])
def test_rows_of_other_comments_that_cannot_be_read_do_not_stop_the_retry(
    daemon: Daemon, fake: FakeNotion, spoiled: str
) -> None:
    done = daemon.call(op="add_comment", profile="editor", page_id=P2, text="on another page")
    fake.fail("/v1/comments$", 502, 1, method="POST")
    long_before = _comment(daemon, "lost long before")
    age(daemon, long_before["write_id"], 600)
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id IN (?, ?)",
                            (spoiled, done["write_id"], long_before["write_id"]))
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    _comment(daemon, idempotency_key="note-8b")

    again = _comment(daemon, idempotency_key="note-8b")

    assert again["ok"] is True and again["comment_id"] == fake.comments()[-1]["id"], again


@pytest.mark.parametrize("spoiled", ["null", '{"comment_id": ', "{}"])
def test_a_comment_made_whose_row_cannot_be_read_is_answered_with_why_it_has_no_id(
    daemon: Daemon, fake: FakeNotion, spoiled: str
) -> None:
    made = _comment(daemon, idempotency_key="note-8c")
    assert "warning" not in _comment(daemon, idempotency_key="note-8c")
    with daemon.conn:
        daemon.conn.execute("UPDATE writes SET after_json = ? WHERE id = ?",
                            (spoiled, made["write_id"]))

    again = _comment(daemon, idempotency_key="note-8c")

    assert (again["ok"], again["created"], again["write_id"]) == (True, False, made["write_id"])
    assert "comment_id" not in again and len(fake.comments()) == 1
    assert f"write {made['write_id']} made the comment" in again["warning"], again
    assert "could not be read" in again["warning"] and "list_comments" in again["warning"]
    # An empty list is not that there is none: one resolved is not listed.
    assert "resolved" in again["warning"], again


def test_a_write_sent_again_and_open_still_holds_the_retry(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Its row keeps the end of the request before, of long before the comment."""
    fake.fail("/v1/comments$", 502, 1, method="POST")
    other = _comment(daemon, "sent again")
    age(daemon, other["write_id"], 600)
    reopen(daemon, other["write_id"])
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    _comment(daemon, idempotency_key="note-9")

    again = _comment(daemon, idempotency_key="note-9")

    assert again["code"] == "ambiguous_retry", again
    assert f"another write {other['write_id']}" in again["error"], again


def test_the_key_of_another_request_is_an_idempotency_mismatch(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _comment(daemon, "the first text", idempotency_key="note-6")
    other_text = _comment(daemon, "another text", idempotency_key="note-6")
    made = daemon.call(op="create_page", profile="editor", parent={"collection": "example_db"},
                       properties={"Name": "Keyed"}, idempotency_key="page-6")
    page_key = _comment(daemon, idempotency_key="page-6")

    assert made["ok"] is True, made
    assert other_text["code"] == "idempotency_mismatch", other_text
    assert page_key["code"] == "idempotency_mismatch", page_key
    assert len(fake.comments()) == 1


# -- what the look finds, held to what was asked -------------------------------------
# The one comment a lost POST may have made is held to its plain text. One that
# differs may still be the one made: it is taken, the answer naming what differs. One
# that differs and was made more than the look back after the answer was lost is
# another's of the same token: nothing is taken and nothing made.


def _others_comment(fake: FakeNotion, words: str) -> dict:
    """A comment on the page by the integration's bot, made outside this daemon: as
    another install sharing its token makes one."""
    return fake._create_comment({"parent": {"page_id": P1}, "rich_text": [
        {"type": "text", "text": {"content": words}}]})


def test_a_lost_post_takes_a_comment_of_the_bot_saying_its_text_is_not_as_asked(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST")
    lost = _comment(daemon, idempotency_key="note-not-as")
    age(daemon, lost["write_id"], 61)
    others = _others_comment(fake, "someone else's note")

    again = _comment(daemon, idempotency_key="note-not-as")

    assert again["ok"] is True and again["comment_id"] == others["id"], again
    assert again["created"] is False and again["not_as_asked"] == ["text"], again
    assert _comment_posts(fake) == 1 and len(fake.comments()) == 1
    (row,) = _rows(daemon)
    assert row["state"] == "done"
    assert json.loads(row["after_json"])["not_as_asked"] == ["text"]
    once_more = _comment(daemon, idempotency_key="note-not-as")
    assert once_more["comment_id"] == others["id"], once_more
    assert once_more["not_as_asked"] == ["text"], once_more


def test_a_comment_of_the_bot_made_after_the_answer_was_lost_and_not_as_asked_is_ambiguous(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST")
    lost = _comment(daemon, idempotency_key="note-late")
    age(daemon, lost["write_id"], 600)
    others = _others_comment(fake, "someone else's note")

    again = _comment(daemon, idempotency_key="note-late")

    assert again["ok"] is False and again["code"] == "ambiguous_retry", again
    assert f"comment {others['id']}" in again["error"], again
    assert "(text)" in again["error"] and "new idempotency_key" in again["error"], again
    assert _comment_posts(fake) == 1 and len(fake.comments()) == 1
    (row,) = _rows(daemon)
    assert row["state"] == "unknown" and "comment_id" not in json.loads(row["after_json"])


def test_a_comment_as_asked_made_after_the_answer_was_lost_is_taken(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Late but as asked: nothing tells it apart from the one made, as before."""
    fake.fail("/v1/comments$", 502, 1, method="POST")
    lost = _comment(daemon, "the same words", idempotency_key="note-late-same")
    age(daemon, lost["write_id"], 600)
    others = _others_comment(fake, "the same words")

    again = _comment(daemon, "the same words", idempotency_key="note-late-same")

    assert again["ok"] is True and again["comment_id"] == others["id"], again
    assert "not_as_asked" not in again


def _closed_without_its_id(daemon: Daemon, monkeypatch: pytest.MonkeyPatch,
                           text: str, key: str) -> dict:
    """An add_comment whose POST landed and whose daemon broke as it closed the row,
    which keeps no comment id: `failed` after the write landed. Its row."""
    real = daemon.client.create_comment

    def answered_without_an_id(body: dict) -> dict:
        real(body)
        return {}

    monkeypatch.setattr(daemon.client, "create_comment", answered_without_an_id)
    call = {"op": "add_comment", "profile": "editor", "caller": "t", "page_id": P1,
            "text": text, "idempotency_key": key}
    may_have_landed(daemon.service.handle(call, os.getuid()))
    monkeypatch.setattr(daemon.client, "create_comment", real)
    row = _rows(daemon)[-1]
    assert row["state"] == "failed" and row["idempotency_key"] == key, row
    assert "comment_id" not in json.loads(row["after_json"]), row
    return row


def test_a_comment_of_the_bot_made_long_after_the_daemon_broke_is_not_taken_for_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The look of a retry holds a comment to the time the broken row ended."""
    row = _closed_without_its_id(daemon, monkeypatch, "a **note**", "note-closed")
    age(daemon, row["id"], 600)
    fake._comments.clear()  # a person deleted the one made
    others = _others_comment(fake, "someone else's note")

    again = _comment(daemon, idempotency_key="note-closed")

    assert again["ok"] is False and again["code"] == "ambiguous_retry", again
    assert f"comment {others['id']}" in again["error"], again
    assert _comment_posts(fake) == 1


def test_a_comment_another_broken_write_made_is_not_taken_by_a_retry(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two writes broke after their POST landed, keeping no comment id; the first one
    made is deleted. The other's comment may be the other's: the retry of the first
    does not take it."""
    first = _closed_without_its_id(daemon, monkeypatch, "the first note", "note-a")
    second = _closed_without_its_id(daemon, monkeypatch, "the second note", "note-b")
    made_first, made_second = fake.comments()
    fake._comments.remove(made_first)  # a person deleted the first one

    again = _comment(daemon, "the first note", idempotency_key="note-a")

    assert again["ok"] is False and again["code"] == "ambiguous_retry", again
    assert f"comment {made_second['id']}" in again["error"], again
    assert f"write {second['id']}" in again["error"], again
    assert _comment_posts(fake) == 2
    rows = {r["id"]: r for r in _rows(daemon)}
    assert "comment_id" not in json.loads(rows[first["id"]]["after_json"])


# -- another request with the key ----------------------------------------------------
# A client that retries regenerates its text, as with create_page: another request
# with the key of a comment left without an outcome is looked for as that one asked,
# once Notion lists a comment that fresh. Found, it answers that comment; none, it did
# not land, and the key goes to the new request.


def test_another_comment_with_the_key_of_one_that_did_not_land_takes_the_key(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST")
    lost = _comment(daemon, "the first text", idempotency_key="note-redo")
    assert lost["code"] == "outcome_unknown", lost
    age(daemon, lost["write_id"], 61)

    again = _comment(daemon, "the second text", idempotency_key="note-redo")

    assert again["ok"] is True and "input_differed" not in again, again
    (made,) = fake.comments()
    assert again["comment_id"] == made["id"] and made["rich_text"][0]["plain_text"] == (
        "the second text")
    assert _comment_posts(fake) == 2
    rows = {r["id"]: r for r in _rows(daemon)}
    assert (rows[lost["write_id"]]["state"], rows[lost["write_id"]]["reason"],
            rows[lost["write_id"]]["idempotency_key"]) == ("failed", "not_landed", None)
    new = rows[again["write_id"]]
    assert (new["state"], new["idempotency_key"]) == ("done", "note-redo")
    assert json.loads(new["after_json"])["text"] == "the second text"


def test_another_comment_with_the_key_of_one_that_landed_answers_that_comment(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    lost = _comment(daemon, "the first text", idempotency_key="note-landed")
    (made,) = fake.comments()
    age(daemon, lost["write_id"], 61)

    again = _comment(daemon, "the second text", idempotency_key="note-landed")

    assert again["ok"] is True and again["comment_id"] == made["id"], again
    assert again["created"] is False and again["input_differed"] is True, again
    assert again["write_id"] == lost["write_id"] and "not_as_asked" not in again, again
    assert _comment_posts(fake) == 1 and len(fake.comments()) == 1
    (row,) = _rows(daemon)
    assert (row["state"], row["reason"]) == ("done", "input_differed")
    assert json.loads(row["after_json"])["text"] == "the first text"


# Texts this version refuses: what Notion keeps nothing of, which a version before sent (but for
# U+2028 alone), and a link with no text, which none did: it stands for any text not read.
REFUSED_NOW = ["\u200b", "\u2028", "\x00", "`\u200b`", "a[](https://example.com)"]


def _sent_before(daemon: Daemon, text: str, key: str) -> dict:
    """A comment of `text` by a version before, which sent it as it stood."""
    with pytest.MonkeyPatch.context() as before:
        before.setattr(body, "inline", lambda said: (rich_text("the comment", said), ()))
        before.setattr(body, "nothing_kept", lambda rich: False)
        return _comment(daemon, text, idempotency_key=key)


def _refused_where_none(write_id: int) -> str:
    return (f"write {write_id}, which holds this idempotency_key, was left without an outcome: "
            "the call looks for the comment it may have made first, and only when there is none is "
            "refused: invalid_value: ")


@pytest.mark.parametrize("said", REFUSED_NOW, ids=ascii)
def test_a_lost_comment_of_a_text_refused_now_is_found_by_another_request(
    daemon: Daemon, fake: FakeNotion, said: str
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    lost = _sent_before(daemon, said, "note-before")
    assert lost["code"] == "outcome_unknown", lost
    (made,) = fake.comments()
    age(daemon, lost["write_id"], 61)

    again = _comment(daemon, "the second text", idempotency_key="note-before")

    assert again["ok"] is True and again["comment_id"] == made["id"], again
    assert again["created"] is False and again["input_differed"] is True, again
    assert again["write_id"] == lost["write_id"], again
    (row,) = _rows(daemon)
    assert (row["state"], row["idempotency_key"]) == ("done", "note-before")
    assert _comment_posts(fake) == 1


@pytest.mark.parametrize("said", REFUSED_NOW, ids=ascii)
@pytest.mark.parametrize("landed", ["done", "lost"])
def test_the_same_request_of_a_text_refused_now_answers_the_comment_it_made(
    daemon: Daemon, fake: FakeNotion, said: str, landed: str
) -> None:
    if landed == "lost":
        fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    first = _sent_before(daemon, said, "note-before")
    (made,) = fake.comments()
    shown = _comment(daemon, said, idempotency_key="note-before", dry_run=True)
    assert shown["ok"] is True and shown["dry_run"] is True, shown
    if landed == "done":
        assert shown["comment_id"] == made["id"], shown
    else:
        assert _refused_where_none(first["write_id"]) in shown["warning"], shown

    again = _comment(daemon, said, idempotency_key="note-before")

    assert again["ok"] is True and again["comment_id"] == made["id"], again
    assert again["created"] is False and again["write_id"] == first["write_id"], again
    (row,) = [r for r in _rows(daemon) if r["state"] != "dry_run"]
    assert (row["state"], row["idempotency_key"]) == ("done", "note-before")
    assert _comment_posts(fake) == 1


def test_a_comment_found_by_a_text_that_is_not_read_is_told_as_differing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    _sent_before(daemon, "a[](https://example.com)", "note-before")

    again = _comment(daemon, "a[](https://example.com)", idempotency_key="note-before")

    assert again["ok"] is True and again["not_as_asked"] == ["text"], again


def test_a_dry_run_of_a_text_refused_now_no_request_of_which_went_is_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(sent: dict) -> dict:
        raise RuntimeError("a bug of the daemon")

    monkeypatch.setattr(daemon.client, "create_comment", broken)
    _sent_before(daemon, "\u200b", "note-before")
    (row,) = _rows(daemon)
    assert _sent_none(row) and fake.comments() == []

    shown = _comment(daemon, "\u200b", idempotency_key="note-before", dry_run=True)

    assert shown["code"] == "invalid_value" and "text" in shown["error"], shown


def test_an_empty_text_found_as_it_was_asked_is_not_told_as_differing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    _sent_before(daemon, "\u200b", "note-before")

    again = _comment(daemon, "\u200b", idempotency_key="note-before")

    assert again["ok"] is True and "not_as_asked" not in again, again


@pytest.mark.parametrize("said", REFUSED_NOW, ids=ascii)
@pytest.mark.parametrize("first", ["the same", "another"])
def test_a_text_refused_now_that_did_not_land_is_refused_and_frees_the_key(
    daemon: Daemon, fake: FakeNotion, said: str, first: str
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST")
    lost = (_sent_before(daemon, said, "note-before") if first == "the same"
            else _comment(daemon, "the first text", idempotency_key="note-before"))
    age(daemon, lost["write_id"], 61)
    shown = _comment(daemon, said, idempotency_key="note-before", dry_run=True)
    assert shown["ok"] is True and "notion_request" not in shown, shown
    assert _refused_where_none(lost["write_id"]) in shown["warning"], shown
    assert "text" in shown["warning"].split("invalid_value")[1], shown

    again = _comment(daemon, said, idempotency_key="note-before")

    assert again["code"] == "invalid_value" and "text" in again["error"], again
    assert fake.comments() == [] and _comment_posts(fake) == 1
    after = _comment(daemon, "the second text", idempotency_key="note-before")
    assert after["ok"] is True and "input_differed" not in after, after
    assert len(fake.comments()) == 1


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("said", ["", " \n", *REFUSED_NOW], ids=ascii)
def test_a_new_comment_of_a_text_refused_is_refused_before_any_request(
    daemon: Daemon, fake: FakeNotion, said: str, dry_run: bool
) -> None:
    before = len(fake.requests)

    answer = _comment(daemon, said, idempotency_key="note-empty", anchor="no such text",
                      dry_run=dry_run)

    assert answer["code"] == "invalid_value" and "text" in answer["error"], answer
    assert "anchor" not in answer["error"], answer
    assert not [path for _method, path, _body, _ in fake.requests[before:]
                if "comments" in path or "blocks" in path]


def test_another_comment_soon_after_a_lost_post_waits_for_the_listing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST")
    lost = _comment(daemon, "the first text", idempotency_key="note-wait")

    soon = _comment(daemon, "the second text", idempotency_key="note-wait")

    assert soon["code"] == "outcome_unknown" and "retry not before" in soon["error"], soon
    assert soon["write_id"] == lost["write_id"]
    assert _comment_posts(fake) == 1 and fake.comments() == []
    (row,) = _rows(daemon)
    assert (row["state"], row["idempotency_key"]) == ("unknown", "note-wait")


def test_another_request_looks_for_a_lost_reply_in_the_discussion_it_asked(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The earlier request was a reply: a comment of the bot that starts a discussion
    is not what it made, though the new request starts one."""
    first = _comment(daemon, "the first note")
    fake.fail("/v1/comments$", 502, 1, method="POST")
    lost = _comment(daemon, "a reply", discussion_id=first["discussion_id"],
                    idempotency_key="note-reply")
    assert lost["code"] == "outcome_unknown", lost
    age(daemon, lost["write_id"], 61)
    others = _others_comment(fake, "a note of the bot")

    again = _comment(daemon, "a new note", idempotency_key="note-reply")

    assert again["ok"] is True and "input_differed" not in again, again
    assert again["comment_id"] != others["id"], again
    assert again["discussion_id"] not in (first["discussion_id"], others["discussion_id"])
    assert _comment_posts(fake) == 3
    rows = {r["id"]: r for r in _rows(daemon)}
    assert (rows[lost["write_id"]]["state"], rows[lost["write_id"]]["reason"]) == (
        "failed", "not_landed")


def test_another_comment_with_the_key_of_a_row_without_its_discussion_is_a_mismatch(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A row that does not say whether its comment was a reply (kept before rows said
    so) cannot be looked for as it asked: the key is refused by name."""
    fake.fail("/v1/comments$", 502, 1, method="POST")
    lost = _comment(daemon, "the first text", idempotency_key="note-old")
    age(daemon, lost["write_id"], 61)
    with daemon.conn:
        daemon.conn.execute(
            "UPDATE writes SET after_json = json_remove(after_json, '$.discussion_id') "
            "WHERE id = ?", (lost["write_id"],))

    again = _comment(daemon, "the second text", idempotency_key="note-old")

    assert again["code"] == "idempotency_mismatch", again
    assert f"write {lost['write_id']}" in again["error"], again
    assert _comment_posts(fake) == 1 and fake.comments() == []
    rows = {r["id"]: r for r in _rows(daemon)}
    assert (rows[lost["write_id"]]["state"], rows[lost["write_id"]]["idempotency_key"]) == (
        "unknown", "note-old")


def test_a_comment_on_another_page_with_the_key_of_a_lost_one_is_a_mismatch(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The look would be on the earlier comment's page, whose rights this call did not
    weigh."""
    fake.fail("/v1/comments$", 502, 1, method="POST")
    lost = _comment(daemon, idempotency_key="note-page")
    age(daemon, lost["write_id"], 61)

    elsewhere = daemon.call(op="add_comment", profile="editor", page_id=P2,
                            text="a **note**", idempotency_key="note-page")

    assert elsewhere["code"] == "idempotency_mismatch", elsewhere
    assert _comment_posts(fake) == 1 and fake.comments() == []


def test_a_key_that_is_no_text_is_refused_and_nothing_sent(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = _comment(daemon, idempotency_key="")

    assert answer["code"] == "invalid_value" and "idempotency_key" in answer["error"], answer
    assert fake.comments() == []


# A bug of the daemon in an add_comment with a key before its POST went ends its row
# `failed`, saying that no request of it went (`write_journal.UNSENT`): the same
# request with the key posts the comment at once, with no look and no wait, since
# no POST of it could have made one. One after its POST went is a lost answer:
# the retry looks for the comment first, as before.


def _broken_comment(daemon: Daemon, monkeypatch: pytest.MonkeyPatch, *,
                    lands: bool) -> dict:
    """An add_comment with a key that a bug of the daemon breaks, once its POST went
    (`lands`) or before it: then nothing was sent, and the answer says so."""
    real = daemon.client.create_comment

    def broken(body: dict) -> dict:
        if lands:
            real(body)
        raise RuntimeError("a bug of the daemon")

    monkeypatch.setattr(daemon.client, "create_comment", broken)
    answer: dict = {}
    if lands:
        call = {"op": "add_comment", "profile": "editor", "caller": "t", "page_id": P1,
                "text": "a **note**", "idempotency_key": "note-bug"}
        may_have_landed(daemon.service.handle(call, os.getuid()))
    else:
        answer = _comment(daemon, idempotency_key="note-bug")
    monkeypatch.setattr(daemon.client, "create_comment", real)
    return answer


def _sent_none(row: dict) -> bool:
    return bool(json.loads(row["after_json"] or "{}").get("unsent"))


def test_the_same_comment_right_after_one_broken_before_its_post_is_posted_at_once(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    broken = _broken_comment(daemon, monkeypatch, lands=False)
    assert broken["code"] == "internal_error" and "nothing was written" in broken["error"]
    (first,) = _rows(daemon)
    assert (first["state"], first["reason"], first["idempotency_key"]) == (
        "failed", "RuntimeError", "note-bug")
    assert _sent_none(first) and fake.comments() == []
    looks = len(fake.requests)

    again = _comment(daemon, idempotency_key="note-bug")

    assert again["ok"] is True and again["write_id"] == broken["write_id"], again
    (made,) = fake.comments()
    assert again["comment_id"] == made["id"] and _comment_posts(fake) == 1
    # No look at the comments of the page before it: the POST is the first request
    # to /v1/comments since.
    to_comments = [(m, urlsplit(path).path) for m, path, _b, _h in fake.requests[looks:]
                   if urlsplit(path).path == "/v1/comments"]
    assert to_comments == [("POST", "/v1/comments")], fake.requests[looks:]
    (row,) = _rows(daemon)
    assert row["state"] == "done" and not _sent_none(row)
    assert json.loads(row["after_json"])["comment_id"] == made["id"]

    # The key is done now: the same request answers that comment, no second one.
    third = _comment(daemon, idempotency_key="note-bug")
    assert third["ok"] is True and third["created"] is False
    assert third["comment_id"] == made["id"] and _comment_posts(fake) == 1


def test_a_comment_broken_twice_before_its_post_is_still_posted_at_once(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broken_comment(daemon, monkeypatch, lands=False)
    second = _broken_comment(daemon, monkeypatch, lands=False)
    assert second["code"] == "internal_error" and "nothing was written" in second["error"]
    (row,) = _rows(daemon)
    assert row["state"] == "failed" and _sent_none(row)

    again = _comment(daemon, idempotency_key="note-bug")

    assert again["ok"] is True, again
    assert len(fake.comments()) == 1 and _comment_posts(fake) == 1


def test_a_lost_answer_to_the_post_after_an_unsent_comment_waits_for_the_listing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broken_comment(daemon, monkeypatch, lands=False)
    fake.fail("/v1/comments$", 502, 1, method="POST")

    lost = _comment(daemon, idempotency_key="note-bug")
    assert lost["code"] == "outcome_unknown", lost
    (row,) = _rows(daemon)
    assert row["state"] == "unknown" and not _sent_none(row)

    soon = _comment(daemon, idempotency_key="note-bug")

    assert soon["code"] == "outcome_unknown" and "retry not before" in soon["error"], soon
    assert _comment_posts(fake) == 1 and fake.comments() == []


def test_a_comment_stopped_after_its_unsent_row_was_taken_up_is_made_once(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Broken before its POST, then stopped once its row is pending again and before
    the POST goes, then a POST whose answer is lost, then the same request once more:
    one comment."""
    _broken_comment(daemon, monkeypatch, lands=False)
    real = daemon.client.create_comment

    def stopped(body: dict) -> dict:
        raise KeyboardInterrupt

    monkeypatch.setattr(daemon.client, "create_comment", stopped)
    call = {"op": "add_comment", "profile": "editor", "caller": "t", "page_id": P1,
            "text": "a **note**", "idempotency_key": "note-bug"}
    with pytest.raises(KeyboardInterrupt):
        daemon.service.handle(call, os.getuid())
    monkeypatch.setattr(daemon.client, "create_comment", real)
    (row,) = _rows(daemon)
    assert row["state"] == "unknown" and not _sent_none(row), row
    assert _comment_posts(fake) == 0
    age(daemon, row["id"], 61)

    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    lost = _comment(daemon, idempotency_key="note-bug")
    assert lost["code"] == "outcome_unknown", lost
    (made,) = fake.comments()

    again = _comment(daemon, idempotency_key="note-bug")

    assert again["ok"] is True and again["created"] is False, again
    assert again["comment_id"] == made["id"] and again["write_id"] == row["id"]
    assert len(fake.comments()) == 1 and _comment_posts(fake) == 1
    (done,) = _rows(daemon)
    assert done["state"] == "done" and not _sent_none(done)


def test_a_retry_broken_after_a_lost_post_does_not_say_none_went_and_waits(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lost answer, then a retry with the key that a bug breaks before its own POST:
    a POST of the row went before, so its row does not say that none did, and the
    next retry waits for the listing as after any lost answer, posting nothing."""
    fake.fail("/v1/comments$", 502, 1, method="POST")
    lost = _comment(daemon, idempotency_key="note-bug")
    assert lost["code"] == "outcome_unknown", lost
    age(daemon, lost["write_id"], 61)

    broken = _broken_comment(daemon, monkeypatch, lands=False)

    # Nor does the answer say that nothing was written: the lost POST may have been.
    assert broken["code"] == "outcome_unknown" and "nothing was" not in broken["error"], broken
    (row,) = _rows(daemon)
    assert (row["state"], row["idempotency_key"]) == ("unknown", "note-bug"), row
    assert not _sent_none(row)
    soon = _comment(daemon, idempotency_key="note-bug")
    assert soon["code"] == "outcome_unknown" and "retry not before" in soon["error"], soon
    assert _comment_posts(fake) == 1 and fake.comments() == []


def test_the_same_comment_right_after_one_broken_after_its_post_looks_for_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broken_comment(daemon, monkeypatch, lands=True)
    (row,) = _rows(daemon)
    assert row["state"] == "unknown" and not _sent_none(row)
    (made,) = fake.comments()

    soon = _comment(daemon, idempotency_key="note-bug")

    # The look of a lost answer, not a second POST: it finds the comment the POST made.
    assert soon["ok"] is True and soon["created"] is False, soon
    assert soon["comment_id"] == made["id"] and _comment_posts(fake) == 1


def test_another_comment_with_the_key_of_one_broken_before_its_post_is_a_mismatch(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _broken_comment(daemon, monkeypatch, lands=False)

    other = _comment(daemon, "another text", idempotency_key="note-bug")

    assert other["code"] == "idempotency_mismatch", other
    assert _comment_posts(fake) == 0 and fake.comments() == []


# -- a reply in a discussion ----------------------------------------------------------


def test_a_reply_goes_into_the_discussion_of_the_page(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = _comment(daemon, "first")

    answer = _comment(daemon, "reply", discussion_id=first["discussion_id"])

    assert answer["ok"] is True, answer
    (_, reply) = fake.comments()
    assert reply["discussion_id"] == first["discussion_id"]
    (_, _, sent, _) = [r for r in fake.requests if r[0] == "POST"][-1]
    assert set(sent) == {"discussion_id", "rich_text"}
    assert json.loads(_rows(daemon)[1]["after_json"])["discussion_id"] == first["discussion_id"]


def test_a_reply_names_its_discussion_in_capitals(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = _comment(daemon, "first")
    named = first["discussion_id"].upper()
    assert named != first["discussion_id"]

    answer = _comment(daemon, "reply", discussion_id=named)

    assert answer["ok"] is True, answer
    # Notion is sent the id as it spells it.
    (_, _, sent, _) = [r for r in fake.requests if r[0] == "POST"][-1]
    assert sent["discussion_id"] == first["discussion_id"]


def test_a_discussion_not_on_the_page_is_refused_and_nothing_is_sent(
    daemon: Daemon, fake: FakeNotion
) -> None:
    # The page of a discussion is the one Notion lists it under, not the
    # caller's word: one on another page is not found on this one.
    other = daemon.call(op="add_comment", profile="editor", page_id=P2, text="there")
    assert other["ok"] is True, other

    answer = _comment(daemon, "reply", discussion_id=other["discussion_id"])

    assert answer["code"] == "invalid_value", answer
    assert f"no discussion {other['discussion_id']} on page {P1}" in answer["error"]
    assert len(fake.comments()) == 1


def test_a_discussion_is_looked_for_past_the_first_hundred_comments(
    daemon: Daemon, fake: FakeNotion
) -> None:
    for n in range(101):
        fake._create_comment({"parent": {"page_id": P1}, "rich_text": [
            {"type": "text", "text": {"content": f"c{n}"}}]})
    last = fake.comments()[-1]["discussion_id"]

    answer = _comment(daemon, "reply", discussion_id=last.replace("-", ""))

    assert answer["ok"] is True, answer
    assert fake.comments()[-1]["discussion_id"] == last


# -- the comments of a page -------------------------------------------------------------


def test_the_comments_of_a_page_are_read_live_oldest_first_as_markdown(
    daemon: Daemon, fake: FakeNotion
) -> None:
    first = _comment(daemon, "a **note** [l](https://example.com/p)")
    _comment(daemon, "reply", discussion_id=first["discussion_id"])
    _comment(daemon, "another")

    answer = daemon.call(op="list_comments", page_id=P1)

    assert answer["ok"] is True, answer
    made = fake.comments()
    assert answer["comments"] == [
        {"id": c["id"], "discussion_id": c["discussion_id"], "created_time": c["created_time"],
         "created_by": c["created_by"]["id"], "text": text, "lossless": True}
        for c, text in zip(made, ["a **note** [l](https://example.com/p)", "reply", "another"],
                           strict=True)
    ]
    assert [r["op"] for r in daemon.writes()] == ["add_comment"] * 3  # a read leaves no row


def test_the_comments_of_a_page_are_read_past_the_first_hundred(
    daemon: Daemon, fake: FakeNotion
) -> None:
    for n in range(101):
        fake._create_comment({"parent": {"page_id": P1}, "rich_text": [
            {"type": "text", "text": {"content": f"c{n}"}}]})

    answer = daemon.call(op="list_comments", page_id=P1)

    assert [c["text"] for c in answer["comments"]] == [f"c{n}" for n in range(101)]


def test_the_comments_of_no_page_is_a_notion_error(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = daemon.call(op="list_comments", page_id="00000000-0000-4000-8000-0000000000ff")

    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert "HTTP 404" in answer["error"]


# -- bounds and refusals -------------------------------------------------------------


def _many(fake: FakeNotion, n: int) -> None:
    for k in range(n):
        fake._create_comment({"parent": {"page_id": P1}, "rich_text": [
            {"type": "text", "text": {"content": f"c{k}"}}]})


def test_comments_read_in_more_requests_than_a_live_read_takes_are_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 2)
    _many(fake, 201)

    answer = daemon.call(op="list_comments", page_id=P1)

    # The page's own list in the first call: no tree has been read beside it.
    assert answer["code"] == "too_many_comments", answer
    assert "at most 2 requests" in answer["error"], answer["error"]
    assert "tree" not in answer["error"]


def test_a_discussion_looked_for_in_more_requests_is_refused_and_nothing_sent(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 2)
    _many(fake, 201)
    last = fake.comments()[-1]["discussion_id"]

    answer = _comment(daemon, "reply", discussion_id=last)

    assert answer["code"] == "too_many_comments", answer
    assert len(fake.comments()) == 201


def test_comments_read_in_as_many_requests_as_a_live_read_takes_are_read(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 2)
    _many(fake, 200)

    answer = daemon.call(op="list_comments", page_id=P1)
    assert len(answer["comments"]) == 200
    # The page's list took the bound: its blocks are read by the next call.
    assert answer["next"] == P1


def test_each_comment_says_whether_its_markdown_carries_all_of_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _comment(daemon, "plain")
    fake._create_comment({"parent": {"page_id": P1}, "rich_text": [
        {"type": "text", "text": {"content": "red"}, "annotations": {"color": "red"}}]})

    answer = daemon.call(op="list_comments", page_id=P1)

    assert [(c["text"], c["lossless"]) for c in answer["comments"]] == [
        ("plain", True), ("red", False)]


@pytest.mark.parametrize("discussion_id", [123, ""])
def test_a_discussion_id_that_is_not_an_id_is_refused(
    daemon: Daemon, fake: FakeNotion, discussion_id: object
) -> None:
    answer = _comment(daemon, "reply", discussion_id=discussion_id)

    assert answer["code"] == "invalid_value" and "discussion_id" in answer["error"], answer
    assert fake.comments() == []


def test_a_key_add_comment_does_not_take_is_refused_and_nothing_sent(
    daemon: Daemon, fake: FakeNotion
) -> None:
    # Notion would take it without a word; the daemon refuses it first.
    answer = _comment(daemon, display_name={"type": "custom", "custom": {"name": "x"}})

    assert answer["code"] == "invalid_value" and "display_name" in answer["error"], answer
    assert fake.comments() == []


@pytest.mark.parametrize("cut", ["drop_next_cursor", "drop_has_more"])
def test_a_listing_of_comments_notion_left_without_its_next_page_is_a_notion_error(
    daemon: Daemon, fake: FakeNotion, cut: str
) -> None:
    _many(fake, 101)
    getattr(fake, cut)()

    answer = daemon.call(op="list_comments", page_id=P1)

    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert "has_more" in answer["error"]



# -- a comment on a block of the page ------------------------------------------------
# The caller sees the body as markdown, not its blocks: `anchor` is a fragment of
# the text of exactly one block, looked for in the live tree of the page.


def _body(fake: FakeNotion, parent: str, blocks: list[dict]) -> None:
    """The blocks under `parent`, each one's children under it, one level per listing."""
    fake.put_children(parent, [{k: v for k, v in b.items() if k != "children"} for b in blocks])
    for b in blocks:
        if b.get("children"):
            _body(fake, b["id"], b["children"])


def _nested(fake: FakeNotion) -> dict:
    """A body whose block "the nested **line**" sits inside a list item; returns it."""
    inner = block("paragraph", "the nested ", {"type": "text", "text": {"content": "line"},
                                               "annotations": {"bold": True}})
    _body(fake, P1, [block("paragraph", "an opening"),
                     block("bulleted_list_item", "an item", children=[inner])])
    return inner


def _gets_of_blocks(fake: FakeNotion) -> list[str]:
    return [p for m, p, _b, _h in fake.requests if m == "GET" and p.startswith("/v1/blocks/")]


def test_an_anchor_puts_the_comment_on_its_block_nested_or_not(
    daemon: Daemon, fake: FakeNotion
) -> None:
    inner = _nested(fake)

    answer = _comment(daemon, "about it", anchor="nested **line**", idempotency_key="note-2")
    again = _comment(daemon, "about it", anchor="nested **line**", idempotency_key="note-2")

    assert answer["ok"] is True, answer
    assert again["created"] is False and again["block_id"] == inner["id"], again
    (made,) = fake.comments()
    assert made["parent"] == {"type": "block_id", "block_id": inner["id"]}
    assert answer == {"ok": True, "write_id": answer["write_id"], "comment_id": made["id"],
                      "discussion_id": made["discussion_id"], "block_id": inner["id"]}
    (row,) = _rows(daemon)
    assert row["state"] == "done" and row["target_kind"] == "page" and row["target_id"] == P1
    assert json.loads(row["after_json"]) == {
        "comment_id": made["id"], "discussion_id": made["discussion_id"],
        "block_id": inner["id"], "anchor": "nested **line**", "text": "about it"}


def test_an_anchor_is_matched_by_the_plain_text_of_a_block_too(
    daemon: Daemon, fake: FakeNotion
) -> None:
    inner = _nested(fake)

    answer = _comment(daemon, "x", anchor="the nested line")

    assert answer["ok"] is True and answer["block_id"] == inner["id"], answer


def test_an_anchor_is_matched_by_the_plain_text_with_its_spaces_at_a_line_break(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Markdown carries no space there, so no other form of the text holds them."""
    one = block("paragraph", "the ", text("first", bold=True), " \n second")
    _body(fake, P1, [one, block("paragraph", "another")])

    answer = _comment(daemon, "x", anchor="the first \n second")

    assert answer["ok"] is True and answer["block_id"] == one["id"], answer


@pytest.mark.parametrize("one", [
    block("paragraph", "the snake_case ", text("line", bold=True)),
    block("bulleted_list_item", "the ", text("line", href="https://example.com/a_b"), " of it"),
    block("to_do", "the line", checked=True),
    block("callout", "the ", text("line", href="https://example.com/a_b")),
    block("code", "the line = 1\nend", language="python"),
    block("paragraph", "the line of a cafe\u0301"),
], ids=["marks", "a link", "a task", "a callout with a link", "code", "a letter of two characters"])
def test_a_fragment_search_gives_of_a_block_whole_is_an_anchor(
    daemon: Daemon, fake: FakeNotion, one: dict
) -> None:
    _body(fake, P1, [one, block("paragraph", "another")])
    shown = fragment(render([one]).markdown, "line")
    assert shown is not None and "…" not in shown

    answer = _comment(daemon, "x", anchor=shown)

    assert answer["ok"] is True and answer["block_id"] == one["id"], answer


@pytest.mark.parametrize(("anchor", "found"), [("nowhere", 0), ("an ", 2)])
def test_an_anchor_of_no_block_or_of_two_is_refused_and_nothing_is_sent(
    daemon: Daemon, fake: FakeNotion, anchor: str, found: int
) -> None:
    _nested(fake)

    answer = _comment(daemon, "x", anchor=anchor)

    assert answer["code"] == "invalid_value", answer
    assert f"matches {found} blocks" in answer["error"]
    assert fake.comments() == []
    assert not [r for r in fake.requests if r[:2] == ("POST", "/v1/comments")]
    (row,) = _rows(daemon)
    assert row["state"] == "refused"


def test_an_anchor_inside_a_sub_page_is_not_found(
    daemon: Daemon, fake: FakeNotion
) -> None:
    sub = {**other("child_page", {"title": "Sub"}), "has_children": True}
    _body(fake, P1, [block("paragraph", "top"), sub])
    fake.put_children(sub["id"], [block("paragraph", "inside the sub-page")])

    answer = _comment(daemon, "x", anchor="inside the sub-page")

    assert answer["code"] == "invalid_value" and "matches 0 blocks" in answer["error"], answer
    assert fake.comments() == []


@pytest.mark.parametrize("anchor", ["", "   ", 7])
def test_an_anchor_that_is_no_text_is_refused(
    daemon: Daemon, fake: FakeNotion, anchor: object
) -> None:
    _nested(fake)

    answer = _comment(daemon, "x", anchor=anchor)

    assert answer["code"] == "invalid_value" and "anchor" in answer["error"], answer
    assert fake.comments() == []


def test_a_comment_on_a_block_as_deep_as_notion_holds_goes_again_after_a_429(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The look before it goes again follows the block up to the page, however deep."""
    held = inner = block("paragraph", "the nested line")
    for _ in range(body.DEPTH_MAX - 1):
        held = block("bulleted_list_item", "an item", children=[held])
    _body(fake, P1, [held])
    fake.fail("^/v1/comments$", 429, 1, method="POST", code="rate_limited", retry_after="1")

    answer = _comment(daemon, "on the block", anchor="the nested line")

    assert answer["ok"] is True, answer
    assert answer["block_id"] == inner["id"]


def test_a_thread_of_a_block_is_answered_with_its_anchor_only(
    daemon: Daemon, fake: FakeNotion
) -> None:
    inner = _nested(fake)
    first = _comment(daemon, "first", anchor="nested")
    assert first["ok"] is True, first

    without = _comment(daemon, "reply", discussion_id=first["discussion_id"])
    assert without["code"] == "invalid_value", without
    assert len(fake.comments()) == 1

    answer = _comment(daemon, "reply", discussion_id=first["discussion_id"], anchor="nested")

    assert answer["ok"] is True, answer
    (_, reply) = fake.comments()
    assert reply["discussion_id"] == first["discussion_id"]
    assert reply["parent"] == {"type": "block_id", "block_id": inner["id"]}
    (_, _, sent, _) = [r for r in fake.requests if r[0] == "POST"][-1]
    assert set(sent) == {"discussion_id", "rich_text"}


def test_the_comments_of_a_block_are_read_by_its_anchor(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _nested(fake)
    _comment(daemon, "on the page")
    _comment(daemon, "on the block", anchor="nested")

    on_block = daemon.call(op="list_comments", page_id=P1, anchor="nested")
    on_page = daemon.call(op="list_comments", page_id=P1)

    assert [c["text"] for c in on_block["comments"]] == ["on the block"], on_block
    assert [c["text"] for c in on_page["comments"]] == ["on the page", "on the block"], on_page


def test_without_an_anchor_the_comments_of_every_block_are_read_each_naming_its_block(
    daemon: Daemon, fake: FakeNotion
) -> None:
    inner = _nested(fake)
    on_page = _comment(daemon, "on the page")
    on_block = _comment(daemon, "on the block", anchor="nested")
    reply = _comment(daemon, "a reply", anchor="nested", discussion_id=on_block["discussion_id"])
    later = _comment(daemon, "later on the page")
    for made in fake.comments():
        made["created_time"] = "2026-10-18T07:00:00.000Z"

    answer = daemon.call(op="list_comments", page_id=P1)

    # Of one minute they stand as listed: the page's own, then block by block.
    assert answer["ok"] is True, answer
    assert [(c["id"], c["text"]) for c in answer["comments"]] == [
        (on_page["comment_id"], "on the page"), (later["comment_id"], "later on the page"),
        (on_block["comment_id"], "on the block"), (reply["comment_id"], "a reply")]
    block_of = {"id": inner["id"], "type": "paragraph", "text": "the nested line"}
    assert [c.get("block") for c in answer["comments"]] == [None, None, block_of, block_of]
    assert "block" not in answer["comments"][0]

    # An earlier minute comes first, wherever it is listed.
    for made in fake.comments()[1:3]:
        made["created_time"] = "2026-10-18T06:59:00.000Z"
    assert [c["text"] for c in daemon.call(op="list_comments", page_id=P1)["comments"]] == [
        "on the block", "a reply", "on the page", "later on the page"]


def test_the_tool_of_the_comments_of_a_page_is_list_comments_alone(daemon: Daemon) -> None:
    _comment(daemon, "on the page")

    async def body(s):
        return (set(await s.tools()), await s.call("list_comments", page_id=P1),
                await s.call("comments", page_id=P1), await s.call("no_such_tool", page_id=P1))

    listed, found, old, unknown = _session(_config(daemon), body)

    assert "list_comments" in listed and "comments" not in listed
    assert json.loads(_text(found)) == daemon.call(op="list_comments", page_id=P1)
    assert old.is_error and _text(old) == _text(unknown).replace("no_such_tool", "comments")


def test_a_daemon_before_the_name_refuses_the_comments_alone(daemon: Daemon) -> None:
    """The server is updated and `trove-sync` is not: it knows the read as `comments`."""
    stub = Stub(daemon.root / "stub.sock", json.dumps({
        "ok": False, "code": "invalid_value",
        "error": f"invalid_value: {no_operation('list_comments')}; this daemon carries out: "
                 "read_body, comments, list_templates"}).encode() + b"\n")

    async def body(s):
        return (await s.call("list_comments", page_id=P1), await s.call("inspect_sync"),
                await s.call("query", collection="example_db"))

    try:
        refused, *others = _session(
            _config(daemon, socket_path=daemon.root / "stub.sock"), body)
    finally:
        stub.close()

    assert refused.is_error and _text(refused) == (
        "invalid_value: trove-sync is of an older version than this server and has no "
        "list_comments: update it and restart it; nothing was read")
    assert [answer.is_error for answer in others] == [False, False]
    (asked,) = stub.requests
    assert json.loads(asked) == {"op": "list_comments", "page_id": P1}


def test_a_server_before_the_name_is_refused_the_comments_alone(daemon: Daemon) -> None:
    """`trove-sync` is updated and the server of a session already open is not: it asks
    for `comments`."""
    old = daemon.call(op="comments", page_id=P1)

    assert old["ok"] is False and old["code"] == "invalid_value", old
    assert old["error"].startswith(f"invalid_value: {no_operation('comments')}; "), old
    assert "list_comments" in old["error"], old
    assert daemon.call(op="read_body", page_id=P1)["ok"] is True
    assert daemon.call(op="list_templates", collection="example_db")["ok"] is True


def test_the_description_says_how_far_oldest_first_goes(daemon: Daemon) -> None:
    async def body(s):
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="editor")
    assert "to the minute" in (tools["list_comments"].description or "")


def test_the_comments_of_a_block_read_by_its_anchor_are_oldest_first(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Notion's list is not sorted here: the answer is, as without an anchor."""
    _nested(fake)
    _comment(daemon, "listed first", anchor="nested")
    _comment(daemon, "listed second", anchor="nested")
    first, second = fake.comments()
    first["created_time"], second["created_time"] = (
        "2026-10-18T07:01:00.000Z", "2026-10-18T07:00:00.000Z")

    answer = daemon.call(op="list_comments", page_id=P1, anchor="nested")

    assert [c["text"] for c in answer["comments"]] == ["listed second", "listed first"]


def test_the_tool_gives_comments_of_one_minute_as_notion_lists_them(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Notion dates a comment to the minute, so within one there is nothing to
    order by: not the order they were made in."""
    _nested(fake)
    _comment(daemon, "made first, on the block", anchor="nested")
    _comment(daemon, "on the page")
    _comment(daemon, "on the page again")
    made = fake.comments()
    assert all(c["created_time"].endswith(":00.000Z") for c in made), made
    for c in made:  # the three calls may have straddled a minute
        c["created_time"] = made[0]["created_time"]

    async def body(s):
        return json.loads(_text(await s.call("list_comments", page_id=P1)))

    answer = _session(_config(daemon), body, TROVE_PROFILE="editor")

    assert [c["text"] for c in answer["comments"]] == [
        "on the page", "on the page again", "made first, on the block"], answer


def test_the_description_says_oldest_first_holds_within_one_answer(daemon: Daemon) -> None:
    async def body(s):
        return await s.tools()

    tools = _session(_config(daemon), body, TROVE_PROFILE="editor")
    assert "oldest first holds within one answer, not across them" in (
        tools["list_comments"].description or "")


def test_the_comments_of_a_block_read_by_its_anchor_name_their_block(
    daemon: Daemon, fake: FakeNotion
) -> None:
    inner = _nested(fake)
    _comment(daemon, "on the block", anchor="nested")

    (comment,) = daemon.call(op="list_comments", page_id=P1, anchor="nested")["comments"]

    assert comment["block"] == {"id": inner["id"], "type": "paragraph",
                                "text": "the nested line"}


def test_a_long_text_of_a_block_is_cut_where_its_comment_names_it(
    daemon: Daemon, fake: FakeNotion
) -> None:
    long = block("paragraph", "word " * 40)
    _body(fake, P1, [long])
    _comment(daemon, "on it", anchor="word word")

    (comment,) = daemon.call(op="list_comments", page_id=P1)["comments"]

    assert comment["block"]["text"] == ("word " * 16).strip() + "\N{HORIZONTAL ELLIPSIS}"


def test_the_comments_of_a_sub_page_inside_are_not_read(
    daemon: Daemon, fake: FakeNotion
) -> None:
    sub = other("child_page", {"title": "Sub"})
    _body(fake, P1, [block("paragraph", "kept"), sub])

    daemon.call(op="list_comments", page_id=P1)

    asked = [p for m, p, _b, _h in fake.requests if m == "GET" and p.startswith("/v1/comments")]
    assert len(asked) == 2 and not any(sub["id"] in p for p in asked), asked


def _three(fake: FakeNotion, daemon: Daemon) -> list[dict]:
    """A body of three paragraphs, a comment on the page and one on each block."""
    blocks = [block("paragraph", f"line {n}") for n in (1, 2, 3)]
    _body(fake, P1, blocks)
    _comment(daemon, "on the page")
    for n in (1, 2, 3):
        _comment(daemon, f"on {n}", anchor=f"line {n}")
    return blocks


def test_a_page_past_the_bound_is_read_in_turns_by_next_and_after(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _three(fake, daemon)
    # The page's list, its block and its children, then the lists of two blocks.
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 5)

    first = daemon.call(op="list_comments", page_id=P1)
    assert first["ok"] is True, first
    assert [c["text"] for c in first["comments"]] == ["on the page", "on 1", "on 2"]
    assert first["next"]

    second = daemon.call(op="list_comments", page_id=P1, after=first["next"])
    assert [c["text"] for c in second["comments"]] == ["on 3"], second
    assert "next" not in second


def test_the_tree_and_the_lists_share_one_bound(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _three(fake, daemon)
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 5)
    before = len(fake.requests)

    daemon.call(op="list_comments", page_id=P1)

    assert len([r for r in fake.requests[before:] if r[0] == "GET"]) == 5


def test_a_tree_past_what_is_left_after_the_page_s_list_is_next_by_the_page(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _three(fake, daemon)
    _many(fake, 100)  # the page's list takes two requests
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 3)

    first = daemon.call(op="list_comments", page_id=P1)
    assert len(first["comments"]) == 101 and first["next"] == P1, first

    second = daemon.call(op="list_comments", page_id=P1, after=P1)
    assert [c["text"] for c in second["comments"]] == ["on 1"], second
    third = daemon.call(op="list_comments", page_id=P1, after=second["next"])
    assert [c["text"] for c in third["comments"]] == ["on 2", "on 3"], third


def test_after_a_block_no_longer_in_the_tree_is_refused(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocks = _three(fake, daemon)
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 5)
    first = daemon.call(op="list_comments", page_id=P1)
    _body(fake, P1, blocks[:2])

    answer = daemon.call(op="list_comments", page_id=P1, after=first["next"])

    assert answer["code"] == "invalid_value" and "without after" in answer["error"], answer


@pytest.mark.parametrize("after", [
    "00000000-0000-4000-c000-0000000009ff", "e30", "not a cursor!", "W10", 7])
def test_an_after_that_is_no_next_is_refused_and_nothing_is_asked(
    daemon: Daemon, fake: FakeNotion, after: object
) -> None:
    _three(fake, daemon)
    before = len(fake.requests)

    answer = daemon.call(op="list_comments", page_id=P1, after=after)

    assert answer["code"] == "invalid_value" and "after" in answer["error"], answer
    assert fake.requests[before:] == []


def test_the_next_of_one_page_is_not_taken_for_another(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _three(fake, daemon)
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 5)
    first = daemon.call(op="list_comments", page_id=P1)

    answer = daemon.call(op="list_comments", page_id=P2, after=first["next"])

    assert answer["code"] == "invalid_value" and "without after" in answer["error"], answer


def test_after_with_an_anchor_is_refused(daemon: Daemon, fake: FakeNotion) -> None:
    blocks = _three(fake, daemon)

    answer = daemon.call(op="list_comments", page_id=P1, anchor="line 1", after=blocks[1]["id"])

    assert answer["code"] == "invalid_value" and "after" in answer["error"], answer


def test_a_block_whose_own_list_does_not_fit_the_bound_is_too_many_comments(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocks = _three(fake, daemon)
    for k in range(300):
        fake._create_comment({"parent": {"block_id": blocks[0]["id"]}, "rich_text": [
            {"type": "text", "text": {"content": f"c{k}"}}]})
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 4)

    first = daemon.call(op="list_comments", page_id=P1)
    assert [c["text"] for c in first["comments"]] == ["on the page"], first
    answer = daemon.call(op="list_comments", page_id=P1, after=first["next"])

    assert answer["code"] == "too_many_comments", answer
    # A block's list, gone on at: what finds the block comes out of the same call.
    assert "at most 4 requests" in answer["error"], answer["error"]
    assert "finding the block" in answer["error"] and "tree" not in answer["error"]


# -- going on without reading the tree again ------------------------------------------


def _asked(fake: FakeNotion, since: int) -> list[str]:
    """What was read after request `since`: `tree:<block>` for a listing of
    children, `list:<block>` for one of comments, `block:<id>` for a block."""
    out = []
    for method, path, _body_, _headers in fake.requests[since:]:
        assert method == "GET", path
        url = urlsplit(path)
        parts = url.path.split("/")
        if parts[2] == "comments":
            out.append("list:" + parse_qs(url.query)["block_id"][0])
        else:
            out.append(("tree:" if parts[-1] == "children" else "block:") + parts[3])
    return out


def _read_in_turns(daemon: Daemon) -> list[dict]:
    """Every answer of list_comments on P1, `after` carried from each to the next."""
    answers = [daemon.call(op="list_comments", page_id=P1)]
    while "next" in answers[-1]:
        assert len(answers) < 200, "the listing does not move"
        answers.append(daemon.call(op="list_comments", page_id=P1, after=answers[-1]["next"]))
    assert all(a["ok"] for a in answers), answers[-1]
    return answers


def _texts_of(answers: list[dict]) -> list[str]:
    return [c["text"] for a in answers for c in a["comments"]]


def _nest(fake: FakeNotion, daemon: Daemon) -> dict[str, dict]:
    """Blocks A (with a1, a2), B and C, a comment on each."""
    a1, a2 = block("paragraph", "child one"), block("paragraph", "child two")
    top = [block("bulleted_list_item", "first top", children=[a1, a2]),
           block("paragraph", "second top"), block("paragraph", "third top")]
    _body(fake, P1, top)
    named = {"A": top[0], "a1": a1, "a2": a2, "B": top[1], "C": top[2]}
    for name, made in named.items():
        fake._create_comment({"parent": {"block_id": made["id"]}, "rich_text": [
            {"type": "text", "text": {"content": name}}]})
    return named


def test_going_on_does_not_read_the_subtree_already_passed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    named = _nest(fake, daemon)
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 8)
    first = daemon.call(op="list_comments", page_id=P1)
    assert [c["text"] for c in first["comments"]] == ["A", "a1", "a2", "B"], first
    since = len(fake.requests)

    second = daemon.call(op="list_comments", page_id=P1, after=first["next"])

    assert [c["text"] for c in second["comments"]] == ["C"], second
    assert "next" not in second
    assert _asked(fake, since) == [f"tree:{P1}", f"list:{named['C']['id']}"]


def test_going_on_inside_a_subtree_reads_its_level_and_climbs_back(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    named = _nest(fake, daemon)
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 6)
    first = daemon.call(op="list_comments", page_id=P1)
    assert [c["text"] for c in first["comments"]] == ["A", "a1"], first
    since = len(fake.requests)

    second = daemon.call(op="list_comments", page_id=P1, after=first["next"])

    assert [c["text"] for c in second["comments"]] == ["a2", "B", "C"], second
    ids = {name: made["id"] for name, made in named.items()}
    # The path first, from the top; climbing back asks nothing of it again.
    assert _asked(fake, since) == [
        f"tree:{P1}", f"tree:{ids['A']}", f"list:{ids['a2']}", f"list:{ids['B']}",
        f"list:{ids['C']}"]


@pytest.mark.parametrize("bound", [3, 4, 5, 6, 7, 11])
def test_every_comment_of_a_nested_body_is_read_once_whatever_the_bound(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, bound: int
) -> None:
    _nest(fake, daemon)
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", bound)

    assert _texts_of(_read_in_turns(daemon)) == ["A", "a1", "a2", "B", "C"]


def test_a_body_past_the_bounds_of_a_live_read_is_read_whole_in_turns(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(body_read, "TREE_BLOCKS_MAX", 2)
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 10)
    tops = [block("bulleted_list_item", f"p{n}", children=[block("paragraph", f"c{n}")])
            for n in range(30)]
    _body(fake, P1, tops)
    for n, top in enumerate(tops):
        fake._create_comment({"parent": {"block_id": top["children"][0]["id"]}, "rich_text": [
            {"type": "text", "text": {"content": f"on c{n}"}}]})
    since = len(fake.requests)

    answers = _read_in_turns(daemon)

    assert _texts_of(answers) == [f"on c{n}" for n in range(30)]
    # Whole once: the page's list, the page, its children, then of each of the 30
    # its list, its children and the child's list; a turn after the first asks
    # again for no more than the two levels it stands in.
    asked = _asked(fake, since)
    assert len(asked) <= 93 + 2 * (len(answers) - 1), len(asked)
    assert asked.count(f"block:{P1}") == 1


def test_going_on_past_the_first_hundred_blocks_asks_from_their_page_of_the_listing(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 100)
    blocks = [block("paragraph", f"p{n}") for n in range(230)]
    _body(fake, P1, blocks)
    fake._create_comment({"parent": {"block_id": blocks[220]["id"]}, "rich_text": [
        {"type": "text", "text": {"content": "far down"}}]})
    since = len(fake.requests)

    answers = _read_in_turns(daemon)

    assert _texts_of(answers) == ["far down"]
    # 230 lists, 3 pages of children, the page and its list, and one page of
    # children asked again by each of the two turns after the first.
    assert len(answers) == 3 and len(_asked(fake, since)) == 237


def _forged(next_id: str, change) -> str:
    """`next_id` with what it carries changed by `change`, as a caller could."""
    held = json.loads(base64.urlsafe_b64decode(next_id + "=" * (-len(next_id) % 4)))
    change(held)
    return base64.urlsafe_b64encode(json.dumps(held).encode()).decode().rstrip("=")


def _next_inside_a_subtree(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, dict], str]:
    """`_nest` read as far as a1: `next` stands two levels deep."""
    named = _nest(fake, daemon)
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 6)
    first = daemon.call(op="list_comments", page_id=P1)
    assert [c["text"] for c in first["comments"]] == ["A", "a1"], first
    return named, first["next"]


def test_a_next_from_inside_a_subtree_is_not_taken_for_another_page(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, next_id = _next_inside_a_subtree(daemon, fake, monkeypatch)
    since = len(fake.requests)

    answer = daemon.call(op="list_comments", page_id=P2, after=next_id)

    assert answer["code"] == "invalid_value" and "without after" in answer["error"], answer
    assert fake.requests[since:] == []


@pytest.mark.parametrize("forged", ["../../users/me", "x", 7, None])
def test_a_next_with_no_id_above_where_it_stands_is_refused_and_nothing_is_asked(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    forged: object,
) -> None:
    _, next_id = _next_inside_a_subtree(daemon, fake, monkeypatch)
    since = len(fake.requests)

    def change(held: list) -> None:
        held[2][0][1] = forged

    answer = daemon.call(op="list_comments", page_id=P1, after=_forged(next_id, change))

    assert answer["code"] == "invalid_value" and "without after" in answer["error"], answer
    assert fake.requests[since:] == []


def test_a_next_nested_too_deep_to_read_is_refused_and_nothing_is_asked(
    daemon: Daemon, fake: FakeNotion
) -> None:
    since = len(fake.requests)
    deep = base64.urlsafe_b64encode(b"[" * 200_000 + b"]" * 200_000).decode()

    answer = daemon.call(op="list_comments", page_id=P1, after=deep)

    assert answer["code"] == "invalid_value" and "without after" in answer["error"], answer
    assert fake.requests[since:] == []


def test_a_subtree_taken_out_of_the_page_is_not_gone_on_in(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    named, next_id = _next_inside_a_subtree(daemon, fake, monkeypatch)
    _body(fake, P1, [named["B"], named["C"]])
    # Too few to climb back: only the path asked first can tell the subtree is gone.
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 2)
    since = len(fake.requests)

    answer = daemon.call(op="list_comments", page_id=P1, after=next_id)

    assert answer["code"] == "invalid_value" and "without after" in answer["error"], answer
    assert "comments" not in answer
    assert _asked(fake, since) == [f"tree:{P1}"]


def test_a_block_moved_to_the_next_page_of_the_listing_is_gone_on_from(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocks = [block("paragraph", f"p{n}") for n in range(90)]
    _body(fake, P1, blocks)
    for n in (10, 80):
        fake._create_comment({"parent": {"block_id": blocks[n]["id"]}, "rich_text": [
            {"type": "text", "text": {"content": f"on p{n}"}}]})
    monkeypatch.setattr(body_read, "CALL_GETS_MAX", 53)
    first = daemon.call(op="list_comments", page_id=P1)
    assert [c["text"] for c in first["comments"]] == ["on p10"], first
    # Where the walk stands, the 51st block, is now the 111th: on the second page.
    _body(fake, P1, [*(block("paragraph", f"new {n}") for n in range(60)), *blocks])

    second = daemon.call(op="list_comments", page_id=P1, after=first["next"])

    assert second["ok"] is True, second
    assert [c["text"] for c in second["comments"]] == ["on p80"]
    assert "next" not in second


def test_a_copy_of_a_synced_block_is_not_looked_in(
    daemon: Daemon, fake: FakeNotion
) -> None:
    copy = {**other("synced_block", {"synced_from": {"block_id": "x"}}), "has_children": True}
    _body(fake, P1, [copy])
    fake.put_children(copy["id"], [block("paragraph", "of the original")])
    since = len(fake.requests)

    answer = daemon.call(op="list_comments", page_id=P1)

    assert answer["ok"] is True, answer
    asked = _asked(fake, since)
    assert f"tree:{P1}" in asked and f"tree:{copy['id']}" not in asked


# -- what an anchor is matched against: what the caller can see of a block -----------


def _table(fake: FakeNotion, *rows: tuple[str, str]) -> list[dict]:
    """A body of one table, each row two cells; returns the rows."""
    table = {**other("table", {"table_width": 2, "has_column_header": False,
                               "has_row_header": False}), "has_children": True}
    made = [other("table_row", {"cells": [[text(a)], [text(b)]]}) for a, b in rows]
    _body(fake, P1, [block("paragraph", "before the table"), table])
    fake.put_children(table["id"], made)
    return made


def test_an_anchor_finds_the_row_of_a_table_by_the_text_of_a_cell(
    daemon: Daemon, fake: FakeNotion
) -> None:
    rows = _table(fake, ("north", "cold"), ("south", "warm"))

    answer = _comment(daemon, "x", anchor="warm")

    assert answer["ok"] is True and answer["block_id"] == rows[1]["id"], answer
    (made,) = fake.comments()
    assert made["parent"] == {"type": "block_id", "block_id": rows[1]["id"]}


def test_an_anchor_in_cells_of_two_rows_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _table(fake, ("north", "same words"), ("south", "same words"))

    answer = _comment(daemon, "x", anchor="same words")

    assert answer["code"] == "invalid_value" and "matches 2 blocks" in answer["error"], answer
    assert fake.comments() == []


@pytest.mark.parametrize("kind", ["image", "code"])
def test_an_anchor_finds_a_block_by_its_caption(
    daemon: Daemon, fake: FakeNotion, kind: str
) -> None:
    if kind == "image":
        captioned = other("image", {"type": "external", "external": {"url": "https://example.com/a.png"},
                                    "caption": [text("a map of the coast")]})
    else:
        captioned = block("code", "print(1)", language="python", caption=[text("a map of the coast")])
    _body(fake, P1, [block("paragraph", "an opening"), captioned])

    answer = _comment(daemon, "x", anchor="map of the coast")

    assert answer["ok"] is True and answer["block_id"] == captioned["id"], answer


@pytest.mark.parametrize(("kind", "fields", "anchor"), [
    ("heading_2", {}, "## Weekly plan"),
    ("bulleted_list_item", {}, "- Weekly plan"),
    ("numbered_list_item", {}, "1. Weekly plan"),
    ("to_do", {"checked": False}, "- [ ] Weekly plan"),
    ("to_do", {"checked": True}, "- [x] Weekly"),
    ("quote", {}, "> Weekly plan"),
])
def test_an_anchor_copied_from_read_body_with_its_markdown_prefix_is_found(
    daemon: Daemon, fake: FakeNotion, kind: str, fields: dict, anchor: str
) -> None:
    target = block(kind, "Weekly plan", **fields)
    _body(fake, P1, [block("paragraph", "Weekly plan review"), target])

    answer = _comment(daemon, "x", anchor=anchor)

    assert answer["ok"] is True and answer["block_id"] == target["id"], answer


def test_a_prefix_is_not_taken_off_the_anchor(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """`## Weekly plan` names the heading, not a paragraph whose text is `Weekly plan`."""
    _body(fake, P1, [block("paragraph", "Weekly plan")])

    answer = _comment(daemon, "x", anchor="## Weekly plan")

    assert answer["code"] == "invalid_value" and "matches 0 blocks" in answer["error"], answer


def test_a_comment_found_in_another_form_of_its_text_is_as_asked(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST")
    lost = _comment(daemon, "Cafe\u0301 note", idempotency_key="note-form")
    age(daemon, lost["write_id"], 61)
    others = _others_comment(fake, "Caf\u00e9 note ")

    again = _comment(daemon, "Cafe\u0301 note", idempotency_key="note-form")

    assert again["ok"] is True and again["comment_id"] == others["id"], again
    assert "not_as_asked" not in again, again


@pytest.mark.parametrize("said", [
    *(f"wo{sign}rd" for sign in CUT), "word \x07", "\x07 word", "word \u200b", "a **\u2028** b",
], ids=ascii)
def test_a_lost_comment_with_a_character_notion_leaves_out_is_as_asked(
    daemon: Daemon, fake: FakeNotion, said: str
) -> None:
    fake.fail("/v1/comments$", 502, 1, method="POST", applied=True)
    lost = _comment(daemon, said, idempotency_key="note-cut")
    assert lost["code"] == "outcome_unknown", lost

    again = _comment(daemon, said, idempotency_key="note-cut")

    assert again["ok"] is True and again["created"] is False, again
    assert "not_as_asked" not in again, again
    assert _comment_posts(fake) == 1


@pytest.mark.parametrize("left", ["no write", "a lost one", "one done"])
def test_a_dry_run_of_a_comment_says_what_of_it_notion_leaves_out(
    daemon: Daemon, fake: FakeNotion, left: str
) -> None:
    if left != "no write":
        if left == "a lost one":
            fake.fail("/v1/comments$", 502, 1, method="POST")
        _comment(daemon, "wo\u200brd", idempotency_key="note-cut")

    shown = _comment(daemon, "wo\u200brd", idempotency_key="note-cut", dry_run=True)

    assert shown["ok"] is True, shown
    assert shown["warning"].endswith("text line 1: U+200B: not kept, for Notion leaves such a "
                                     "character out of a text"), shown
