"""A write to a page in the trash, or one that puts something under it: refused alike before
and after the sync marked the page gone (`pages.gone_at`), by every tool that takes the page
from `Places.stored`. Every id, name and text is invented.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from daemon import MAIN, P1, P2, Daemon
from fake_notion import FakeNotion
from test_attach_file import PDF, Sender, _described
from test_body import block
from test_read_body import _put
from test_write_create import age
from test_write_files import HOSTED
from test_write_outside import CHILD, ROOT, STRAY, outside_daemon  # noqa: F401 - a fixture

from trove import db, sources, write_protocol
from trove.sync import outside, passes

Ask = Callable[[Daemon, str, list[dict]], dict[str, Any]]


def _body(**asked: Any) -> Ask:
    return lambda d, pid, blocks: {
        "expected_body_version": d.read_ok(pid)["body_version"],
        **{key: value(blocks) if callable(value) else value for key, value in asked.items()}}


def _first(blocks: list[dict]) -> str:
    return str(blocks[0]["id"])


def _values(d: Daemon, pid: str, _blocks: list[dict]) -> dict:
    return {"expected_version": d.version(pid),
            "properties": {"title": "New"} if pid == CHILD else {"Amount": 5}}


def _lost(d: Daemon, pid: str, _blocks: list[dict]) -> dict:
    """A file Notion hosts taken off the page: no revert puts it back."""
    return {"expected_version": d.version(pid), "properties": {"Files": []}}


def _file(_d: Daemon, _pid: str, _blocks: list[dict]) -> dict:
    return {key: value for key, value in _described().items()
            if key not in ("op", "profile", "page_id", "dry_run")}


def _asks(**asked: Any) -> Ask:
    return lambda _d, _pid, _blocks: asked


# By what each is called here: the tool, and what it is asked beside the page.
WRITES: dict[str, tuple[str, Ask]] = {
    "update_page": ("update_page", _values),
    "update_page_destructive": ("update_page_destructive", _lost),
    "add_comment": ("add_comment", _asks(text="note")),
    "apply_template": ("apply_template", _asks(template="default")),
    "move_page": ("move_page", _asks(parent={"collection": "other_db"})),
    "attach_file": ("attach_file", _file),
}
# These read the body first, and that read names what to restore: the page or one above it.
OF_THE_BODY: dict[str, tuple[str, Ask]] = {
    "append_body": ("append_body", _body(markdown="new")),
    "replace_body": ("replace_body", _body(markdown="new")),
    "update_block": ("update_block", _body(markdown="new", block_id=_first)),
    "delete_blocks": ("delete_blocks", _body(block_ids=lambda blocks: [_first(blocks)])),
    "add_comment on a block": ("add_comment", _asks(text="note", anchor="p0")),
    "apply_template_destructive": ("apply_template_destructive", _body(template="default")),
}
# What puts something under the page.
UNDER: dict[str, Callable[[str], dict]] = {
    "create_page": lambda pid: {"parent": {"page_id": pid}, "properties": {"title": "New"}},
    "move_page": lambda pid: {"page_id": P2, "parent": {"page_id": pid}},
    "create_database": lambda pid: {"parent": {"page_id": pid}, "title": "New",
                                    "properties": {"Name": {"title": {}}}},
}
MARKED = pytest.mark.parametrize("marked", [False, True], ids=["before the sync", "marked"])
DRY = pytest.mark.parametrize("dry_run", [False, True], ids=["sent", "dry_run"])


@pytest.fixture(name="d")
def writing(daemon: Daemon, tmp_path: Path) -> Daemon:
    folder = tmp_path / "files"
    folder.mkdir()
    daemon.profiles_path.write_text(f"""
[profiles.all]
admin = ["*"]
upload_from = ["{folder}"]

[profiles.above]
admin = ["page:{ROOT}"]

