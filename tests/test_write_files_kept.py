"""The files Notion hosts in a files property that `update_page` writes: they stay.

Notion takes the property as a whole list and a file it hosts back only as it was just read,
so a list names such a file as `query` shows it, `{name, url: null}`, and the daemon puts the
one of the page there. The fake Notion refuses a file given by a link of an older read, and
one the property does not hold. Every id, name and link is invented.
"""

from __future__ import annotations

import json
import logging
import unicodedata
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest
from daemon import DS_MAIN, P1, Daemon, _p, main_page
from fake_notion import FakeNotion, _invalid
from support import link_hash
from test_attach_file import folder, sender  # noqa: F401 - fixtures
from test_attach_file_property import (
    LINK,
    TO_PAGE,
    _by_hand,
    _files,
    _names,
    _patched,
    _put,
)
from test_revert_attach_file import _undo
from test_server_write import CALLER, Session, _config, _payload, _session
from test_write_create import MAIN_PARENT

from trove.notion import token_refused
from trove.write_protocol import LATE_LIST

A, Q3, OTHER_Q3 = _by_hand("a.pdf", 1), _by_hand("q3.pdf", 2), _by_hand("q3.pdf", 3)
PLAN = {"name": LINK["name"], "url": LINK["external"]["url"]}
NEW = {"name": "New", "url": "https://files.example.test/new"}


def keep(name: str | None) -> dict[str, Any]:
    """A file Notion hosts, as `query` shows it."""
    return {"name": name, "url": None}


# What the property holds, as `query` shows it.
ALL = [keep("a.pdf"), PLAN, keep("q3.pdf"), keep("q3.pdf")]


@pytest.fixture
def held() -> list[dict[str, Any]]:
    """What the property holds as the daemon starts."""
    return [A, LINK, Q3, OTHER_Q3]


@pytest.fixture
def more() -> list[dict[str, Any]]:
    """What a second files property holds then; there is none where it is empty."""
    return []


@pytest.fixture
def daemon(short_dir: Path, fake: FakeNotion, held: list[dict[str, Any]],
           more: list[dict[str, Any]]) -> Iterator[Daemon]:
    page = main_page(1)
    page["properties"]["Files"]["files"] = [dict(one) for one in held]
    if more:
        fake._sources[DS_MAIN]["properties"]["More"] = _p("emor", "More", "files")
        page["properties"]["More"] = {"id": "emor", "type": "files",
                                      "files": [dict(one) for one in more]}
    fake.put_page(DS_MAIN, page)
    fake.last_links_only = True
    d = Daemon(short_dir, fake)
    yield d
    d.close()


def update(d: Daemon, files: Any, op: str = "update_page", **more: Any) -> dict[str, Any]:
    """The answer to a write of the property; the requests before it are counted no more."""
    version = d.version(P1)
    d.mark = len(d.fake.requests)
    return d.call(op=op, profile="editor", page_id=P1, expected_version=version,
                  properties={"Files": files}, **more)


def held_now(fake: FakeNotion) -> list[str]:
    """What tells each file of the property from the others: the path of one Notion hosts,
    the address of a link."""
    return [link_hash(one) if one["type"] == "file" else one["external"]["url"]
            for one in _files(fake)]


# -- what is named stays, in the order asked ------------------------------------------------


@pytest.mark.parametrize(("files", "order"), [
    ([*ALL, NEW], [0, 1, 2, 3, NEW["url"]]),
    ([NEW, keep("q3.pdf"), PLAN, keep("q3.pdf"), keep("a.pdf")], [NEW["url"], 2, 1, 3, 0]),
    ([keep("a.pdf"), keep("q3.pdf"), keep("q3.pdf")], [0, 2, 3]),
], ids=["a link added", "put in another order", "a link taken out"])
def test_the_files_notion_hosts_stay_where_the_list_names_them(
    daemon: Daemon, fake: FakeNotion, files: list[dict], order: list[Any]
) -> None:
    was = held_now(fake)

    answer = update(daemon, files)

    assert answer["ok"] is True, answer
    assert held_now(fake) == [was[one] if isinstance(one, int) else one for one in order]
    assert answer["page"]["Files"] == files and answer["diff"]["Files"] == [ALL, files]
    assert _patched(daemon) == 1


