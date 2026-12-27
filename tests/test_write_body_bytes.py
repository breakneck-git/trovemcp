"""A request to Notion holds so many bytes, counted as they are sent: a body longer than
that goes in more requests, comes back by `revert`, and a block no request holds is refused
before anything is written. `FakeNotion.__exit__` holds every test to the limit.

Every id and text is invented.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import pytest
from daemon import P1, Daemon
from fake_notion import TROVE_BYTES_LIMIT, FakeNotion
from test_body import block
from test_read_body import _put
from test_write_create import create

from trove import body, write_protocol
from trove.api_limits import wire
from trove.sync import body_write
from trove.write_access import ask
from trove.write_base import Refused

ZHE, IDEOGRAPH = "\u0436", "\u5b57"
# One paragraph as long as `rich_text` lets it be, 600 KB in UTF-8.
HUGE = IDEOGRAPH * 200_000


def _paragraphs(many: int, signs: int) -> str:
    return "\n\n".join([ZHE * signs] * many) + "\n"


def _write(d: Daemon, op: str, markdown: str, **extra: object) -> dict:
    version = d.read_ok()["body_version"]
    d.mark = len(d.fake.requests)
    return d.call(op=op, profile="editor", page_id=P1, markdown=markdown,
                  expected_body_version=version, **extra)


def _refused_unsent(d: Daemon, answer: dict, code: str = "body_too_large") -> str:
    assert (answer["ok"], answer.get("code")) == (False, code), str(answer)[:600]
    assert d.sent() == []
    assert d.writes()[-1]["state"] == "refused"
    return answer["error"]


# -- longer than one request ---------------------------------------------------------


@pytest.mark.parametrize("signs", [900, 3000])
def test_a_long_text_is_appended_and_read_back(
    daemon: Daemon, fake: FakeNotion, signs: int
) -> None:
    """100 paragraphs, one request by their count: of 900 letters they are 551 KB with each
    escaped, of 3000 past the limit in UTF-8 too."""
    markdown = _paragraphs(100, signs)

    answer = _write(daemon, "append_body", markdown)

    assert answer["ok"] is True, answer
    now = daemon.read_ok()
    assert (now["markdown"], now["body_version"]) == (markdown, answer["body_version"])
    assert len(fake.appends()) == (1 if signs == 900 else 2)


@pytest.mark.parametrize("texts", [[900], [2000, 1000]], ids=["900", "3000"])
def test_a_long_body_replaced_by_a_word_comes_back(
    daemon: Daemon, fake: FakeNotion, texts: list[int]
) -> None:
    _put(fake, P1, [block("paragraph", *(ZHE * signs for signs in texts)) for _ in range(100)])
    before = daemon.read_ok()
    replaced = _write(daemon, "replace_body", "new")
    assert replaced["ok"] is True, replaced

    answer = daemon.revert(replaced["write_id"])

    assert answer["ok"] is True, answer
    now = daemon.read_ok()
    assert (now["markdown"], now["body_version"]) == (before["markdown"], before["body_version"])


def test_a_revert_an_earlier_version_was_refused_goes_through(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The version before sent the body in one request, which Notion refused with 413: its row
    is `failed`, nothing of the body written, and the text is only in `before` of the write."""
    _put(fake, P1, [block("paragraph", ZHE * 900) for _ in range(100)])
    before = daemon.read_ok()["body_version"]
    replaced = _write(daemon, "replace_body", "new")
    fake.fail(r"/children$", 413, times=1, method="PATCH", raw=json.dumps({
        "object": "error", "status": 413, "code": 413,
        "message": "Request body too large."}).encode())
    refused = daemon.revert(replaced["write_id"])
    assert refused["code"] == "notion_error" and "HTTP 413" in refused["error"], refused
    row = daemon.writes()[-1]
    kept = json.loads(row["after_json"])
    assert (row["state"], kept["copied"], kept["written"], kept["of"]) == ("failed", False, 0, 100)

    answer = daemon.revert(replaced["write_id"])

    assert answer["ok"] is True, answer
    assert daemon.read_ok()["body_version"] == before
    assert len(fake.block_ids(P1)) == 100