[profiles.beside]
admin = ["other_db", "page:{STRAY}"]
upload_from = ["{folder}"]
""")
    return daemon


def _pass(d: Daemon) -> None:
    """A whole pass over the rows, and one over the pages outside databases."""
    pages = sources.named(d.conn, d.settings, db.PAGES)
    assert pages is not None
    passes.full_pass(d.conn, d.client, d.settings, MAIN, db.utc_now())
    outside.outside_pass(d.conn, d.client, d.settings, pages, db.utc_now())


def _asked(d: Daemon, fake: FakeNotion, what: tuple[str, Ask], pid: str) -> dict:
    """The request of the write, by the page as it is before it goes to the trash."""
    blocks = [block("paragraph", "p0"), block("paragraph", "p1")]
    _put(fake, pid, blocks)
    fake.page(P1)["properties"]["Files"]["files"] = [HOSTED]
    passes.full_pass(d.conn, d.client, d.settings, MAIN, db.utc_now())
    op, ask = what
    return {"op": op, "page_id": pid, **ask(d, pid, blocks)}


def _to_trash(d: Daemon, fake: FakeNotion, pid: str, *, marked: bool) -> None:
    fake.trash(pid)
    if marked:
        _pass(d)
    assert (d.row(pid)["gone_at"] is not None) is marked
    d.mark = len(fake.requests)


def _refused(d: Daemon, answer: dict, code: str) -> str:
    """The text of a refusal by `code` that wrote nothing."""
    assert answer.get("code") == code, answer
    assert [m for m, _p in d.since_mark() if m != "GET"] == []
    assert d.writes()[-1]["reason"] == code
    return str(answer["error"]).removeprefix(f"{code}: ")


def _says(pid: str) -> str:
    return (f"page {pid} is in the trash: restore it first, or the page or the database above "
            "it that it went there with")


@DRY
@MARKED
@pytest.mark.parametrize("what", WRITES)
def test_a_write_to_a_row_in_the_trash_says_so(
    d: Daemon, fake: FakeNotion, what: str, marked: bool, dry_run: bool
) -> None:
    asked = _asked(d, fake, WRITES[what], P1)
    _to_trash(d, fake, P1, marked=marked)

    answer = d.call(profile="all", **{**asked, "dry_run": dry_run})

    assert _refused(d, answer, "invalid_value") == _says(P1)


@DRY
@MARKED
@pytest.mark.parametrize("what", ["update_page", "add_comment", "move_page", "attach_file"])
def test_a_write_to_a_page_outside_databases_in_the_trash_says_so(
    d: Daemon, fake: FakeNotion, what: str, marked: bool, dry_run: bool
) -> None:
    asked = _asked(d, fake, WRITES[what], CHILD)
    _to_trash(d, fake, CHILD, marked=marked)

    answer = d.call(profile="all", **{**asked, "dry_run": dry_run})

    assert _refused(d, answer, "invalid_value") == _says(CHILD)


@DRY
@MARKED
@pytest.mark.parametrize("what", OF_THE_BODY)
def test_a_write_of_a_body_in_the_trash_names_what_to_restore(
    d: Daemon, fake: FakeNotion, what: str, marked: bool, dry_run: bool
) -> None:
    asked = _asked(d, fake, OF_THE_BODY[what], P1)
    _to_trash(d, fake, P1, marked=marked)

    said = _refused(d, d.call(profile="all", dry_run=dry_run, **asked), "body_not_kept")

    assert said.startswith(f"{P1}, the page or one above it, is in the trash")
    assert f"restore {P1} from the trash" in said


@DRY
@MARKED
@pytest.mark.parametrize("pid", [P1, CHILD], ids=["a row", "outside databases"])
@pytest.mark.parametrize("op", UNDER)
def test_nothing_is_put_under_a_page_in_the_trash(
    d: Daemon, fake: FakeNotion, op: str, pid: str, marked: bool, dry_run: bool
) -> None:
    _to_trash(d, fake, pid, marked=marked)

    answer = d.call(op=op, profile="all", dry_run=dry_run, **UNDER[op](pid))

    assert _refused(d, answer, "invalid_value") == _says(pid)


@DRY
@MARKED
@pytest.mark.parametrize("op", ["create_page", "create_database"])
def test_nothing_is_put_under_it_by_a_profile_that_holds_a_page_above_it(
    d: Daemon, fake: FakeNotion, op: str, marked: bool, dry_run: bool
) -> None:
    """Its rights are found by the pages above, each read: the page is not read for them again."""
    _to_trash(d, fake, CHILD, marked=marked)

    answer = d.call(op=op, profile="above", dry_run=dry_run, **UNDER[op](CHILD))

    assert _refused(d, answer, "invalid_value") == _says(CHILD)


KEYED: dict[str, Any] = {"op": "add_comment", "profile": "all", "page_id": P1, "text": "note",
                         "idempotency_key": "note-1"}


@MARKED
@pytest.mark.parametrize("lost", [False, True], ids=["answered", "answer lost"])
def test_a_comment_made_before_the_page_went_there_is_answered_to_its_key(
    d: Daemon, fake: FakeNotion, lost: bool, marked: bool
) -> None:
    if lost:
        fake.fail("^/v1/comments$", 503, times=1, method="POST", applied=True)
    first = d.call(**KEYED)
    assert first["ok"] is not lost, first
    age(d, first["write_id"], 61)
    _to_trash(d, fake, P1, marked=marked)

    shown, again = d.call(**KEYED, dry_run=True), d.call(**KEYED)

    assert shown["ok"] is True and ("warning" in shown) is lost, shown
    assert again["ok"] is True and again["created"] is False, again
    assert [c["id"] for c in fake.comments()] == [again["comment_id"]]


@MARKED
def test_a_dry_run_says_that_a_comment_not_found_by_its_key_is_refused(
    d: Daemon, fake: FakeNotion, marked: bool
) -> None:
    fake.fail("^/v1/comments$", 503, times=1, method="POST")
    first = d.call(**KEYED)
    assert first["code"] == "outcome_unknown", first
    age(d, first["write_id"], 61)
    _to_trash(d, fake, P1, marked=marked)

    shown, again = d.call(**KEYED, dry_run=True), d.call(**KEYED)

    assert shown["ok"] is True and "notion_request" not in shown, shown
    assert f"only when there is none is refused: invalid_value: {_says(P1)}" in shown["warning"]
    assert again["code"] == "invalid_value" and _says(P1) in again["error"], again
    assert fake.comments() == []


def _sends(d: Daemon, **changed: Any) -> dict[str, Any]:
    """The answer to an attach_file sent as the server sends it, with its bytes if asked for."""
    one = Sender(d, profile="all", **changed)
    answer = one.heard()
    if answer == write_protocol.GO:
        one.send(PDF)
        answer = one.heard()
    one.leave()
    return answer


@MARKED
@pytest.mark.parametrize("lost", [False, True], ids=["answered", "answer lost"])
def test_a_file_put_there_before_the_page_went_to_the_trash_is_answered_alike(
    d: Daemon, fake: FakeNotion, lost: bool, marked: bool
) -> None:
    """To the call and to its dry run: both look for it first, and it is not put there again."""
    if lost:
        fake.fail("/children$", 503, times=1, method="PATCH", applied=True)
        fake.fail("/file_uploads/[^/]+$", 503, times=99, method="GET")
    first = _sends(d)
    fake.clear_failures()
    assert first["ok"] is not lost, first
    _to_trash(d, fake, P1, marked=marked)

    shown, again = _sends(d, dry_run=True), _sends(d)

    assert shown["ok"] is again["ok"], (shown, again)
    assert shown.get("code") == again.get("code") != "invalid_value", (shown, again)
    assert shown.get("block_id") == again.get("block_id"), (shown, again)
    assert d.sent() == []


@MARKED
@pytest.mark.parametrize("pid", [P1, CHILD], ids=["a row", "outside databases"])
@pytest.mark.parametrize("what", [*WRITES, *OF_THE_BODY])
def test_a_profile_without_the_page_is_told_nothing_of_the_trash(
    d: Daemon, fake: FakeNotion, what: str, pid: str, marked: bool
) -> None:
    asked = _asked(d, fake, {**WRITES, **OF_THE_BODY}[what], pid)
    _to_trash(d, fake, pid, marked=marked)

    said = _refused(d, d.call(profile="beside", **asked), "forbidden")

    assert "trash" not in said, said


@MARKED
@pytest.mark.parametrize("pid", [P1, CHILD], ids=["a row", "outside databases"])
@pytest.mark.parametrize("op", ["create_page", "create_database"])
def test_a_profile_without_the_page_above_is_told_nothing_of_the_trash(
    d: Daemon, fake: FakeNotion, op: str, pid: str, marked: bool
) -> None:
    _to_trash(d, fake, pid, marked=marked)

    said = _refused(d, d.call(op=op, profile="beside", **UNDER[op](pid)), "forbidden")

    assert "trash" not in said, said


@pytest.mark.parametrize("what", [*WRITES, *OF_THE_BODY])
def test_a_write_goes_through_once_the_page_is_restored(
    d: Daemon, fake: FakeNotion, what: str
) -> None:
    asked = _asked(d, fake, {**WRITES, **OF_THE_BODY}[what], P1)
    _to_trash(d, fake, P1, marked=True)
    assert d.call(op="restore_page", profile="all", page_id=P1)["ok"] is True

    answer = d.call(profile="all", **{**asked, "dry_run": what == "attach_file"})

    assert answer["ok"] is True, answer


def test_a_page_someone_took_out_of_the_trash_is_written_before_the_sync_sees_it(
    d: Daemon, fake: FakeNotion
) -> None:
    asked = _asked(d, fake, WRITES["update_page"], P1)
    _to_trash(d, fake, P1, marked=True)
    fake.restore(P1)

    answer = d.call(profile="all", **asked)

    assert answer["ok"] is True, answer
    assert d.row(P1)["gone_at"] is None and d.props(P1)["eamt"]["number"] == 5