@pytest.mark.parametrize("op", ["update_page", "update_page_destructive"])
@pytest.mark.parametrize(("files", "code", "said"), [
    ([keep("a.pdf"), PLAN, keep("q3.pdf")], "invalid_value", "holds 2 files named 'q3.pdf'"),
    ([keep("q3.pdf")], "invalid_value", "holds 2 files named 'q3.pdf'"),
    ([*ALL, keep("q3.pdf")], "api_unsupported", "holds 2 files named 'q3.pdf'"),
    ([*ALL, keep("a.pdf")], "api_unsupported", "holds 1 file named 'a.pdf'"),
    ([*ALL, keep("b.pdf")], "api_unsupported", "holds no file named 'b.pdf'"),
    # A link is no file of Notion's.
    ([*ALL, keep("Plan")], "api_unsupported", "holds no file named 'Plan'"),
    ([*ALL, {"name": "a.pdf"}], "invalid_value", "takes a list of {name, url}"),
    (None, "invalid_value", "takes a list of {name, url}"),
])
def test_files_of_one_name_are_named_as_many_times_as_they_are_or_not_at_all(
    daemon: Daemon, fake: FakeNotion, op: str, files: Any, code: str, said: str
) -> None:
    was = held_now(fake)

    answer = update(daemon, files, op)

    assert (answer["ok"], answer["code"]) == (False, code), answer
    assert "Files" in answer["error"] and said in answer["error"], answer
    assert _patched(daemon) == 0 and held_now(fake) == was


NFC, NFD = (unicodedata.normalize(form, "\u0439.pdf") for form in ("NFC", "NFD"))


@pytest.mark.parametrize(("held", "named"), [
    ([_by_hand(NFD)], NFC), ([_by_hand(NFC)], NFD), ([_by_hand(" b.pdf ")], "b.pdf"),
    ([_by_hand("")], ""), ([_by_hand("")], None),
    # What Notion leaves out of a name goes first: it stands between a blank and the end, or
    # between a letter and its mark.
    ([_by_hand("b.pdf")], "\u200bb.p\u200bdf"), ([_by_hand("b.pdf")], "\u200b b.pdf"),
    ([_by_hand(NFC)], f"{NFD[0]}\u200b{NFD[1:]}"),
])
def test_a_name_is_compared_as_notion_keeps_it_composed_and_without_the_blanks_at_its_ends(
    daemon: Daemon, fake: FakeNotion, named: str | None
) -> None:
    assert NFC != NFD
    [was], [called] = held_now(fake), _names(fake)

    answer = update(daemon, [NEW, keep(named)])

    assert answer["ok"] is True, answer
    assert held_now(fake) == [NEW["url"], was] and _names(fake) == ["New", called]
    assert "warning" not in answer  # the file is found by the name, not given it


# -- what is not named is lost ----------------------------------------------------------------


@pytest.mark.parametrize(("files", "lost", "stay"), [
    (ALL[1:], "'a.pdf'", "q3.pdf"), (ALL[:2], "'q3.pdf', 'q3.pdf'", "a.pdf")])
def test_a_file_left_out_is_lost_only_with_a_person_asked(
    daemon: Daemon, fake: FakeNotion, files: list[dict], lost: str, stay: str
) -> None:
    was = held_now(fake)

    refused = update(daemon, files)

    assert refused["code"] == "invalid_value" and f"(Files: {lost})" in refused["error"], refused
    assert stay not in refused["error"]
    assert "{name, url: null}" in refused["error"]
    assert "update_page_destructive" in refused["error"]
    assert _patched(daemon) == 0 and held_now(fake) == was

    answer = update(daemon, files, "update_page_destructive")

    assert answer["ok"] is True, answer
    assert held_now(fake) == [one for one, shown in zip(was, ALL, strict=True) if shown in files]
    # Its revert is refused and names what was lost alone.
    back = daemon.revert(answer["write_id"])
    assert back["code"] == "invalid_value" and f"({lost})" in back["error"], back


