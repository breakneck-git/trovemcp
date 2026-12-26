"""The characters Notion leaves out of a text, an address, an email or a phone number with
no word (a line separator, a vertical tab, a zero-width space): what is read back lacks
them, and a write whose answer was lost is still told by its text. The body read after a write is in `test_body_after_write`, a
comment in `test_comments`.
Notion is the fake on 127.0.0.1; every id and text is invented."""

from __future__ import annotations

import pytest
from daemon import DS_MAIN, Daemon
from fake_notion import FakeNotion
from support import NOTION_VERSION
from test_body_after_write import CUT
from test_check_on_read import add_field
from test_write_create import create, daemon  # noqa: F401

from trove import body
from trove.notion import NotionClient
from trove.write_base import kept_text, left_out

LEAVES_OUT = "not kept, for Notion leaves such a character out of a text"
PLACES = ["wo{}rd", "word {}", "{} word", "{}word"]
# Every one, as sent to live Notion and read back: the record `kept_text` is held to, which
# the fake goes by.
ALL = [chr(n) for n in (*range(9), *range(0x0b, 0x20), 0x200b, 0x2028, 0x2029, 0xe0001,
                        *range(0xe0020, 0xe0080))]
# A flag written with tags, which Notion keeps whole: that of England.
FLAG = "\U0001f3f4" + "".join(chr(0xe0000 + ord(c)) for c in "gbeng") + "\U000e007f"
# Those it keeps, of the same kinds.
HELD = ["\t", "\n", "\x7f", "\x80", "\x85", "\x9f", "\xad", "\u200c", "\u200d", "\u200e",
        "\u202a", "\u202f", "\u2060", "\u2064", "\u206f", "\ufe0f", "\ufeff", "\ufff9", "\uffff",
        FLAG]


def test_the_fake_leaves_out_what_notion_does_and_keeps_the_rest(fake: FakeNotion) -> None:
    client = NotionClient("secret-xyz", version=NOTION_VERSION, base_url=fake.base_url)
    said = "|".join(["a", *ALL, *HELD, "b"])
    made = client.create_page({
        "parent": {"data_source_id": DS_MAIN},
        "properties": {"Name": {"title": [{"type": "text", "text": {"content": said}}]}},
    })

    (kept,) = fake.page(made["id"])["properties"]["Name"]["title"]
    assert kept["plain_text"] == "a" + "|" * (len(ALL) + 1) + "|".join([*HELD, "b"])
    assert kept_text(said) == kept["plain_text"]


@pytest.mark.parametrize(("said", "kept", "codes"), [
    (f"a{FLAG}b", f"a{FLAG}b", ""),
    (FLAG * 2, FLAG * 2, ""),
    (f"\U000e0067{FLAG}\U000e0067\u200b", FLAG, "U+200B, U+E0067"),
    # Not a flag: no tag in it, no end, or no black flag.
    ("\U0001f3f4\U000e007f", "\U0001f3f4", "U+E007F"),
    (FLAG[:-1], FLAG[0], "U+E0062, U+E0065, U+E0067, U+E006E"),
    (FLAG[1:], "", "U+E0062, U+E0065, U+E0067, U+E006E, U+E007F"),
], ids=["a flag", "two flags", "tags beside a flag", "no tags", "no end", "no flag before"])
def test_a_tag_character_is_left_out_only_outside_a_flag(
    said: str, kept: str, codes: str
) -> None:
    assert kept_text(said) == kept
    assert left_out("Notes", said) == ([f"Notes: {codes}: {LEAVES_OUT}"] if codes else [])


# A flag the most signs of one text object end in the middle of, and two of them.
AT_THE_CUT = {"a flag": "x" * 1995 + FLAG + "y" * 10, "two flags": "x" * 1990 + FLAG * 2}


def _as_read(block: dict, *, whole: bool) -> dict:
    """The block as Notion would give it back, its text in the pieces it was sent in or in
    one: which of the two live Notion does was not asked."""
    rich = block[block["type"]]["rich_text"]
    if whole:
        said = "".join(one["text"]["content"] for one in rich)
        rich = [{**rich[0], "text": {**rich[0]["text"], "content": said}}]
    return {**block, "id": "b-1", block["type"]: {**block[block["type"]], "rich_text": rich}}


