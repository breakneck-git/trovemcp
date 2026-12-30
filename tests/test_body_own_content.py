"""The writes of a body other than `delete_blocks` that could move a sub-page
(`child_page`) or a database (`child_database`) to the trash: `replace_body`,
`apply_template_destructive` and the `revert` of an `append_body`. Profile `editor` holds `write` on `example_db`,
`wide` `delete` too, `full` every level.
Notion is the fake on 127.0.0.1; every id and text is invented.
"""

from __future__ import annotations

import pytest
from daemon import DS_MAIN, P1, Daemon, page_id
from fake_notion import FakeNotion
from test_body import block
from test_delete_blocks_own_content import FULL, _own
from test_read_body import _put


@pytest.mark.parametrize("kind", ["child_page", "child_database"])
def test_replace_body_over_a_sub_page_or_database_sends_nothing(
    daemon: Daemon, fake: FakeNotion, kind: str
) -> None:
    _put(fake, P1, [block("paragraph", "p0"), _own(kind)])
    version = daemon.read_ok()["body_version"]
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="replace_body", page_id=P1, profile="editor", markdown="new",
                         expected_body_version=version)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert daemon.sent() == []


@pytest.mark.parametrize("kind", ["child_page", "child_database"])
def test_a_template_in_place_of_a_body_with_a_sub_page_or_database_sends_nothing(
    daemon: Daemon, fake: FakeNotion, kind: str
) -> None:
    """Nor does it, or a replace, ask for a sweep of the pages: were either let through, the
    pages under what it erased would be answered as live (`write_journal._CARRY_PAGES`)."""
    _put(fake, P1, [block("paragraph", "p0"), _own(kind)])
    fake.put_templates(DS_MAIN, [{"id": page_id(90), "name": "Example", "is_default": True}])
    version = daemon.read_ok()["body_version"]
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="apply_template_destructive", page_id=P1, profile="wide",
                         template="default", expected_body_version=version)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "a sub-page, a database" in answer["error"], answer
    assert daemon.sent() == []


def test_a_revert_of_an_append_whose_block_now_holds_a_sub_page_sends_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A list item the append made, a sub-page put under it afterwards: the
    item's trash would take the sub-page with it."""
    appended = daemon.call(op="append_body", profile="editor", page_id=P1, markdown="- item",
                           expected_body_version=daemon.read_ok()["body_version"])
    assert appended["ok"] is True, appended
    (item,) = [b for b in fake._children[P1]]
    fake.put_children(item["id"], [_own("child_page")])
    item["has_children"] = True
    daemon.mark = len(fake.requests)

    answer = daemon.call(op="revert", profile="editor", write_id=appended["write_id"])

    assert answer["ok"] is False, answer
    assert daemon.sent() == []


def _edited_before_the_read(daemon: Daemon, fake: FakeNotion, kind: str) -> tuple[int, str]:
    """An append of a list item, and a person who puts a sub-page or a database
    under it before the body after is read. The append's row and the item."""
    daemon.profiles_path.write_text(FULL)
    _put(fake, P1, [block("paragraph", "p0")])
    version = daemon.read_ok()["body_version"]
    made: list[str] = []

    def edit() -> None:
        item = fake._children[P1][-1]
        made.append(item["id"])
        fake.put_children(item["id"], [_own(kind)])
        item["has_children"] = True

    # The body before takes the first listing, the body after the second.
    fake.fail(rf"^/v1/blocks/{P1}/children", 429, 1, method="GET", after=1,
              code="rate_limited", retry_after="1", then=edit)
    appended = daemon.call(op="append_body", profile="editor", page_id=P1, markdown="- item",
                           expected_body_version=version)
    assert appended["ok"] is True, appended
    assert appended["body_version"] is None
    daemon.mark = len(fake.requests)
    (item_id,) = made
    return appended["write_id"], item_id


def _appended_while_edited(daemon: Daemon, fake: FakeNotion, kind: str) -> tuple[int, str]:
    """`_edited_before_the_read`, its row as a version of Trove before this one left
    it: at the version of the body read after, what was put under the item in it."""
    write_id, item_id = _edited_before_the_read(daemon, fake, kind)
    daemon.conn.execute("UPDATE writes SET version_after = ? WHERE id = ?",
                        (daemon.read_ok()["body_version"], write_id))
    daemon.conn.commit()
    daemon.mark = len(fake.requests)
    return write_id, item_id


@pytest.mark.parametrize("profile", ["editor", "wide", "full"])
@pytest.mark.parametrize("kind", ["child_page", "child_database"])
def test_a_revert_of_an_append_edited_before_its_body_was_read_sends_nothing(
    daemon: Daemon, fake: FakeNotion, kind: str, profile: str
) -> None:
    """Whatever the profile holds: the version the append left is not known."""
    write_id, _item_id = _edited_before_the_read(daemon, fake, kind)

    answer = daemon.call(op="revert", profile=profile, write_id=write_id)

    assert answer["ok"] is False and answer["code"] == "version_conflict", answer
    assert daemon.sent() == []


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(("kind", "profile", "said"), [
    ("child_page", "editor", "holds a page: to send it to the trash takes level delete"),
    ("child_database", "editor", "holds a database: to send it to the trash takes level admin"),
    ("child_database", "wide", "holds a database: to send it to the trash takes level admin"),
])
def test_a_revert_of_an_append_takes_the_level_of_what_is_in_its_blocks(
    daemon: Daemon, fake: FakeNotion, kind: str, profile: str, said: str, dry_run: bool
) -> None:
    write_id, item_id = _appended_while_edited(daemon, fake, kind)

    answer = daemon.call(op="revert", profile=profile, write_id=write_id, dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "forbidden", answer
    assert f"block {item_id} {said}" in answer["error"], answer
    assert daemon.sent() == []
    row = daemon.writes()[-1]
    assert (row["op"], row["state"], row["reason"]) == ("revert", "refused", "forbidden")


@pytest.mark.parametrize(("kind", "profile"), [("child_page", "wide"), ("child_database", "full")])
def test_a_revert_of_an_append_by_a_profile_with_the_level_trashes_its_blocks(
    daemon: Daemon, fake: FakeNotion, kind: str, profile: str
) -> None:
    write_id, item_id = _appended_while_edited(daemon, fake, kind)

    answer = daemon.call(op="revert", profile=profile, write_id=write_id)

    assert answer["ok"] is True, answer
    assert daemon.sent() == [("DELETE", f"/v1/blocks/{item_id}")]


def test_the_level_of_the_revert_of_an_append_takes_no_request_more(
    daemon: Daemon, fake: FakeNotion
) -> None:
    write_id, item_id = _appended_while_edited(daemon, fake, "child_page")

    answer = daemon.call(op="revert", profile="wide", write_id=write_id)

    assert answer["ok"] is True, answer
    # Its place, its body (the page as a block, its children, the item's), the page once more,
    # the trash.
    assert daemon.since_mark() == [
        ("GET", f"/v1/pages/{P1}"), ("GET", f"/v1/blocks/{P1}"),
        *(("GET", f"/v1/blocks/{b}/children?page_size=100") for b in (P1, item_id)),
        ("GET", f"/v1/pages/{P1}"), ("DELETE", f"/v1/blocks/{item_id}")]