def test_an_empty_list_loses_them_all(daemon: Daemon, fake: FakeNotion) -> None:
    refused = update(daemon, [])

    assert refused["code"] == "invalid_value", refused
    assert "'a.pdf', 'q3.pdf', 'q3.pdf'" in refused["error"] and _patched(daemon) == 0
    assert update(daemon, [], "update_page_destructive")["ok"] is True and _files(fake) == []


def test_update_page_destructive_that_keeps_every_file_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = update(daemon, [NEW, *ALL], "update_page_destructive")

    assert answer["code"] == "invalid_value" and "loses nothing" in answer["error"], answer
    assert _patched(daemon) == 0


# -- what a person does before the list goes again -------------------------------------------


def _waits(fake: FakeNotion, then: Any) -> None:
    fake.fail(TO_PAGE, 429, times=1, method="PATCH", code="rate_limited", retry_after="1",
              then=then)


def test_a_file_put_in_place_of_its_namesake_during_a_429_is_the_one_that_stays(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """No version tells it: that of a file Notion hosts is its name."""
    theirs = _by_hand("a.pdf", 77)
    _waits(fake, lambda: _files(fake).__setitem__(0, theirs))
    was = held_now(fake)

    answer = update(daemon, [*ALL[1:], NEW, keep("a.pdf")])

    assert answer["ok"] is True, answer
    assert held_now(fake) == [*was[1:], NEW["url"], link_hash(theirs)] and _patched(daemon) == 2


def test_a_file_added_during_a_429_stops_the_write(daemon: Daemon, fake: FakeNotion) -> None:
    _waits(fake, lambda: _files(fake).append(_by_hand("added.pdf", 78)))
    was = held_now(fake)

    answer = update(daemon, [*ALL, NEW])

    assert answer["code"] == "version_conflict" and "Files" in answer["error"], answer
    assert held_now(fake)[:-1] == was and _names(fake)[-1] == "added.pdf"
    assert _patched(daemon) == 1


M, N = _by_hand("m.pdf", 11), _by_hand("n.pdf", 12)


@pytest.mark.parametrize(("held", "more"), [([A, Q3], [M, N])])
def test_each_of_two_files_properties_is_made_anew_after_a_429(
    daemon: Daemon, fake: FakeNotion
) -> None:
    def second() -> list[dict[str, Any]]:
        return fake.page(P1)["properties"]["More"]["files"]

    theirs = _by_hand("n.pdf", 77)
    _waits(fake, lambda: second().__setitem__(1, theirs))

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Files": [keep("q3.pdf"), keep("a.pdf")],
                                     "More": [keep("n.pdf"), keep("m.pdf")]})

    assert answer["ok"] is True, answer
    assert held_now(fake) == [link_hash(Q3), link_hash(A)]
    assert [link_hash(one) for one in second()] == [link_hash(theirs), link_hash(M)]


# -- the answer is lost -----------------------------------------------------------------------


def _loses(fake: FakeNotion, **how: Any) -> None:
    fake.fail(TO_PAGE, 502, times=1, method="PATCH", **how)


# What each tool may write over the files of the page.
WRITTEN = [("update_page", [NEW, *ALL]), ("update_page_destructive", [NEW])]


@pytest.mark.parametrize(("op", "files"), WRITTEN)
def test_a_list_that_landed_though_its_answer_was_lost_is_done(
    daemon: Daemon, fake: FakeNotion, op: str, files: list[dict]
) -> None:
    _loses(fake, applied=True)

    answer = update(daemon, files, op)

    assert answer["ok"] is True and answer["page"]["Files"] == files, answer
    assert _patched(daemon) == 1