@pytest.mark.parametrize("whole", [True, False], ids=["in one piece", "in the same pieces"])
@pytest.mark.parametrize("form", ["{}", "**{}**", "[{}](https://example.org/a)", "- {}\n  - under"])
@pytest.mark.parametrize("said", AT_THE_CUT.values(), ids=AT_THE_CUT)
def test_a_flag_two_text_objects_divide_is_read_back_as_sent(
    said: str, form: str, whole: bool
) -> None:
    (sent,) = body.parse(form.format(said))
    kind = sent["type"]
    assert len(sent[kind]["rich_text"]) == 2

    read = _as_read(sent, whole=whole)

    assert body.alike([sent], [read]) and body.holds(read, sent)
    # The text alone is the same in any pieces; its marks, its link and a sign of it are not.
    for other in ({"annotations": {"code": True}},
                  {"text": {"content": "y", "link": {"url": "https://example.org/b"}}},
                  {"text": {"content": "z"}}):
        last = {**read[kind]["rich_text"][-1], **other}
        edited = {**read, kind: {**read[kind],
                                 "rich_text": [*read[kind]["rich_text"][:-1], last]}}
        assert not body.alike([sent], [edited])


def test_a_flag_at_a_change_of_marks_keeps_them() -> None:
    (sent,) = body.parse(f"a{FLAG[:3]}**{FLAG[3:]}b**")
    plain = _as_read(sent, whole=True)

    assert body.alike([sent], [_as_read(sent, whole=False)])
    assert not body.alike([sent], [plain])


@pytest.mark.parametrize("op", ["create_page", "update_page"])
def test_a_flag_is_as_sent_and_nothing_is_said_of_it(
    daemon: Daemon, fake: FakeNotion, op: str  # noqa: F811
) -> None:
    asked = {"Name": f"Mine {FLAG}", "Notes": f"a{FLAG}b"}
    if op == "create_page":
        fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
        answer = create(daemon, "keeper", properties=asked, body=f"a{FLAG}b",
                        idempotency_key="k-flag")
    else:
        page = create(daemon, properties={"Name": "Mine"})["id"]
        fake.fail(f"/v1/pages/{page}$", 503, times=1, method="PATCH", applied=True)
        answer = daemon.call(op=op, profile="editor", page_id=page,
                             expected_version=daemon.version(page), properties=asked)

    assert answer["ok"] is True, answer
    assert "warning" not in answer and "not_as_asked" not in answer, answer
    assert answer["page"]["Notes"] == f"a{FLAG}b"


@pytest.mark.parametrize("sign", CUT, ids=ascii)
@pytest.mark.parametrize("place", PLACES)
def test_a_page_made_by_a_lost_create_is_as_asked(
    daemon: Daemon, fake: FakeNotion, sign: str, place: str  # noqa: F811
) -> None:
    said = place.format(sign)
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)

    answer = create(daemon, "keeper", properties={"Name": said, "Notes": said}, body=said,
                    idempotency_key="k-cut")

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    assert len(fake.posts()) == 1
    reverted = daemon.call(op="revert", profile="keeper", write_id=answer["write_id"])
    assert reverted["ok"] is True, reverted


@pytest.mark.parametrize("sign", ["\u200b", "\x07"], ids=ascii)
def test_a_page_whose_text_ends_in_an_object_of_such_a_sign_alone_is_as_asked(
    daemon: Daemon, fake: FakeNotion, sign: str  # noqa: F811
) -> None:
    """The 2001st sign goes in a text object of its own, which comes back empty; the space
    before it is then the last of the text."""
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)

    answer = create(daemon, "keeper", idempotency_key="k-cut",
                    properties={"Name": "Mine", "Notes": "x" * 1999 + " " + sign})

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    assert len(fake.posts()) == 1


@pytest.mark.parametrize("sign", CUT, ids=ascii)
def test_an_update_of_a_text_whose_answer_was_lost_is_done(
    daemon: Daemon, fake: FakeNotion, sign: str  # noqa: F811
) -> None:
    made = create(daemon, properties={"Name": "Mine"})
    fake.fail(f"/v1/pages/{made['id']}$", 503, times=1, method="PATCH", applied=True)

    answer = daemon.call(op="update_page", profile="editor", page_id=made["id"],
                         expected_version=daemon.version(made["id"]),
                         properties={"Notes": f"wo{sign}rd"})

    assert answer["ok"] is True, answer
    # A lone U+000D is sent as a line break, which is kept.
    assert answer.get("warning") == (None if sign == "\r" else (
        f"Notes: U+{ord(sign):04X}: not kept, for Notion leaves such a character out of a text"))
    assert len([r for r in fake.requests if r[0] == "PATCH"]) == 1


