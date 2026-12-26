"""The characters Notion leaves out of a text with no word (a line separator, a vertical
tab, a zero-width space): what is read back lacks them, and a write whose answer was lost
is still told by its text. The body read after a write is in `test_body_after_write`, a
comment in `test_comments`.
Notion is the fake on 127.0.0.1; every id and text is invented."""

from __future__ import annotations

import pytest
from daemon import DS_MAIN, Daemon
from fake_notion import FakeNotion
from support import NOTION_VERSION
from test_body_after_write import CUT
from test_write_create import create, daemon  # noqa: F401

from trove.notion import NotionClient
from trove.write_base import kept_text

PLACES = ["wo{}rd", "word {}", "{} word", "{}word"]


def test_the_fake_leaves_out_what_notion_does_and_keeps_the_rest(fake: FakeNotion) -> None:
    client = NotionClient("secret-xyz", version=NOTION_VERSION, base_url=fake.base_url)
    said = "\t".join(["a", *CUT, "\x7f", "\x85", "b"])
    made = client.create_page({
        "parent": {"data_source_id": DS_MAIN},
        "properties": {"Name": {"title": [{"type": "text", "text": {"content": said}}]}},
    })

    (kept,) = fake.page(made["id"])["properties"]["Name"]["title"]
    assert kept["plain_text"] == "a" + "\t" * (len(CUT) + 1) + "\x7f\t\x85\tb"
    assert kept_text(said) == kept["plain_text"]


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
