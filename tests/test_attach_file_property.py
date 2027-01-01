"""A file of the user's disk put into a files property: `attach_file` with `property`.

Notion takes such a property as a whole list, so a write of one file sends back all that
are there. Those of other people are what these tests hold on to. The calls go as in
`test_attach_file`: by the tools of a real server, or by the socket of the daemon. The fake
Notion signs the link of a file anew in every answer and keeps its path (probe T10), and
takes a file back with its link, never by its name alone (T2). Every id, name and value is
invented.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from daemon import DS_OTHER, NOW, P1, PROFILES, Daemon, page_id, text
from fake_notion import FILES_HOST, FakeNotion, _invalid
from support import link_hash
from test_attach_file import (  # noqa: F401 - fixtures
    PDF,
    TAKEN_OR_FOLDER,
    _attach,
    _attach_to,
    _described,
    _uploads,
    folder,
    sender,
)
from test_attach_file_repeat import _again, _kept
from test_server_write import _payload, _refusal
from test_write_two_turns import _reached, _until, held  # noqa: F401 - a fixture

from trove import db, sources, write_protocol
from trove.sync import outside

FIELD = "Files"
LINK: dict[str, Any] = {"name": "Plan", "type": "external",
                        "external": {"url": "https://files.example.test/plan.png"}}
TO_PAGE = f"/pages/{P1}$"


def _by_hand(name: str = "notes.pdf", n: int = 1) -> dict[str, Any]:
    """A file a person put into the property in Notion."""
    path = f"/00000000-0000-4000-9000-000000000001/00000000-0000-4000-9100-{n:012d}/{name}"
    return {"name": name, "type": "file", "file": {"url": FILES_HOST + path,
                                                   "expiry_time": None}}


def _files(fake: FakeNotion) -> list[dict[str, Any]]:
    """What the property of the page holds, for a test to look at or to change."""
    return fake.page(P1)["properties"][FIELD]["files"]


def _names(fake: FakeNotion) -> list[str]:
    return [one["name"] for one in _files(fake)]


def _put(daemon: Daemon, sender: Any, data: bytes = PDF,  # noqa: F811
         **changed: Any) -> tuple[dict[str, Any], bool]:
    """The file sent to the property, the answer, and whether its bytes were asked for. The
    requests of the calls before are counted no more."""
    daemon.mark = len(daemon.fake.requests)
    one = sender(**{"property": FIELD, "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(), **changed})
    answer = one.heard()
    if answer != write_protocol.GO:
        return answer, False
    one.send(data)
    return one.heard(), True


def _patched(daemon: Daemon) -> int:
    """How many times the page was written to since the mark."""
    return sum(m == "PATCH" and "/pages/" in p for m, p in daemon.sent())


@pytest.fixture(autouse=True)
def _links_of_the_last_read(fake: FakeNotion) -> None:
    """A list made of an older read is refused: a link lives an hour, and what a person did
    since is not in it."""
    fake.last_links_only = True


# -- the file goes last, and all that was there stays --------------------------------------


def test_the_file_goes_last_and_those_of_the_property_stay(
    daemon: Daemon, fake: FakeNotion, folder: Path  # noqa: F811
) -> None:
    mine = [_by_hand(), dict(LINK)]
    _files(fake).extend(mine)

    answer = _payload(_attach(daemon, folder / "q3.pdf", property=FIELD))

    *before, new = _files(fake)
    assert before == mine and new["name"] == "q3.pdf"
    [row] = daemon.writes()
    kept = _kept(row)
    assert answer == {"ok": True, "write_id": row["id"], "created": True, "property": FIELD,
                      "version": daemon.version(P1), "db_fresh": True}
    assert (row["op"], row["state"], row["target_id"], row["collection"]) == (
        "attach_file", "done", P1, "example_db")
    assert kept == {"name": "q3.pdf", "size": len(PDF), "property": "efil",
                    "upload_id": kept["upload_id"], "path_hash": link_hash(new)}
    assert fake.upload(kept["upload_id"])["data"] == PDF
    assert [m for m, _ in daemon.sent()] == ["POST", "POST", "PATCH"]
    assert fake.block_ids(P1) == []
    # Each of them is sent once: Notion takes a file it hosts out where it is listed again,
    # and the property would not show it.
    ((_, body),) = fake.patches()
    assert [one["name"] for one in body["properties"]["efil"]["files"]] == [
        "notes.pdf", "Plan", "q3.pdf"]
    # The database gives it at once, as after an update_page.
    assert [f["name"] for f in daemon.props(P1)["efil"]["files"]] == _names(fake)


def test_a_file_of_the_same_name_stays_beside_it(
    daemon: Daemon, fake: FakeNotion, folder: Path  # noqa: F811
) -> None:
    """The report of every week, under the same name."""
    first = _payload(_attach(daemon, folder / "q3.pdf", property=FIELD))
    [old] = _files(fake)
    (folder / "q3.pdf").write_bytes(PDF + b"of the week after\n")

    second = _payload(_attach(daemon, folder / "q3.pdf", property=FIELD))

    assert second["created"] is True and second["write_id"] != first["write_id"]
    assert _names(fake) == ["q3.pdf", "q3.pdf"] and _files(fake)[0] == old


def test_a_property_is_named_by_its_id_too(daemon: Daemon, fake: FakeNotion,
                                           sender: Any) -> None:  # noqa: F811
    answer, _ = _put(daemon, sender, property="efil")

    assert answer["property"] == FIELD and _names(fake) == ["q3.pdf"]


def test_the_place_is_part_of_what_a_repeat_is_known_by(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """The hash of a file put in a body is that of every version before: its rows are found."""
    body, _ = _again(daemon, sender)
    field, asked = _put(daemon, sender)

    assert (field["created"], asked) == (True, True) and fake.block_ids(P1) == [body["block_id"]]
    one, other = daemon.writes()
    assert one["request_hash"] == hashlib.sha256(json.dumps(
        {"name": "q3.pdf", "op": "attach_file", "page_id": P1, "place": "body",
         "sha256": hashlib.sha256(PDF).hexdigest()},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert other["request_hash"] != one["request_hash"]


def test_without_a_property_the_daemon_is_asked_as_before(
    daemon: Daemon, folder: Path  # noqa: F811
) -> None:
    _said, (line, _after) = _attach_to(daemon, folder)

    assert "property" not in json.loads(line)


def test_a_dry_run_says_beside_what_the_file_would_lie(
    daemon: Daemon, fake: FakeNotion, folder: Path  # noqa: F811
) -> None:
    _files(fake).extend([_by_hand(), dict(LINK)])

    answer = _payload(_attach(daemon, folder / "q3.pdf", property=FIELD, dry_run=True))

    [row] = daemon.writes()
    assert answer == {"ok": True, "dry_run": True, "write_id": row["id"], "page_id": P1,
                      "name": "q3.pdf", "size": len(PDF), "property": FIELD,
                      "beside": ["notes.pdf", "Plan"], "created": True}
    assert row["state"] == "dry_run" and daemon.sent() == []


# -- what is refused before a byte is asked for ---------------------------------------------


@pytest.mark.parametrize(("name", "code", "said"), [
    ("No such", "unknown_property", "no property 'No such'"),
    ("Amount", "invalid_value", "of type number"), ("Name", "invalid_value", "of type title"),
    ("", "invalid_value", "must be the name"), (7, "invalid_value", "must be the name"),
])
def test_a_property_that_holds_no_files_is_refused_before_the_bytes(
    daemon: Daemon, sender: Any, name: Any, code: str, said: str  # noqa: F811
) -> None:
    answer, asked = _put(daemon, sender, property=name)

    assert (answer["code"], asked) == (code, False), answer
    assert said in answer["error"] and daemon.sent() == []


def test_a_page_outside_databases_has_no_property_to_put_it_in(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    loose = page_id(50)
    fake.put_loose_page({"id": loose, "last_edited_time": NOW, "properties": {"title": {
        "id": "title", "type": "title", "title": text("Loose")}}},
        {"type": "workspace", "workspace": True})
    pages = sources.named(daemon.conn, daemon.settings, db.PAGES)
    assert pages is not None
    outside.outside_pass(daemon.conn, daemon.client, daemon.settings, pages, NOW)
    daemon.profiles_path.write_text(
        f'[profiles.sender]\nwrite = ["page:{loose}"]\nupload_from = ["/srv/reports"]\n')

    answer, asked = _put(daemon, sender, page_id=loose)

    assert (answer["code"], asked) == ("invalid_value", False), answer
    assert "outside databases" in answer["error"] and daemon.sent() == []


def test_a_profile_without_the_right_is_told_nothing_of_the_properties(
    daemon: Daemon, folder: Path, sender: Any  # noqa: F811
) -> None:
    daemon.profiles_path.write_text(
        PROFILES + f'[profiles.sender]\nwrite = ["other_db"]\nupload_from = ["{folder}"]\n')

    answer, asked = _put(daemon, sender, property="No such")

    assert (answer["code"], asked) == ("forbidden", False), answer
    assert "property" not in answer["error"]


@pytest.mark.parametrize(("start", "more"), [("", 96), ("\u0444", 95), ("\U0001f600", 94)],
                         ids=["ASCII", "Cyrillic", "emoji"])
def test_a_name_of_a_hundred_characters_is_the_longest_a_property_takes(
    daemon: Daemon, fake: FakeNotion, sender: Any, start: str, more: int  # noqa: F811
) -> None:
    """Notion counts an emoji as two (probe T13): 98 other characters go with one, not 99."""
    longest = start + "q" * more + ".pdf"
    assert _put(daemon, sender, name=longest)[0]["created"] is True
    assert _names(fake) == [longest]

    over = longest.replace("q", "qq", 1)
    for dry_run in (True, False):
        answer, asked = _put(daemon, sender, name=over, dry_run=dry_run)
        assert (answer["ok"], answer["code"], asked) == (False, "invalid_value", False), answer
        assert "101 characters" in answer["error"] and "at most 100" in answer["error"]
        assert "an emoji counted as two" in answer["error"]
        assert over not in answer["error"] and daemon.since_mark() == []
    assert _names(fake) == [longest]
    # The body takes it.
    assert _again(daemon, sender, name=over)[0]["created"] is True


def test_a_full_property_is_refused_before_the_bytes(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _files(fake).extend(_by_hand(f"{n}.pdf", n) for n in range(100))

    answer, asked = _put(daemon, sender)

    assert (answer["code"], asked) == ("invalid_value", False), answer
    assert "100" in answer["error"] and daemon.sent() == []
    assert _put(daemon, sender, dry_run=True)[0]["code"] == "invalid_value"


# -- what a person does while the file is on its way ----------------------------------------


def _while_uploading(daemon: Daemon, sender: Any, held: Any,  # noqa: F811
                     happens: Callable[[], object], **changed: Any) -> dict[str, Any]:
    """The answer to the file sent to the property, `happens` once its bytes went."""
    release = held("/send$")
    with ThreadPoolExecutor(1) as pool:
        call = pool.submit(_put, daemon, sender, **changed)
        _until(lambda: _reached(daemon, "POST", "/send"), "the file on its way to Notion")
        happens()
        release.set()
        return call.result(30)[0]


def _adds(fake: FakeNotion) -> None:
    _files(fake).append(_by_hand("added.pdf", 2))


def _removes(fake: FakeNotion) -> None:
    _files(fake).pop(0)


@pytest.mark.parametrize(("happens", "left"), [
    (_adds, ["notes.pdf", "Plan", "added.pdf", "q3.pdf"]), (_removes, ["Plan", "q3.pdf"])])
@pytest.mark.parametrize("when", ["the upload", "the pause after a 429"])
def test_what_a_person_did_meanwhile_stays_done(
    daemon: Daemon, fake: FakeNotion, sender: Any, held: Any,  # noqa: F811
    happens: Callable[[FakeNotion], None], left: list[str], when: str
) -> None:
    _files(fake).extend([_by_hand(), dict(LINK)])
    if when == "the upload":
        answer = _while_uploading(daemon, sender, held, lambda: happens(fake))
    else:
        fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH",
                  then=lambda: happens(fake))
        answer, _ = _put(daemon, sender)

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    assert _names(fake) == left


def _fills(fake: FakeNotion) -> None:
    _files(fake).extend(_by_hand(f"{n}.pdf", n) for n in range(100))


def _loses_the_property(fake: FakeNotion) -> None:
    del fake.page(P1)["properties"][FIELD]


def _leaves_the_profile(fake: FakeNotion) -> None:
    fake.page(P1)["parent"] = {"type": "data_source_id", "data_source_id": DS_OTHER}


@pytest.mark.parametrize(("happens", "code"), [
    (_fills, "invalid_value"), (_loses_the_property, "invalid_value"),
    (_leaves_the_profile, "forbidden")])
@pytest.mark.parametrize("when", ["the upload", "the pause after a 429"])
def test_a_page_that_takes_the_file_no_more_is_not_written(
    daemon: Daemon, fake: FakeNotion, sender: Any, held: Any,  # noqa: F811
    happens: Callable[[FakeNotion], None], code: str, when: str
) -> None:
    if when == "the upload":
        answer = _while_uploading(daemon, sender, held, lambda: happens(fake))
        assert _patched(daemon) == 0
    else:
        fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH",
                  then=lambda: happens(fake))
        answer, _ = _put(daemon, sender)
        assert _patched(daemon) == 1

    assert answer["code"] == code, answer
    assert "nothing was put on the page" in answer["error"]
    assert daemon.writes()[-1]["state"] in ("refused", "failed")
    assert "q3.pdf" not in [f["name"] for p in fake.page(P1)["properties"].values()
                            for f in p.get("files") or []]


@pytest.mark.parametrize("when", ["the upload", "the pause after a 429"])
@pytest.mark.parametrize(("take", "code", "why"), TAKEN_OR_FOLDER)
def test_a_right_taken_back_while_the_file_is_on_its_way_stops_it(
    daemon: Daemon, fake: FakeNotion, folder: Path, sender: Any, held: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch, take: Callable[..., None], code: str, why: str, when: str
) -> None:
    with monkeypatch.context() as patch:
        def taken() -> None:
            take(daemon, folder, patch)

        if when == "the upload":
            answer = _while_uploading(daemon, sender, held, taken, folder=str(folder))
        else:
            fake.fail(TO_PAGE, 429, times=1, retry_after="1", method="PATCH", then=taken)
            answer, _ = _put(daemon, sender, folder=str(folder))
        refused_by = daemon.service._profiles.load().sha

    assert answer["code"] == code and why in answer["error"], answer
    assert "nothing was put on the page" in answer["error"]
    assert _patched(daemon) == (when != "the upload") and _files(fake) == []
    row = daemon.writes()[-1]
    assert (row["state"], row["reason"], row["profiles_sha"]) == ("failed", code, refused_by)


def test_it_waits_for_the_writes_of_properties_and_not_for_those_of_bodies(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    _files(fake).append(_by_hand())
    daemon.service._write_wait_s = 0.05
    bodies, others = daemon.client.body_turn, daemon.client.write_turn
    assert bodies.acquire(0, holder="append_body")
    assert _put(daemon, sender)[0]["ok"] is True
    bodies.release()
    assert others.acquire(0, holder="update_page")
    answer, _ = _put(daemon, sender, name="other.pdf")
    others.release()

    assert answer["code"] == "busy" and "update_page" in answer["error"], answer
    assert "nothing was put on the page" in answer["error"] and _patched(daemon) == 0


# -- what Notion answers ----------------------------------------------------------------------


def test_what_notion_refuses_is_said_without_the_link_it_was_sent(
    daemon: Daemon, fake: FakeNotion, sender: Any, caplog: pytest.LogCaptureFixture,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch
) -> None:
    _files(fake).append(_by_hand())
    sent: list[str] = []

    def refused(_name: str, value: list[dict], _held: list[dict]) -> list[dict]:
        sent.append(value[0]["file"]["url"])
        path = urlsplit(sent[0]).path
        raise _invalid(f"body.files[0] of notes.pdf: '{sent[0]}' ({path}) is not taken; "
                       f"{sent[0][8:]}")

    monkeypatch.setattr(fake, "_files", refused)
    with caplog.at_level(logging.DEBUG):
        answer, _ = _put(daemon, sender)

    [row] = daemon.writes()
    assert answer["code"] == "notion_error" and row["state"] == "failed"
    assert "body.files[0] of notes.pdf:" in answer["error"] and "is not taken" in answer["error"]
    assert "nothing was put on the page" in answer["error"]
    told = json.dumps([answer, row]) + caplog.text
    assert sent and "X-Amz" in sent[0]
    for part in ("X-Amz", FILES_HOST[8:], "00000000-0000-4000-9100"):
        assert part not in told


def test_a_file_that_is_gone_after_the_write_is_named(
    daemon: Daemon, fake: FakeNotion, folder: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _files(fake).extend([_by_hand("one.pdf", 1), _by_hand("two.pdf", 2), dict(LINK)])
    real = fake._files
    monkeypatch.setattr(fake, "_files", lambda *a: real(*a)[1:2] + real(*a)[3:])

    answer = _payload(_attach(daemon, folder / "q3.pdf", property=FIELD))

    [row] = daemon.writes()
    assert row["state"] == "done" and answer["not_as_asked"] == ["one.pdf", "Plan"], answer
    assert "one.pdf" in answer["warning"] and "person" in answer["warning"]
    assert _kept(row)["not_as_asked"] == ["one.pdf", "Plan"]
    assert _kept(row)["path_hash"] == link_hash(_files(fake)[-1])
    # Nothing is mended: another list could lose more.
    assert _patched(daemon) == 1


def test_one_of_two_files_of_one_name_that_is_gone_after_the_write_is_named(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """Two links: of one name and one url Notion keeps one (seen live)."""
    _files(fake).extend([dict(LINK), {**LINK, "external": {"url": "https://example.com/other"}}])
    real = fake._files
    monkeypatch.setattr(fake, "_files", lambda *a: real(*a)[1:])

    answer, _ = _put(daemon, sender)

    assert answer["ok"] is True and answer["not_as_asked"] == ["Plan"], answer


def test_a_file_replaced_by_another_of_its_name_as_the_list_lands_is_named(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    _files(fake).append(_by_hand())
    real = fake._files
    monkeypatch.setattr(fake, "_files", lambda *a: [_by_hand(n=9), *real(*a)[1:]])

    answer, _ = _put(daemon, sender)

    assert answer["ok"] is True and answer["not_as_asked"] == ["notes.pdf"], answer


@pytest.mark.parametrize("ours", [0, 2])
def test_a_file_not_there_once_after_the_write_is_named(
    daemon: Daemon, fake: FakeNotion, sender: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
    ours: int
) -> None:
    _files(fake).append(_by_hand())
    real = fake._files

    def kept(*args: Any) -> list[dict]:
        *before, new = real(*args)
        others = [{**new, "file": {**new["file"], "url": f"{FILES_HOST}/w/{n}/q3.pdf"}}
                  for n in range(ours)]
        return before + others

    monkeypatch.setattr(fake, "_files", kept)

    answer, _ = _put(daemon, sender)

    assert answer["ok"] is True and answer["not_as_asked"] == ["q3.pdf"], answer
    assert "path_hash" not in _kept(daemon.writes()[-1])


def test_a_page_not_read_after_the_write_is_said_not_to_be_fresh(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    # The two reads before the write pass, that after it does not.
    fake.fail(TO_PAGE, 404, times=99, method="GET", after=2, code="object_not_found")

    answer, _ = _put(daemon, sender)

    assert (answer["ok"], answer["db_fresh"]) == (True, False), answer
    assert daemon.writes()[-1]["state"] == "done" and _names(fake) == ["q3.pdf"]


def test_neither_the_link_of_a_file_nor_its_path_is_kept_or_told(
    daemon: Daemon, fake: FakeNotion, sender: Any, caplog: pytest.LogCaptureFixture  # noqa: F811
) -> None:
    _files(fake).append(_by_hand())
    with caplog.at_level(logging.DEBUG):
        answer, _ = _put(daemon, sender)
        assert answer["ok"] is True, answer
        said = json.dumps([answer, _put(daemon, sender, name="b.pdf", dry_run=True)[0]])

    disk = b"".join(p.read_bytes() for p in daemon.root.glob("t.db*"))
    parts = [part for one in _files(fake)
             for part in urlsplit(one["file"]["url"]).path.split("/")[1:3]]
    for part in ("X-Amz", FILES_HOST[8:], *parts):
        assert part.encode() not in disk and part not in said + caplog.text, part


def test_a_property_shows_the_name_and_its_row_does_not_say_it_was_sent(
    daemon: Daemon, sender: Any  # noqa: F811
) -> None:
    """That is said of the block of a `file` alone, whose name an earlier version did not send."""
    answer, _ = _put(daemon, sender, name="a.txt")

    [row] = daemon.writes()
    assert answer["ok"] is True, answer
    assert set(_kept(row)) == {"name", "size", "property", "upload_id", "path_hash"}


def test_a_list_notion_refused_leaves_nothing_of_the_files_beside_it_in_the_journal(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    """They tell the file from others while it is not known whether it is there."""
    _files(fake).append(_by_hand("q3.pdf", 5))
    fake.fail(TO_PAGE, 400, times=1, method="PATCH", code="validation_error")

    answer, _ = _put(daemon, sender)

    [row] = daemon.writes()
    assert (answer["code"], row["state"]) == ("notion_error", "failed"), answer
    assert set(_kept(row)) == {"name", "size", "property", "upload_id"}


def test_the_tool_tells_a_refusal_by_its_code(daemon: Daemon, folder: Path) -> None:  # noqa: F811
    said = _refusal(_attach(daemon, folder / "q3.pdf", property="Amount"))

    assert said.startswith("invalid_value: ") and "Amount" in said
    assert write_protocol.COMMON_KEYS and _uploads(daemon) == []
    assert "property" not in _described()


@pytest.mark.parametrize("dry_run", [False, True], ids=["done", "dry run"])
@pytest.mark.parametrize("place", [None, FIELD], ids=["body", "property"])
def test_a_character_notion_leaves_out_of_the_name_of_a_file_is_said(
    daemon: Daemon, sender: Any, place: str | None, dry_run: bool  # noqa: F811
) -> None:
    answer, _ = _put(daemon, sender, name="q\u200b3.pdf", property=place, dry_run=dry_run)

    assert answer["ok"] is True, answer
    assert answer["warning"] == ("name: U+200B: not kept, for Notion leaves such a character "
                                 "out of a text")