@pytest.mark.parametrize(("op", "files"), WRITTEN)
def test_a_list_over_files_notion_hosts_goes_once_where_its_answer_is_lost(
    daemon: Daemon, fake: FakeNotion, op: str, files: list[dict]
) -> None:
    """The first may land after the second was answered, over a file put there since."""
    was = held_now(fake)
    _loses(fake)

    answer = update(daemon, files, op)

    assert answer["code"] == "outcome_unknown" and LATE_LIST in answer["error"], answer
    assert "was not there when last read" in answer["error"]
    assert _patched(daemon) == 1 and held_now(fake) == was
    assert daemon.writes()[-1]["state"] == "unknown"
    # It did not land after all: the same call goes through.
    assert update(daemon, files, op)["ok"] is True


@pytest.mark.parametrize("applied", [False, True], ids=["not landed", "landed"])
@pytest.mark.parametrize("op", ["update_page", "revert"])
def test_a_list_the_property_showed_already_is_unknown_where_its_answer_is_lost(
    daemon: Daemon, fake: FakeNotion, op: str, applied: bool
) -> None:
    """The page reads the same whether it landed or may land yet, over a file put there since."""
    was = held_now(fake)
    done = update(daemon, ALL)
    assert done["ok"] is True, done
    _loses(fake, applied=applied)

    answer = update(daemon, ALL) if op == "update_page" else _undone(daemon, done["write_id"])

    assert answer["code"] == "outcome_unknown" and LATE_LIST in answer["error"], answer
    assert "showed it before the write too" in answer["error"]
    assert _patched(daemon) == 1 and held_now(fake) == was
    assert daemon.writes()[-1]["state"] == "unknown"