FILE = {"name": "pl\u200ban.pdf", "url": "https://files.example.org/plan.pdf"}


@pytest.mark.parametrize("dry_run", [False, True], ids=["done", "dry run"])
@pytest.mark.parametrize("op", ["create_page", "update_page"])
def test_a_character_left_out_of_the_name_of_a_link_in_a_files_property_is_said(
    daemon: Daemon, op: str, dry_run: bool  # noqa: F811
) -> None:
    properties = {"Files": [{**FILE, "name": "a.pdf"}, FILE]}
    if op == "create_page":
        answer = create(daemon, properties={"Name": "Mine", **properties}, dry_run=dry_run)
    else:
        page = create(daemon, properties={"Name": "Mine"})["id"]
        answer = daemon.call(op=op, profile="editor", page_id=page, dry_run=dry_run,
                             expected_version=daemon.version(page), properties=properties)

    assert answer["ok"] is True, answer
    assert answer["warning"] == ("Files: U+200B: not kept, for Notion leaves such a character "
                                 "out of a text")


@pytest.mark.parametrize("sign", ["\u200b", "\x07", "\u2028", "\u2029"], ids=ascii)
def test_a_link_written_under_a_name_with_such_a_sign_whose_answer_was_lost_is_done(
    daemon: Daemon, fake: FakeNotion, sign: str  # noqa: F811
) -> None:
    page = create(daemon, properties={"Name": "Mine"})["id"]
    fake.fail(f"/v1/pages/{page}$", 503, times=1, method="PATCH", applied=True)

    answer = daemon.call(op="update_page", profile="editor", page_id=page,
                         expected_version=daemon.version(page),
                         properties={"Files": [{**FILE, "name": f"pl{sign}an.pdf"}]})

    assert answer["ok"] is True, answer
    assert answer["warning"] == f"Files: U+{ord(sign):04X}: {LEAVES_OUT}"
    assert [one["name"] for one in answer["page"]["Files"]] == ["plan.pdf"]
    assert len([r for r in fake.requests if r[0] == "PATCH"]) == 1


# A property of each kind that is one line, not a text of runs.
LINES = {"url": "https://example.org/a{}b", "email": "a{}b@example.org",
         "phone_number": "+1 555{} 0100"}


@pytest.mark.parametrize("sign", ["\u200b", "\x07", "\u2029"], ids=ascii)
@pytest.mark.parametrize("op", ["create_page", "update_page"])
@pytest.mark.parametrize("kind", LINES)
def test_a_line_written_whose_answer_was_lost_is_done_and_says_what_is_left_out(
    daemon: Daemon, fake: FakeNotion, kind: str, op: str, sign: str  # noqa: F811
) -> None:
    add_field(fake, "Term", kind=kind)
    said = LINES[kind].format(sign)
    if op == "create_page":
        fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)
        answer = create(daemon, properties={"Name": "Mine", "Term": said},
                        idempotency_key="k-line")
    else:
        page = create(daemon, properties={"Name": "Mine"})["id"]
        fake.fail(f"/v1/pages/{page}$", 503, times=1, method="PATCH", applied=True)
        answer = daemon.call(op=op, profile="editor", page_id=page,
                             expected_version=daemon.version(page), properties={"Term": said})

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    assert answer["page"]["Term"] == LINES[kind].format("")
    assert answer["warning"] == f"Term: U+{ord(sign):04X}: {LEAVES_OUT}"
    assert len(fake.posts()) == 1
    assert len([r for r in fake.requests if r[0] == "PATCH"]) == (op == "update_page")


@pytest.mark.parametrize("kind", LINES)
def test_a_line_that_did_not_land_is_sent_again(
    daemon: Daemon, fake: FakeNotion, kind: str  # noqa: F811
) -> None:
    add_field(fake, "Term", kind=kind)
    page = create(daemon, properties={"Name": "Mine"})["id"]
    fake.fail(f"/v1/pages/{page}$", 503, times=1, method="PATCH", applied=False)

    answer = daemon.call(op="update_page", profile="editor", page_id=page,
                         expected_version=daemon.version(page),
                         properties={"Term": LINES[kind].format("\u200b")})

    assert answer["ok"] is True, answer
    assert answer["page"]["Term"] == LINES[kind].format("")
    assert len([r for r in fake.requests if r[0] == "PATCH"]) == 2