def test_blocks_around_one_that_begins_a_request_stay_in_order(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Small, one with more under it than a request holds, small."""
    big = "- big\n\n" + "\n\n".join([f"  {ZHE * 3000}"] * 100)
    markdown = f"first\n\n{big}\n\nlast\n"

    answer = _write(daemon, "append_body", markdown)

    assert answer["ok"] is True, answer
    now = daemon.read_ok()
    assert (now["markdown"], now["body_version"]) == (markdown, answer["body_version"])


def test_an_item_of_many_long_children_takes_as_few_requests_as_hold_them() -> None:
    text = ZHE * 1900
    tree = body.parse("- top\n" + "".join(
        f"  - mid {i}\n    - {text}\n    - {text}\n" for i in range(90)))

    assert body_write.appends(tree)[:2] == (3, 0)


# -- a block no request holds ----------------------------------------------------------


@pytest.mark.parametrize("op", ["append_body", "replace_body"])
@pytest.mark.parametrize(("markdown", "number"), [
    (HUGE, 1), (f"a\n\n- b\n\n  - c\n\n    {HUGE}", 4),
], ids=["alone", "nested"])
def test_a_block_no_request_holds_is_refused_before_anything_is_written(
    daemon: Daemon, fake: FakeNotion, op: str, markdown: str, number: int
) -> None:
    _put(fake, P1, [block("paragraph", "kept")])

    error = _refused_unsent(daemon, _write(daemon, op, markdown))

    assert f"block {number} (" in error and str(TROVE_BYTES_LIMIT) in error, error
    size = re.search(r"is (\d+) bytes", error)
    assert size is not None and int(size[1]) > 600_000, error
    assert daemon.read_ok()["markdown"] == "kept\n"


def test_a_block_within_the_last_bytes_of_a_request_is_refused_by_the_number_it_passes(
    daemon: Daemon
) -> None:
    """The keys around the blocks take some of a request: a block of a little less than
    500 KB is refused too, and the refusal names the bytes a block may be."""
    markdown = IDEOGRAPH * 165_300

    error = _refused_unsent(daemon, _write(daemon, "append_body", markdown))

    size = re.search(r"is (\d+) bytes", error)
    most = re.search(r"at most (\d+) for a block", error)
    assert size is not None and most is not None, error
    assert int(most[1]) < int(size[1]) < TROVE_BYTES_LIMIT, error


def test_an_append_with_such_a_block_says_whether_a_piece_of_it_goes(daemon: Daemon) -> None:
    some = _refused_unsent(daemon, _write(daemon, "append_body", f"small\n\n{HUGE}"))
    none = _refused_unsent(daemon, _write(daemon, "append_body", HUGE))

    assert some.endswith("append less in one call, a smaller piece of it still fits"), some
    assert "append_body refuses even the smallest piece of this markdown" in none, none


@pytest.mark.parametrize(("markdown", "number"), [
    (f"a\n\n{HUGE}", 2), (f"a\n\n- b\n\n  - c\n\n    {HUGE}", 4),
], ids=["top", "nested"])
def test_a_page_with_such_a_block_is_not_made(
    daemon: Daemon, fake: FakeNotion, markdown: str, number: int
) -> None:
    answer = create(daemon, properties={"Name": "No"}, body=markdown)

    assert answer["code"] == "body_too_large", answer
    assert f"block {number} (" in answer["error"], answer
    assert fake.posts() == []


def test_a_block_is_not_updated_to_such_a_text(daemon: Daemon, fake: FakeNotion) -> None:
    old = block("paragraph", "old")
    _put(fake, P1, [old])

    error = _refused_unsent(daemon, _write(daemon, "update_block", HUGE, block_id=old["id"]))

    assert old["id"] in error and str(TROVE_BYTES_LIMIT) in error, error


def _before_it_was_refused(monkeypatch: pytest.MonkeyPatch, d: Daemon, op: str,
                           **extra: object) -> dict:
    """A write over a block of more than a request holds, as an earlier version made it."""
    with monkeypatch.context() as earlier:
        earlier.setattr(body, "_fits", lambda kind, lines, payload: True)
        return _write(d, op, "new", **extra)


def test_the_revert_of_a_replace_of_such_a_block_says_where_its_text_is(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(fake, P1, [block("paragraph", *[IDEOGRAPH * 2000] * 100)])
    replaced = _before_it_was_refused(monkeypatch, daemon, "replace_body")
    assert replaced["ok"] is True, replaced
    daemon.mark = len(fake.requests)

    error = _refused_unsent(daemon, daemon.revert(replaced["write_id"]))

    assert "block 1 (" in error, error
    assert f"the body before is in 'before' of write {replaced['write_id']}" in error, error
    assert daemon.read_ok()["markdown"] == "new\n"


def test_the_revert_of_an_update_of_such_a_block_says_where_its_text_is(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = block("paragraph", *[IDEOGRAPH * 2000] * 100)
    _put(fake, P1, [old])
    updated = _before_it_was_refused(monkeypatch, daemon, "update_block", block_id=old["id"])
    assert updated["ok"] is True, updated
    daemon.mark = len(fake.requests)

    error = _refused_unsent(daemon, daemon.revert(updated["write_id"]))

    assert f"the text before is in 'before' of write {updated['write_id']}" in error, error


def _of_bytes(kind: str, size: int, **payload: Any) -> dict:
    """A block of a person's that takes `size` bytes of the request that writes it back,
    the comma after it too. That request is spelled out here, `payload` and all, and not
    asked of `body`, which would leave a key out of both."""
    stem = IDEOGRAPH * 164_900
    texts = [{"type": "text", "text": {"content": stem[at:at + 2000]}}
             for at in range(0, len(stem), 2000)]
    written = {"object": "block", "type": kind, kind: {"rich_text": texts, **payload}}
    more = size - len(wire(written)) - len(", ")
    assert 0 <= more <= 1100, more  # in the last object of text of the stem
    return block(kind, stem + "x" * more, **payload)


@pytest.mark.parametrize(("kind", "payload"), [
    ("paragraph", {}), ("heading_2", {"is_toggleable": False}), ("to_do", {"checked": False}),
    ("to_do", {"checked": True}), ("code", {"language": "visual basic", "caption": []}),
], ids=["paragraph", "heading", "to-do", "done", "code"])
def test_a_block_is_lossless_up_to_the_last_byte_its_revert_writes(
    daemon: Daemon, fake: FakeNotion, kind: str, payload: dict
) -> None:
    """The tick of a to-do and the language of code take of the request too."""
    most = TROVE_BYTES_LIMIT - body.AROUND_BYTES
    _put(fake, P1, [_of_bytes(kind, most + 1, **payload)])
    assert daemon.read_ok()["lossless"] is False

    _put(fake, P1, [_of_bytes(kind, most, **payload)])
    before = daemon.read_ok()
    assert before["lossless"] is True
    replaced = _write(daemon, "replace_body", "new")
    back = daemon.revert(replaced["write_id"])

    assert back["ok"] is True, str(back)[:600]
    assert daemon.read_ok()["body_version"] == before["body_version"]


# -- one request that is not cut -------------------------------------------------------


def test_a_page_is_made_with_the_body_one_request_holds(daemon: Daemon, fake: FakeNotion) -> None:
    """What is counted is what is sent: 100 paragraphs of 2400 letters are 496 KB, and were
    1.4 MB with each letter escaped."""
    made = create(daemon, properties={"Name": "Yes"}, body=_paragraphs(100, 2400))
    assert made["ok"] is True, made
    posts = len(fake.posts())

    answer = create(daemon, properties={"Name": "No"}, body=_paragraphs(100, 2600))

    assert answer["code"] == "invalid_value", answer
    assert re.search(r"\b53\d{4} bytes", answer["error"]), answer
    assert str(TROVE_BYTES_LIMIT) in answer["error"], answer
    assert len(fake.posts()) == posts


def _to_the_byte(daemon: Daemon, stem: str, size: int) -> str:
    """The markdown of `stem` and as many letters after it as make the request of the page
    `size` bytes."""
    def taken(blocks: list[dict]) -> int:
        return len(wire({"children": blocks}))

    assert create(daemon, properties={"Name": "Edge"}, body="a")["ok"] is True
    small = daemon.fake.posts()[-1]
    room = size - (len(wire(small)) - taken(small["children"]))
    markdown = stem + "x" * (room - taken(body.parse(stem)))
    # The letters added go in the last object of text of the stem.
    assert taken(body.parse(markdown)) == room
    return markdown


@pytest.mark.parametrize("stem", [
    pytest.param(_paragraphs(99, 2400) + "\n" + ZHE * 4050, id="many"),
    pytest.param(IDEOGRAPH * 165_100, id="one")])
def test_a_page_is_made_with_a_body_up_to_the_last_byte_of_the_request(
    daemon: Daemon, fake: FakeNotion, stem: str
) -> None:
    whole = _to_the_byte(daemon, stem, TROVE_BYTES_LIMIT)
    daemon.mark = len(fake.requests)

    past = create(daemon, properties={"Name": "Edge"}, body=whole + "x")

    assert past["code"] == "invalid_value", str(past)[:600]
    assert f" is {TROVE_BYTES_LIMIT + 1} bytes; " in past["error"], past
    assert daemon.sent() == []
    made = create(daemon, properties={"Name": "Edge"}, body=whole)
    assert made["ok"] is True, str(made)[:600]


@pytest.mark.parametrize(("stem", "code"), [
    pytest.param(_paragraphs(99, 2400) + "\n" + ZHE * 4050, "invalid_value", id="many"),
    pytest.param(IDEOGRAPH * 165_100, "body_too_large", id="one")])
def test_a_body_longer_than_the_request_is_refused_by_a_number_past_the_limit(
    daemon: Daemon, stem: str, code: str
) -> None:
    for more in (2_000, 6_000):
        answer = create(daemon, properties={"Name": "No"},
                        body=_to_the_byte(daemon, stem, TROVE_BYTES_LIMIT) + "x" * more)
        assert answer["code"] == code, str(answer)[:600]
        said = re.search(r" is (\d+) bytes; ", answer["error"])
        assert said is not None and int(said[1]) > TROVE_BYTES_LIMIT, answer


def test_fields_longer_than_one_request_are_refused(daemon: Daemon) -> None:
    properties = {"Notes": ZHE * 200_000, "Name": ZHE * 200_000}

    error = _refused_unsent(daemon, daemon.call(
        profile="editor", page_id=P1, expected_version=daemon.version(P1),
        properties=properties), "invalid_value")

    assert re.search(r"\b8\d{5} bytes", error) and str(TROVE_BYTES_LIMIT) in error, error


def test_the_revert_of_fields_longer_than_one_request_says_where_their_text_is(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """Written one at a time, they go back in one request."""
    def write(properties: dict[str, str]) -> dict:
        answer = daemon.call(op="update_page", profile="editor", page_id=P1,
                             expected_version=daemon.version(P1), properties=properties)
        assert answer["ok"] is True, str(answer)[:600]
        return answer

    write({"Name": ZHE * 200_000})
    write({"Notes": ZHE * 200_000})
    updated = write({"Name": "new", "Notes": "new"})
    daemon.mark = len(fake.requests)

    error = _refused_unsent(daemon, daemon.revert(updated["write_id"]), "invalid_value")

    assert str(TROVE_BYTES_LIMIT) in error, error
    assert f"the text before is in 'before' of write {updated['write_id']}" in error, error


# -- half of a character ---------------------------------------------------------------


@pytest.mark.parametrize("request_of", [
    lambda d: {"op": "append_body", "page_id": P1, "markdown": "a \ud83d b",
               "expected_body_version": d.read_ok()["body_version"]},
    lambda d: {"op": "update_page", "page_id": P1, "properties": {"Notes": "a \ud83d b"},
               "expected_version": d.version(P1)},
    lambda d: {"op": "create_page", "parent": {"collection": "example_db"},
               "properties": {"Name": "a \ud83d b"}},
    lambda d: {"op": "add_comment", "page_id": P1, "text": "a \ud83d b"},
    lambda d: {"op": "create_page", "parent": {"collection": "example_db"},
               "properties": {"Name": "n"}, "idempotency_key": "a \ud83d b"},
], ids=["append_body", "update_page", "create_page", "add_comment", "key"])
def test_half_of_a_character_is_refused_by_the_daemon(
    daemon: Daemon, request_of: Callable[[Daemon], dict]
) -> None:
    request = request_of(daemon)
    daemon.mark = len(daemon.fake.requests)

    answer = daemon.call(profile="editor", **request)

    assert (answer["ok"], answer["code"]) == (False, "invalid_value"), answer
    assert "half of a character" in answer["error"] and '": "a \'' in answer["error"], answer
    assert daemon.since_mark() == [] and daemon.writes() == []


def test_half_of_a_character_is_refused_by_the_server(daemon: Daemon) -> None:
    with pytest.raises(Refused) as refused:
        ask(daemon.socket_path, {"op": "append_body", "markdown": "a \ud83d b"},
            reading=False, op="append_body")

    assert refused.value.code == "invalid_value"
    assert "half of a character" in refused.value.message


# -- what a long request takes ---------------------------------------------------------


# 100 text objects, bold and plain in turn: 990 such blocks go in 13 or 14 requests, 12 of
# them long.
_LINE = "".join(f"**{c}**{c}" for c in "abcdefghij" * 5)


@pytest.mark.parametrize(("markdown", "says"), [
    ("\n\n".join([_LINE] * 990), "append less in one call, a smaller piece of it still fits"),
    ("- top\n" + "".join(f"  - {_LINE}\n" for _ in range(990)),
     "append_body refuses even the smallest piece of this markdown"),
], ids=["blocks", "one block"])
def test_an_append_that_only_its_long_requests_take_past_a_call_is_refused(
    daemon: Daemon, fake: FakeNotion, markdown: str, says: str
) -> None:
    """To a body of 2500 blocks. At the price of short requests the first would be written,
    and the second be told that a piece of it fits."""
    _put(fake, P1, [block("paragraph", "x") for _ in range(2500)])

    # Weighed for seconds, and on a busy machine for longer than another call is waited for.
    error = _refused_unsent(daemon, _write(daemon, "append_body", markdown, within_s=120))

    assert says in error, error


@pytest.mark.parametrize(("letters", "long"), [(100, 0), (200, 1)])
def test_a_request_of_more_than_100_kb_is_reckoned_a_long_one(letters: int, long: int) -> None:
    """100 paragraphs, one request by their count: of 89 KB and of 129 KB."""
    blocks = [block("paragraph", ZHE * letters) for _ in range(100)]
    sent = body.next_request(blocks, blocks).bytes
    assert round(sent, -3) == (129_000 if long else 89_000)

    assert body_write.appends(blocks) == body_write.Appends(patches=1, finds=0, long=long)


def test_a_revert_of_more_long_requests_than_a_call_has_time_for_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """22 paragraphs of 256 KB, one to a request. At the price of a short request they fit in
    a call; at what a long one was seen to take, up to 4.9 s, they do not."""
    assert 22 * write_protocol.PATCH_COST_S < write_protocol.CALL_SECONDS_MAX - 40
    _put(fake, P1, [block("paragraph", *[ZHE * 2000] * 64) for _ in range(22)])
    replaced = _write(daemon, "replace_body", "new")
    assert replaced["ok"] is True, replaced
    daemon.mark = len(fake.requests)

    error = _refused_unsent(daemon, daemon.revert(replaced["write_id"]))

    assert f"the body before is in 'before' of write {replaced['write_id']}" in error, error