def test_the_same_list_that_lands_late_over_an_attached_file_was_warned_of(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    was = held_now(fake)
    _loses(fake)
    answer = update(daemon, ALL)
    late = [body for method, _, body, _ in fake.requests if method == "PATCH"][-1]
    made, _ = _put(daemon, sender)
    assert made["ok"] is True and len(held_now(fake)) == len(was) + 1, made

    fake.last_links_only = False  # its links were the last ones as it was sent
    fake._patch_page(P1, late)

    assert held_now(fake) == was
    assert answer["ok"] is False and LATE_LIST in answer["error"], answer


def test_the_same_list_after_a_429_is_done(daemon: Daemon, fake: FakeNotion) -> None:
    """No answer was lost: Notion says that the first did not land."""
    _waits(fake, None)

    answer = update(daemon, ALL)

    assert answer["ok"] is True and _patched(daemon) == 2, answer


@pytest.mark.parametrize("held", [[LINK]])
def test_the_same_list_of_links_alone_is_done_where_its_answer_is_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _loses(fake)

    answer = update(daemon, [PLAN])

    assert answer["ok"] is True and _patched(daemon) == 1, answer


@pytest.mark.parametrize("held", [[LINK]])
def test_a_link_whose_name_notion_cut_is_done_where_its_answer_is_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _loses(fake, applied=True)

    answer = update(daemon, [PLAN, {**NEW, "name": "N\u200bew"}])

    assert answer["ok"] is True and answer["page"]["Files"] == [PLAN, NEW], answer
    assert _patched(daemon) == 1


def test_a_page_made_with_a_link_whose_name_notion_cut_is_as_asked_where_its_answer_is_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.fail("^/v1/pages$", 502, times=1, method="POST", applied=True)

    answer = daemon.call(
        op="create_page", profile="editor", parent=MAIN_PARENT,
        properties={"Name": "Made", "Files": [{**NEW, "name": "N\u200bew"}]},
        idempotency_key="k-cut-name")

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    assert answer["page"]["Files"] == [NEW] and len(fake.posts()) == 1


@pytest.mark.parametrize("applied", [False, True], ids=["not landed", "landed"])
def test_a_list_goes_once_with_another_field_beside_it(
    daemon: Daemon, fake: FakeNotion, applied: bool
) -> None:
    _loses(fake, applied=applied)

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Files": [*ALL, NEW], "Amount": 7})

    assert _patched(daemon) == 1
    assert answer["ok"] is applied, answer
    assert applied or (answer["code"] == "outcome_unknown" and LATE_LIST in answer["error"])


def test_another_order_alone_is_told_from_the_one_before(daemon: Daemon, fake: FakeNotion) -> None:
    _loses(fake)

    answer = update(daemon, ALL[::-1])

    assert answer["code"] == "outcome_unknown" and _patched(daemon) == 1, answer
    assert "was not there when last read" in answer["error"]


def _another_field(fake: FakeNotion) -> None:
    fake.page(P1)["properties"]["Amount"]["number"] = 7


def _another_file(fake: FakeNotion) -> None:
    _files(fake).append(_by_hand("added.pdf", 78))


@pytest.mark.parametrize("edits", [_another_field, _another_file])
def test_an_edit_after_the_answer_was_lost_leaves_the_outcome_unknown(
    daemon: Daemon, fake: FakeNotion, edits: Any
) -> None:
    """Not a version_conflict, which says that nothing was written: the list may land yet."""
    _loses(fake, then=lambda: edits(fake))

    answer = update(daemon, [*ALL, NEW])

    assert answer["code"] == "outcome_unknown" and LATE_LIST in answer["error"], answer
    assert _patched(daemon) == 1


def test_a_list_goes_again_after_a_429_and_once_more_never_where_that_answer_is_lost(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _waits(fake, None)
    _loses(fake)

    answer = update(daemon, [*ALL, NEW])

    assert answer["code"] == "outcome_unknown" and _patched(daemon) == 2, answer


@pytest.mark.parametrize("held", [[LINK]])
def test_a_list_over_links_alone_goes_twice_as_before(daemon: Daemon, fake: FakeNotion) -> None:
    """A link taken out is written again by hand, a file is not."""
    _loses(fake)

    answer = update(daemon, [NEW])

    assert answer["ok"] is True and _patched(daemon) == 2, answer


def test_a_write_of_another_field_beside_the_files_goes_twice_as_before(
    daemon: Daemon, fake: FakeNotion
) -> None:
    _loses(fake)

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Amount": 7})

    assert answer["ok"] is True and _patched(daemon) == 2, answer


# -- the files of an attach_file --------------------------------------------------------------


def test_an_attach_file_knows_its_file_after_the_list_was_written(
    daemon: Daemon, fake: FakeNotion, sender: Any  # noqa: F811
) -> None:
    made, _ = _put(daemon, sender)
    assert update(daemon, [*[keep("q3.pdf")] * 3, NEW, keep("a.pdf")])["ok"] is True
    ours = daemon.writes()[0]
    assert json.loads(ours["after_json"])["path_hash"] == held_now(fake)[2]

    again, asked = _put(daemon, sender)

    assert (again["ok"], again["created"], asked) == (True, False, False), again
    assert _undo(daemon, made["write_id"])["ok"] is True
    assert held_now(fake) == [link_hash(Q3), link_hash(OTHER_Q3), NEW["url"], link_hash(A)]


# -- no link leaves the daemon ----------------------------------------------------------------


def _no_link(fake: FakeNotion, *told: Any) -> None:
    """Neither the link of a file Notion hosts nor its path is in what was `told`."""
    parts = {part for one in (A, Q3, OTHER_Q3)
             for part in urlsplit(one["file"]["url"]).path.split("/")[1:3]}
    for part in ("X-Amz", "expiry_time", *parts):
        assert part not in "".join(map(str, told)), part


def test_neither_the_link_of_a_kept_file_nor_its_path_is_kept_or_told(
    daemon: Daemon, fake: FakeNotion, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        dry = update(daemon, [*ALL, NEW], dry_run=True)
        assert _patched(daemon) == 0
        done = update(daemon, [*ALL, NEW])

    assert dry["ok"] is True and done["ok"] is True, (dry, done)
    assert dry["diff"] == done["diff"]
    sent = dry["notion_request"]["body"]["properties"]["efil"]["files"]
    assert sent == [{"name": "a.pdf", "type": "file", "file": {}}, LINK,
                    *[{"name": "q3.pdf", "type": "file", "file": {}}] * 2,
                    {"name": "New", "type": "external", "external": {"url": NEW["url"]}}]
    disk = b"".join(p.read_bytes() for p in daemon.root.glob("t.db*"))
    _no_link(fake, dry, done, caplog.text, disk.decode("latin-1"))


@pytest.mark.parametrize("files", [[*ALL, NEW], [NEW, keep("a.pdf")]], ids=["kept", "lost"])
def test_what_notion_refuses_is_said_without_the_links_it_was_sent(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, files: list[dict]
) -> None:
    def refused(_name: str, value: list[dict], _held: list[dict]) -> list[dict]:
        [url] = [one["file"]["url"] for one in value if one["name"] == "a.pdf"]
        raise _invalid(f"body.files: '{url}' ({urlsplit(url).path}) is not taken")

    monkeypatch.setattr(fake, "_files", refused)
    with caplog.at_level(logging.DEBUG):
        answer = update(daemon, files, "update_page" if len(files) > 2 else
                        "update_page_destructive")

    assert answer["code"] == "notion_error" and "is not taken" in answer["error"], answer
    assert "<link>" in answer["error"]
    _no_link(fake, answer, daemon.writes()[-1], caplog.text)


A_ID = "00000000-0000-4000-9100-00000000abcd"
HOST = urlsplit(A["file"]["url"]).netloc
OF_LETTERS = {**A, "file": {**A["file"], "url": f"https://{HOST}/w/{A_ID}/a.pdf"}}


@pytest.mark.parametrize("held", [[OF_LETTERS, LINK, Q3, OTHER_Q3]], ids=[""])
@pytest.mark.parametrize(("part", "said"), [
    (A_ID.upper(), "the id {} is not taken"),
    (A_ID.replace("-", ""), "the id {} is not taken"),
    (A_ID[-13:], "the id \u2026{} is not taken"),
    (A_ID.replace("-", "%2D"), "files%2F{}%2Fa.pdf is not taken"),
    (HOST.upper(), "//{}/a.pdf is not taken"),
    ("x-amz-signature=0f", "a.pdf?{} is not taken"),
    (A_ID, "file{}x is not taken"),
], ids=["upper case", "no dashes", "cut", "encoded", "host", "signature", "run together"])
def test_a_part_of_a_link_is_not_said_however_notion_spells_it(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, part: str, said: str
) -> None:
    def refused(_name: str, _value: list[dict], _held: list[dict]) -> list[dict]:
        raise _invalid(said.format(part))

    monkeypatch.setattr(fake, "_files", refused)
    answer = update(daemon, [*ALL, NEW])

    assert answer["code"] == "notion_error" and "<link> is not taken" in answer["error"], answer
    assert part not in json.dumps([answer, daemon.writes()[-1]])


@pytest.mark.parametrize(("key", "told", "said"), [
    ("X-Amz-Signature", slice(None), "the signature {} is not taken"),
    ("X-Amz-Signature", slice(-20, None), "\u2026{}&x-id=GetObject is not taken"),
    ("X-Amz-Signature", slice(None), "x_amz_signature={} is not taken"),
    ("X-Amz-Credential", slice(18), "the credential {} is not taken"),
    ("X-Amz-Credential", slice(None), "Credential={} is not taken"),
    ("X-Amz-Security-Token", slice(-20, None), "the token \u2026{} is not taken"),
], ids=["signature", "its end", "its key respelled", "key id", "credential", "token"])
def test_what_signs_a_link_is_not_said_without_its_key(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch,
    key: str, told: slice, said: str
) -> None:
    parts: list[str] = []

    def refused(_name: str, value: list[dict], _held: list[dict]) -> list[dict]:
        [url] = [one["file"]["url"] for one in value if one["name"] == "a.pdf"]
        parts.append(dict(parse_qsl(urlsplit(url).query))[key][told])
        raise _invalid(said.format(parts[0]))

    monkeypatch.setattr(fake, "_files", refused)
    answer = update(daemon, [*ALL, NEW])

    assert answer["code"] == "notion_error" and "<link> is not taken" in answer["error"], answer
    assert parts[0] not in json.dumps([answer, daemon.writes()[-1]])


@pytest.mark.parametrize("said", [
    "see https://developers.example.test/reference/file for a.pdf",
    f"the page {P1} takes no such list",
    "body failed validation:\n  body.files[0] should be defined",
    "at most 4000 characters",
    "GetObject of an unsigned payload by AWS4-HMAC-SHA256 for host us-west-2 on 20260101",
], ids=["another link", "another id", "lines", "numbers", "words of a signed link"])
def test_what_notion_refuses_is_said_whole_beside_the_links_it_was_sent(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, said: str
) -> None:
    def refused(_name: str, value: list[dict], _held: list[dict]) -> list[dict]:
        [url] = [one["file"]["url"] for one in value if one["name"] == "a.pdf"]
        raise _invalid(f"{url} is not taken: {said}")

    monkeypatch.setattr(fake, "_files", refused)
    answer = update(daemon, [*ALL, NEW])

    assert f"<link> is not taken: {said}" in answer["error"], answer
    _no_link(fake, answer, daemon.writes()[-1])


def test_a_token_refused_for_a_list_with_a_kept_file_says_what_to_do(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The words of such a refusal are made anew, without the links."""
    fake.fail(f"/v1/pages/{P1}$", 401, 1, method="PATCH", code="unauthorized")

    answer = update(daemon, [*ALL, NEW])

    assert answer["code"] == "notion_error" and token_refused(None) in answer["error"], answer


@pytest.mark.parametrize("held", [[LINK]])
def test_what_notion_says_of_a_list_of_links_alone_is_given_whole(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The links are the caller's own."""
    def refused(_name: str, value: list[dict], _held: list[dict]) -> list[dict]:
        raise _invalid(f"body.files: {value[0]['external']['url']} is not taken")

    monkeypatch.setattr(fake, "_files", refused)

    answer = update(daemon, [NEW])

    assert f"body.files: {NEW['url']} is not taken" in answer["error"], answer


# -- the revert -------------------------------------------------------------------------------


def _undone(daemon: Daemon, write_id: int, **more: Any) -> dict[str, Any]:
    daemon.mark = len(daemon.fake.requests)
    return daemon.revert(write_id, **more)


MOVED = [NEW, keep("q3.pdf"), keep("a.pdf"), keep("q3.pdf")]


@pytest.fixture
def written(daemon: Daemon) -> int:
    """The write that put the files in another order, a link in and a link out."""
    answer = update(daemon, MOVED)
    assert answer["ok"] is True, answer
    return answer["write_id"]


def test_a_revert_and_the_revert_of_it_give_back_the_order_and_the_links(
    daemon: Daemon, fake: FakeNotion, written: int, caplog: pytest.LogCaptureFixture
) -> None:
    after = held_now(fake)
    was = [link_hash(A), PLAN["url"], link_hash(Q3), link_hash(OTHER_Q3)]
    with caplog.at_level(logging.DEBUG):
        dry = _undone(daemon, written, dry_run=True)
        assert dry["ok"] is True and _patched(daemon) == 0, dry

        back = _undone(daemon, written)

        assert back["ok"] is True and back["page"]["Files"] == ALL, back
        assert held_now(fake) == was

        again = _undone(daemon, back["write_id"])

    assert again["ok"] is True and again["page"]["Files"] == MOVED, again
    assert held_now(fake) == after
    _no_link(fake, dry, back, again, caplog.text, *daemon.writes())


def test_a_file_a_person_put_in_place_of_its_namesake_stays_through_the_revert(
    daemon: Daemon, fake: FakeNotion, written: int
) -> None:
    theirs = _by_hand("a.pdf", 77)
    _files(fake)[2] = theirs

    answer = _undone(daemon, written)

    assert answer["ok"] is True, answer
    assert held_now(fake) == [link_hash(theirs), PLAN["url"], link_hash(Q3), link_hash(OTHER_Q3)]


def _renamed(fake: FakeNotion) -> None:
    _files(fake)[2]["name"] = "b.pdf"


def _taken_out(fake: FakeNotion) -> None:
    _files(fake).pop(2)


@pytest.mark.parametrize("edits", [_another_file, _taken_out, _renamed])
@pytest.mark.parametrize("when", ["before the revert", "during a 429"])
def test_the_files_changed_since_stop_the_revert(
    daemon: Daemon, fake: FakeNotion, written: int, edits: Any, when: str
) -> None:
    if when == "during a 429":
        _waits(fake, lambda: edits(fake))
    else:
        edits(fake)

    answer = _undone(daemon, written)

    assert answer["code"] == "version_conflict" and "Files" in answer["error"], answer
    assert _patched(daemon) == (when == "during a 429")
    assert len(_files(fake)) == {_another_file: 5, _taken_out: 3, _renamed: 4}[edits]


@pytest.mark.parametrize("name", ["theirs.pdf", "a.pdf"])
def test_a_file_that_came_as_the_list_landed_is_not_taken_out_by_the_revert(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """The version after the write is of the page with it, so it does not stop the revert."""
    real, theirs = fake._files, _by_hand(name, 79)
    with monkeypatch.context() as patch:
        patch.setattr(fake, "_files", lambda *a: [*real(*a), theirs])
        done = update(daemon, [*ALL, NEW])
    assert done["ok"] is True and _names(fake)[-1] == name, done

    answer = _undone(daemon, done["write_id"])

    assert answer["code"] == "version_conflict" and f"({name!r})" in answer["error"], answer
    assert _patched(daemon) == 0 and held_now(fake)[-1] == link_hash(theirs)


def test_the_revert_of_a_loss_names_no_file_where_its_namesake_came_as_the_list_landed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, theirs = fake._files, _by_hand("a.pdf", 79)
    with monkeypatch.context() as patch:
        patch.setattr(fake, "_files", lambda *a: [*real(*a), theirs])
        done = update(daemon, ALL[1:], "update_page_destructive")
    assert done["ok"] is True, done

    back = _undone(daemon, done["write_id"])

    assert back["code"] == "invalid_value" and "replaced files Notion hosts:" in back["error"], back
    assert _patched(daemon) == 0 and held_now(fake)[-1] == link_hash(theirs)


def test_the_list_of_a_revert_goes_once_where_its_answer_is_lost(
    daemon: Daemon, fake: FakeNotion, written: int
) -> None:
    _loses(fake)

    answer = _undone(daemon, written)

    assert answer["code"] == "outcome_unknown" and LATE_LIST in answer["error"], answer
    assert _patched(daemon) == 1 and _undone(daemon, written)["ok"] is True


# -- what an agent is told ----------------------------------------------------------------------


def test_the_tools_say_how_a_file_notion_hosts_is_kept(daemon: Daemon) -> None:
    async def body(s: Session) -> tuple[dict[str, str], str]:
        tools = await s.tools()
        limits = _payload(await s.call("describe"))["api_limits"]
        return {name: one.description or "" for name, one in tools.items()}, limits["hosted_file"]

    told, limit = _session(_config(daemon), body, TROVE_PROFILE="editor", TROVE_CALLER=CALLER)

    assert "url null keeps" in told["update_page"] and LATE_LIST in told["update_page"]
    assert "does not name" in told["update_page_destructive"]
    assert "{name, url: null}" in limit and "attach_file" in limit


# -- a page that is not made yet ----------------------------------------------------------------


@pytest.mark.parametrize("name", ["a.pdf", "", None])
def test_a_new_page_holds_no_file_to_keep(daemon: Daemon, name: str | None) -> None:
    daemon.mark = len(daemon.fake.requests)

    answer = daemon.call(op="create_page", profile="editor", parent={"collection": "example_db"},
                         properties={"Name": "Fresh", "Files": [NEW, keep(name)]})

    assert answer["code"] == "api_unsupported" and "holds no file named" in answer["error"], answer
    assert daemon.since_mark() == []
