"""Writing a `files` property as links (`external` file objects): through the
MCP tools to the body the fake Notion receives and back into the sync's
database, refusals before any request, and a revert.

A file Notion hosts is kept where the property holds it (`test_write_files_kept`):
a write or a revert that names one it does not hold is refused `api_unsupported`.
The daemon is that of `daemon.py`, whose main collection has a
`Files` property. Every id, name and link is invented.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from daemon import DS_MAIN, P1, T11, Daemon, _p, main_page, main_schema, page_id
from fake_notion import FakeNotion, database_of
from test_server_write import CALLER, CONFIRM, _config, _payload, _refusal, _session
from test_write_admin import PROFILES_4, stored_hash
from test_write_place_repeat import _assert_failed, _wait_out

from trove import db
from trove.flatten import answered_after, strip_record
from trove.sync import rewrite, write_journal
from trove.sync.writes_admin import LOST_PAGES_SHOWN

BRIEF = {"name": "Brief.pdf", "url": "https://files.example.test/brief.pdf"}
PLAN = {"name": "Plan.png", "url": "https://files.example.test/plan.png"}
HOSTED: dict[str, Any] = {"name": "kept.txt", "type": "file", "file": {
    "url": "https://hosted.example.test/kept.txt?signature=x",
    "expiry_time": "2026-12-03T10:00:00.000Z"}}


def external(link: dict) -> dict:
    return {"name": link["name"], "type": "external", "external": {"url": link["url"]}}


@pytest.fixture
def daemon(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    fake.add_source(DS_MAIN, {"title": [], "properties": main_schema()})
    fake.put_page(DS_MAIN, main_page(1, link=[T11]))
    d = Daemon(short_dir, fake)
    yield d
    d.close()


def update(d: Daemon, files: object) -> dict:
    return d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                  properties={"Files": files})


def test_update_page_tool_writes_links_and_the_database_reads_them_back(
    daemon: Daemon, fake: FakeNotion
) -> None:
    version = daemon.version(P1)

    async def body(s):
        return _payload(await s.call(
            "update_page", page_id=P1, expected_version=version,
            properties={"Files": [BRIEF, PLAN]},
        ))

    done = _session(_config(daemon), body, TROVE_PROFILE="editor", TROVE_CALLER=CALLER)

    assert fake.patches() == [(f"/v1/pages/{P1}", {"properties": {
        "efil": {"files": [external(BRIEF), external(PLAN)]},
    }})]
    assert done["ok"] is True, done
    assert done["page"]["Files"] == [BRIEF, PLAN]
    assert daemon.props(P1)["efil"]["files"] == [external(BRIEF), external(PLAN)]


def test_create_page_tool_writes_links(daemon: Daemon, fake: FakeNotion) -> None:
    async def body(s):
        return _payload(await s.call(
            "create_page", parent={"collection": "example_db"},
            properties={"Name": "Fresh", "Files": [BRIEF]},
        ))

    done = _session(_config(daemon), body, TROVE_PROFILE="editor", TROVE_CALLER=CALLER)

    (sent,) = fake.posts()
    assert sent["properties"]["efil"] == {"files": [external(BRIEF)]}
    assert done["ok"] is True and done["page"]["Files"] == [BRIEF], done


def test_a_link_of_as_many_signs_as_notion_takes_is_written(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """An emoji is two of the 2000."""
    url = "https://files.example.test/a" + "\U0001f600" * 986

    answer = update(daemon, [{"name": "a.pdf", "url": url}])

    assert answer["ok"] is True, answer
    assert fake.patches()[-1][1]["properties"]["efil"]["files"][0]["external"]["url"] == url


def test_an_empty_list_clears_the_files(daemon: Daemon, fake: FakeNotion) -> None:
    assert update(daemon, [BRIEF])["ok"] is True
    answer = update(daemon, [])
    assert answer["ok"] is True and answer["page"]["Files"] == [], answer
    assert fake.patches()[-1][1]["properties"] == {"efil": {"files": []}}


@pytest.mark.parametrize("value, said", [
    (None, "list"),
    (BRIEF, "list"),
    (["https://files.example.test/a.pdf"], "name"),
    ([{"url": BRIEF["url"]}], "name"),
    ([{"name": "", "url": BRIEF["url"]}], "name"),
    ([{"name": 7, "url": BRIEF["url"]}], "name"),
    ([{"name": "a.pdf", "url": "http://files.example.test/a.pdf"}], "https"),
    ([{"name": "a.pdf", "url": "files.example.test/a.pdf"}], "https"),
    ([{"name": "a.pdf", "url": "https://files.example.test/" + "a" * 2000}], "2000"),
    ([{"name": "a.pdf", "url": "https://files.example.test/" + "\U0001f600" * 987}], "2000"),
    ([{**BRIEF, "type": "external"}], "type"),
    ([{"name": "a.pdf", "file_upload": {"id": "upload-1"}}], "file_upload"),
    ([BRIEF] * 101, "100"),
])
def test_a_wrong_value_is_refused_before_notion(
    daemon: Daemon, fake: FakeNotion, value: object, said: str
) -> None:
    answer = update(daemon, value)
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "Files" in answer["error"] and said in answer["error"], answer
    assert fake.patches() == []


def test_a_file_notion_hosts_is_not_written_by_its_link(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """query shows a file Notion hosts without a link (the link it gives lives an
    hour); one the property does not hold asks for what only a file upload does."""
    version = daemon.version(P1)

    async def body(s):
        return (
            _refusal(await s.call("update_page", page_id=P1, expected_version=version,
                                  properties={"Files": [BRIEF, {"name": "kept.txt",
                                                                "url": None}]})),
            _payload(await s.call("describe")),
        )

    refusal, described = _session(_config(daemon), body, TROVE_PROFILE="editor",
                                  TROVE_CALLER=CALLER)

    assert refusal.startswith("api_unsupported") and "kept.txt" in refusal, refusal
    assert "file upload" in described["api_limits"]["hosted_file"]
    assert fake.patches() == []


def test_revert_puts_back_the_links(daemon: Daemon, fake: FakeNotion) -> None:
    assert update(daemon, [BRIEF, PLAN])["ok"] is True
    second = update(daemon, [PLAN])
    assert second["ok"] is True, second

    back = daemon.call(op="revert", profile="editor", write_id=second["write_id"])

    assert back["ok"] is True, back
    assert back["page"]["Files"] == [BRIEF, PLAN]
    assert fake.patches()[-1][1]["properties"] == {
        "efil": {"files": [external(BRIEF), external(PLAN)]}}


def test_revert_of_a_row_holding_a_file_notion_hosts_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A row may hold one the property holds no more, from a version whose update_page
    lost it: no revert puts it back, so it is refused and sends nothing."""
    done = update(daemon, [BRIEF])
    assert done["ok"] is True, done
    row = daemon.conn.execute("SELECT before_json FROM writes WHERE id = ?",
                              (done["write_id"],)).fetchone()
    before = json.loads(row[0])
    before["properties"]["efil"]["files"] = [{"name": "kept.txt", "type": "file", "file": {}}]
    daemon.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?",
                        (json.dumps(before), done["write_id"]))
    daemon.conn.commit()
    sent = len(fake.patches())

    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert back["ok"] is False and back["code"] == "api_unsupported", back
    assert "kept.txt" in back["error"]
    assert len(fake.patches()) == sent


@pytest.fixture
def hosted(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    """The daemon over a page whose Files holds a file Notion hosts."""
    fake.add_source(DS_MAIN, {"title": [], "properties": main_schema()})
    page = main_page(1, link=[T11])
    page["properties"]["Files"]["files"] = [HOSTED]
    fake.put_page(DS_MAIN, page)
    d = Daemon(short_dir, fake)
    yield d
    d.close()


def test_update_page_does_not_drop_a_file_notion_hosts(
    hosted: Daemon, fake: FakeNotion
) -> None:
    """A write replaces the whole list, and a file Notion hosts cannot be put
    back by a link: update_page refuses to lose it and names it."""
    assert hosted.props(P1)["efil"]["files"] == [
        {"name": "kept.txt", "type": "file", "file": {}}]

    answer = update(hosted, [BRIEF])

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "kept.txt" in answer["error"] and "no revert" in answer["error"]
    assert "update_page_destructive" in answer["error"]
    assert fake.patches() == []


def test_update_page_destructive_drops_it_once_a_person_confirms(
    hosted: Daemon, fake: FakeNotion
) -> None:
    version = hosted.version(P1)

    async def body(s):
        tools = await s.tools()
        done = _payload(await s.call(
            "update_page_destructive", page_id=P1, expected_version=version,
            properties={"Files": [BRIEF]},
        ))
        return tools, done, _refusal(await s.call("revert", write_id=done["write_id"]))

    tools, done, refused = _session(_config(hosted), body, TROVE_PROFILE="editor",
                                    TROVE_CALLER=CALLER)

    tool = tools["update_page_destructive"]
    assert (tool.meta or {}).get(CONFIRM) is True and "no revert" in (tool.description or "")
    assert done["ok"] is True and done["page"]["Files"] == [BRIEF], done
    assert fake.patches() == [(f"/v1/pages/{P1}", {"properties": {
        "efil": {"files": [external(BRIEF)]}}})]
    assert refused.startswith("invalid_value") and "kept.txt" in refused, refused
    assert len(fake.patches()) == 1


@pytest.mark.parametrize("dry_run", [False, True])
def test_the_link_of_a_file_notion_hosts_is_in_no_answer_and_no_journal(
    hosted: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    """The link Notion gives a file it hosts carries a signature: the diff shows
    the file as query does, without a link, and the journal keeps it the same."""
    answer = hosted.call(op="update_page_destructive", profile="editor", page_id=P1,
                         expected_version=hosted.version(P1), properties={"Files": [BRIEF]},
                         dry_run=dry_run)

    assert answer["ok"] is True, answer
    assert answer["diff"]["Files"][0] == [{"name": "kept.txt", "url": None}]
    row = hosted.conn.execute("SELECT before_json, after_json FROM writes WHERE id = ?",
                              (answer["write_id"],)).fetchone()
    assert json.loads(row[0])["properties"]["efil"]["files"] == [
        {"name": "kept.txt", "type": "file", "file": {}}]
    signed = HOSTED["file"]["url"]
    assert signed not in json.dumps(answer) and signed not in json.dumps(list(row))
    assert len(fake.patches()) == (0 if dry_run else 1)


def test_a_file_notion_hosts_put_there_before_the_write_is_sent_again_is_kept(
    hosted: Daemon, fake: FakeNotion
) -> None:
    """The person confirmed the loss of the files they saw, not of one added
    while a 429 was waited out."""
    added = {**HOSTED, "name": "added.txt"}
    fake.fail(f"^/v1/pages/{P1}$", 429, times=1, method="PATCH", code="rate_limited",
              retry_after="30", then=lambda: fake.page(P1)["properties"]["Files"].update(
                  files=[HOSTED, added]))

    answer = hosted.call(op="update_page_destructive", profile="editor", page_id=P1,
                         expected_version=hosted.version(P1), properties={"Files": [BRIEF]})

    assert answer.get("code") == "version_conflict", answer
    assert "Files" in answer["error"]
    assert fake.page(P1)["properties"]["Files"]["files"] == [HOSTED, added]


def test_update_page_destructive_that_loses_nothing_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    answer = daemon.call(op="update_page_destructive", profile="editor", page_id=P1,
                         expected_version=daemon.version(P1), properties={"Files": [BRIEF]})
    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "loses nothing" in answer["error"] and "update_page" in answer["error"]
    assert fake.patches() == []


# -- a schema change that loses the Files property ----------------------------


def schema(d: Daemon, change: dict, op: str = "update_schema_destructive",
           **request: object) -> dict:
    d.profiles_path.write_text(PROFILES_4)
    return d.call(op=op, profile="owner", collection="example_db", changes=[change],
                  expected_schema_hash=stored_hash(d), **request)


LOSING = [
    {"op": "delete_property", "property": "Files"},
    {"op": "change_type", "property": "Files", "type": "rich_text"},
]


@pytest.mark.parametrize("change", LOSING)
def test_update_schema_names_the_files_notion_hosts_it_would_lose(
    hosted: Daemon, fake: FakeNotion, change: dict
) -> None:
    answer = schema(hosted, change, op="update_schema")

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "update_schema_destructive" in answer["error"]
    assert "kept.txt" in answer["error"] and "1 page" in answer["error"], answer
    assert fake.patches() == []


@pytest.mark.parametrize("change", LOSING)
def test_update_schema_destructive_names_what_it_lost_and_has_no_revert(
    hosted: Daemon, fake: FakeNotion, change: dict
) -> None:
    dry = schema(hosted, change, dry_run=True)
    assert dry["ok"] is True and dry["dry_run"] is True, dry
    assert dry["lost_files"] == {"Files": {"page_count": 1, "pages": [{"page_id": P1, "files": ["kept.txt"]}]}}, dry
    assert fake.patches() == []

    done = schema(hosted, change)

    assert done["ok"] is True, done
    assert done["lost_files"] == {"Files": {"page_count": 1, "pages": [{"page_id": P1, "files": ["kept.txt"]}]}}
    assert done["collection"] == "example_db"
    assert len(fake.patches()) == 1
    refused = hosted.call(op="revert", profile="owner", write_id=done["write_id"])
    assert refused["code"] == "invalid_value" and "kept.txt" in refused["error"], refused
    assert "does not say" not in refused["error"], refused
    # They are named where the row does not say what the change did, too.
    hosted.spoiled(done["write_id"])
    unsaid = hosted.call(op="revert", profile="owner", write_id=done["write_id"])
    assert "cannot be read in its journal row" in unsaid["error"], unsaid
    assert "attached again by hand: Files: 1 page" in unsaid["error"], unsaid
    assert len(fake.patches()) == 1


@pytest.mark.parametrize("spoiled", [
    [1], "text", {"Files": 5}, {"Files": "text"}, {"Files": ["text"]},
    {"Files": [{"files": ["kept.txt"]}]}, {"Files": [{"page_id": P1}]},
    {"Files": [{"page_id": P1, "files": "kept.txt"}]},
    {"Files": [{"page_id": P1, "files": [5]}]},
], ids=["a list", "a text", "pages that are a number", "pages that are a text",
        "a page that is a text", "no page id", "no files", "files that are a text",
        "a name that is a number"])
def test_files_a_change_lost_that_its_row_does_not_name_are_said_to_be_lost(
    hosted: Daemon, fake: FakeNotion, spoiled: object
) -> None:
    done = schema(hosted, LOSING[0])
    held = json.loads(hosted.writes()[-1]["before_json"])
    with hosted.conn:
        hosted.conn.execute("UPDATE writes SET before_json = ? WHERE id = ?", (
            json.dumps({**held, "lost_files": {"Other": held["lost_files"]["Files"], **spoiled}
                        if isinstance(spoiled, dict) else spoiled}), done["write_id"]))

    refused = hosted.call(op="revert", profile="owner", write_id=done["write_id"])

    assert refused["code"] == "invalid_value", refused
    assert "deleted a property" in refused["error"], refused
    assert "files Notion hosted, and its journal row does not say which" in refused["error"], refused
    # What can be read of them is named.
    assert ("Other: 1 page" in refused["error"]) is isinstance(spoiled, dict), refused


@pytest.mark.parametrize("change", LOSING)
def test_a_files_property_named_by_its_id_loses_its_files_too(
    hosted: Daemon, fake: FakeNotion, change: dict
) -> None:
    by_id = {**change, "property": "efil"}

    refused = schema(hosted, by_id, op="update_schema")
    dry = schema(hosted, by_id, dry_run=True)

    assert refused["code"] == "invalid_value" and "kept.txt" in refused["error"], refused
    assert dry["lost_files"] == {"Files": {
        "page_count": 1, "pages": [{"page_id": P1, "files": ["kept.txt"]}]}}, dry
    assert fake.patches() == []


def test_a_file_notion_hosts_the_database_has_not_read_yet_is_named(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The sync's database may be behind Notion: the files are read live."""
    assert daemon.props(P1)["efil"]["files"] == []
    fake.page(P1)["properties"]["Files"]["files"] = [HOSTED]

    answer = schema(daemon, LOSING[0], op="update_schema")

    assert answer["code"] == "invalid_value" and "kept.txt" in answer["error"], answer


def test_a_schema_change_that_loses_only_links_names_nothing(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.page(P1)["properties"]["Files"]["files"] = [external(BRIEF)]

    answer = schema(daemon, LOSING[0])

    assert answer["ok"] is True, answer
    assert answer["lost_files"] == {}


@pytest.mark.parametrize("breaks", ["server_error", "incomplete"])
def test_a_schema_change_whose_files_are_not_read_writes_nothing(
    hosted: Daemon, fake: FakeNotion, breaks: str
) -> None:
    """Fail closed: unless every page holding files is read, nothing is lost unnamed."""
    if breaks == "server_error":
        fake.fail(rf"/v1/data_sources/{DS_MAIN}/query", 500, times=50, method="POST")
    else:
        fake.limit_results(DS_MAIN, 0)

    answer = schema(hosted, LOSING[0])

    assert answer["ok"] is False and answer["code"] == "notion_error", answer
    assert fake.patches() == []


MANY = LOST_PAGES_SHOWN + 3


@pytest.fixture
def crowded(short_dir: Path, fake: FakeNotion) -> Iterator[Daemon]:
    """The daemon over more pages holding a file Notion hosts than an answer names."""
    fake.add_source(DS_MAIN, {"title": [], "properties": main_schema()})
    for n in range(1, MANY + 1):
        page = main_page(n)
        page["properties"]["Files"]["files"] = [HOSTED]
        fake.put_page(DS_MAIN, page)
    d = Daemon(short_dir, fake)
    yield d
    d.close()


def journalled(d: Daemon, write_id: int) -> list[str]:
    row = d.conn.execute("SELECT before_json FROM writes WHERE id = ?", (write_id,)).fetchone()
    return sorted(p["page_id"] for p in json.loads(row[0])["lost_files"]["Files"])


@pytest.mark.parametrize("dry_run", [True, False])
def test_the_answer_names_the_first_pages_and_counts_all_the_journal_keeps(
    crowded: Daemon, dry_run: bool
) -> None:
    answer = schema(crowded, LOSING[0], dry_run=dry_run)

    assert answer["ok"] is True, answer
    lost = answer["lost_files"]["Files"]
    assert lost["page_count"] == MANY and len(lost["pages"]) == LOST_PAGES_SHOWN, lost
    every = sorted(page_id(n) for n in range(1, MANY + 1))
    assert {p["page_id"] for p in lost["pages"]} < set(every)
    assert journalled(crowded, answer["write_id"]) == every


def test_the_refusals_name_the_first_pages_and_count_all(crowded: Daemon) -> None:
    refused = schema(crowded, LOSING[0], op="update_schema")
    done = schema(crowded, LOSING[0])
    assert done["ok"] is True, done
    unreverted = crowded.call(op="revert", profile="owner", write_id=done["write_id"])

    for answer in (refused, unreverted):
        assert answer["code"] == "invalid_value", answer
        assert f"{MANY} pages" in answer["error"], answer
        assert answer["error"].count("'kept.txt'") == LOST_PAGES_SHOWN, answer
        assert f"{MANY - LOST_PAGES_SHOWN} more" in answer["error"], answer


def queries(fake: FakeNotion) -> list[str]:
    return [path for method, path, _, _ in fake.requests
            if method == "POST" and "/query" in path]


@pytest.mark.parametrize("op", ["update_schema", "update_schema_destructive"])
@pytest.mark.parametrize("changes, said", [
    ([{"op": "change_type", "property": "Files", "type": "files"}], "already"),
    ([{"op": "delete_property", "property": "Files", "force": True}], "force"),
    ([LOSING[0], {"op": "delete_property", "property": "Nowhere"}], "Nowhere"),
])
def test_a_wrong_change_is_refused_before_the_files_are_read(
    hosted: Daemon, fake: FakeNotion, op: str, changes: list, said: str
) -> None:
    hosted.profiles_path.write_text(PROFILES_4)
    before = len(queries(fake))

    answer = hosted.call(op=op, profile="owner", collection="example_db", changes=changes,
                         expected_schema_hash=stored_hash(hosted))

    assert answer["ok"] is False and said in answer["error"], answer
    assert len(queries(fake)) == before
    assert fake.patches() == []


def test_the_files_are_read_of_the_property_the_change_deletes(
    short_dir: Path, fake: FakeNotion
) -> None:
    """A property named as another one's id, given by its own id: the files read are
    those of the property the change deletes, not of the one whose id is its name."""
    properties = {**main_schema(), "efil": _p("zzzz", "efil", "rich_text")}
    fake.add_source(DS_MAIN, {"title": [], "properties": properties})
    page = main_page(1)
    page["properties"]["Files"]["files"] = [HOSTED]
    fake.put_page(DS_MAIN, page)
    d = Daemon(short_dir, fake)
    try:
        before = len(queries(fake))
        answer = schema(d, {"op": "delete_property", "property": "zzzz"})
        assert answer["ok"] is True, answer
        assert answer["lost_files"] == {}
        assert len(queries(fake)) == before
    finally:
        d.close()


LATE: dict[str, Any] = {**HOSTED, "name": "late.txt"}


def named(*files: str) -> dict:
    """`lost_files` of an answer where the one page loses `files`."""
    return {"Files": {"page_count": 1, "pages": [{"page_id": P1, "files": list(files)}]}}


def assert_lost(d: Daemon, answer: dict, *files: str) -> None:
    """The answer and the row of the write done both name `files`, and no others."""
    assert answer["ok"] is True, answer
    assert answer["lost_files"] == (named(*files) if files else {}), answer
    row = d.writes()[-1]
    assert row["state"] == "done", row
    assert json.loads(row["before_json"])["lost_files"] == (
        {"Files": named(*files)["Files"]["pages"]} if files else {}), row


def files_become(fake: FakeNotion, *files: dict) -> None:
    fake.page(P1)["properties"]["Files"]["files"] = list(files)


@pytest.mark.parametrize("change", LOSING)
def test_a_file_uploaded_while_the_request_waits_is_named_with_the_others(
    hosted: Daemon, fake: FakeNotion, change: dict
) -> None:
    _wait_out(fake, "PATCH", lambda: files_become(fake, HOSTED, LATE))

    answer = schema(hosted, change)

    assert_lost(hosted, answer, "kept.txt", "late.txt")
    assert len(fake.patches()) == 2


def test_a_file_taken_away_while_the_request_waits_is_not_named(
    hosted: Daemon, fake: FakeNotion
) -> None:
    _wait_out(fake, "PATCH", lambda: files_become(fake))

    answer = schema(hosted, LOSING[0])

    assert_lost(hosted, answer)
    assert len(fake.patches()) == 2


def test_the_files_named_are_those_of_the_last_look(hosted: Daemon, fake: FakeNotion) -> None:
    _wait_out(fake, "PATCH", lambda: files_become(fake, HOSTED, LATE))
    _wait_out(fake, "PATCH", lambda: files_become(fake, LATE))

    answer = schema(hosted, LOSING[0])

    assert_lost(hosted, answer, "late.txt")
    assert len(fake.patches()) == 3


def test_the_files_are_named_after_a_wait_and_a_lost_answer(
    hosted: Daemon, fake: FakeNotion
) -> None:
    _wait_out(fake, "PATCH", lambda: files_become(fake, HOSTED, LATE))
    _wait_out(fake, "PATCH", status=502, applied=True)

    answer = schema(hosted, LOSING[0])

    assert_lost(hosted, answer, "kept.txt", "late.txt")
    assert len(fake.patches()) == 2


def test_a_schema_change_whose_files_are_not_read_again_is_not_sent_again(
    hosted: Daemon, fake: FakeNotion
) -> None:
    _wait_out(fake, "PATCH", lambda: fake.fail(
        rf"/v1/data_sources/{DS_MAIN}/query", 500, times=50, method="POST"))

    answer = schema(hosted, LOSING[0])

    _assert_failed(hosted, answer, "notion_error")
    assert len(fake.patches()) == 1
    assert "Files" in fake.source(DS_MAIN)["properties"]


@pytest.mark.parametrize("waits", [0, 1])
def test_the_files_are_read_once_before_each_request(
    hosted: Daemon, fake: FakeNotion, waits: int
) -> None:
    for _ in range(waits):
        _wait_out(fake, "PATCH")

    answer = schema(hosted, LOSING[0])

    assert_lost(hosted, answer, "kept.txt")
    asked = [m for m, _p, _b, _h in hosted.requests()]
    # The schema, the files, the schema again, the change; then the schema read into Trove.
    assert asked == ["GET", "POST", "GET", "PATCH"] * (waits + 1) + ["GET"]


def test_a_dry_run_that_loses_files_reads_the_schema_once(
    hosted: Daemon, fake: FakeNotion
) -> None:
    assert schema(hosted, LOSING[0], dry_run=True)["ok"] is True

    assert [m for m, _p, _b, _h in hosted.requests()] == ["GET", "POST"]


def _as_the_rows_are_read(fake: FakeNotion, then: Callable[[], object], *, nth: int = 1) -> None:
    """`then` as Notion is asked for the rows for the `nth` time from now."""
    seen = [0]

    def hook() -> None:
        if fake.requests[-1][1].endswith("/query"):
            seen[0] += 1
            if seen[0] == nth:
                then()

    fake.slow("POST", hook)


def _an_option_is_added(fake: FakeNotion) -> None:
    fake.source(DS_MAIN)["properties"]["Status"]["select"]["options"].append(
        {"id": "opt-new", "name": "Added in Notion", "color": "red"})


def _options(fake: FakeNotion) -> list[str]:
    return [o["name"] for o in fake.source(DS_MAIN)["properties"]["Status"]["select"]["options"]]


def _losing_with_an_option(d: Daemon, change: dict) -> dict:
    """The call loses the files of a property and sends the options of a select, whole."""
    d.profiles_path.write_text(PROFILES_4)
    return d.call(op="update_schema_destructive", profile="owner", collection="example_db",
                  changes=[change, {"op": "remove_options", "property": "Status",
                                    "options": ["Beta"]}],
                  expected_schema_hash=stored_hash(d))


@pytest.mark.parametrize("change", LOSING)
def test_an_option_added_while_the_files_are_read_is_not_taken_away(
    hosted: Daemon, fake: FakeNotion, change: dict
) -> None:
    """The options of a select go as the complete list: the schema is what is read last."""
    _as_the_rows_are_read(fake, lambda: _an_option_is_added(fake))

    answer = _losing_with_an_option(hosted, change)

    assert _options(fake) == ["Alpha", "Beta", "Added in Notion"], answer
    assert answer["code"] == "version_conflict" and "Status" in answer["error"], answer
    assert fake.patches() == []
    row = hosted.writes()[-1]
    assert (row["state"], row["reason"]) == ("refused", "version_conflict"), row


def test_an_option_added_while_the_files_are_read_again_is_not_taken_away(
    hosted: Daemon, fake: FakeNotion
) -> None:
    """The request waited to be sent again, and the files are read anew before it is."""
    _wait_out(fake, "PATCH")
    _as_the_rows_are_read(fake, lambda: _an_option_is_added(fake), nth=2)

    answer = _losing_with_an_option(hosted, LOSING[0])

    assert _options(fake) == ["Alpha", "Beta", "Added in Notion"], answer
    _assert_failed(hosted, answer, "version_conflict")
    assert len(fake.patches()) == 1


def test_a_files_property_deleted_while_the_request_waits_is_a_version_conflict(
    hosted: Daemon, fake: FakeNotion
) -> None:
    """The schema is read before the files too: a query by a property gone is refused."""
    _wait_out(fake, "PATCH", lambda: fake.source(DS_MAIN)["properties"].pop("Files"))

    answer = schema(hosted, LOSING[0])

    _assert_failed(hosted, answer, "version_conflict")
    assert "Files" in answer["error"], answer
    assert len(fake.patches()) == 1


# -- an icon or a cover Notion hosts -------------------------------------------

HOSTED_IMAGE: dict[str, Any] = {"type": "file", "file": {
    "url": "https://hosted.example.test/icon.png?signature=y",
    "expiry_time": "2026-12-03T10:00:00.000Z"}}
SIGNED = HOSTED_IMAGE["file"]["url"]


def journal(d: Daemon, write_id: int) -> str:
    return json.dumps(list(d.conn.execute(
        "SELECT before_json, after_json FROM writes WHERE id = ?", (write_id,)).fetchone()))


@pytest.mark.parametrize("dry_run", [False, True])
def test_an_icon_notion_hosts_is_kept_without_its_link(
    daemon: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    fake.page(P1)["icon"] = HOSTED_IMAGE
    answer = daemon.call(op="update_page_destructive", profile="editor", page_id=P1,
                         expected_version=daemon.version(P1), icon="🌱", dry_run=dry_run)

    assert answer["ok"] is True, answer
    kept = json.loads(json.loads(journal(daemon, answer["write_id"]))[0])
    assert kept["icon"] == {"type": "file", "file": {}}
    assert SIGNED not in json.dumps(answer) + journal(daemon, answer["write_id"])


@pytest.mark.parametrize("dry_run", [False, True])
def test_update_page_does_not_replace_an_icon_notion_hosts(
    daemon: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    """No link puts an icon Notion hosts back: update_page refuses to replace it
    and names update_page_destructive."""
    fake.page(P1)["icon"] = HOSTED_IMAGE
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         icon="🌱", dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "icon" in answer["error"] and "update_page_destructive" in answer["error"]
    assert fake.patches() == []
    assert fake.page(P1)["icon"] == HOSTED_IMAGE


def test_update_page_names_the_icon_with_the_files_it_would_lose(
    hosted: Daemon, fake: FakeNotion
) -> None:
    fake.page(P1)["icon"] = HOSTED_IMAGE
    answer = hosted.call(profile="editor", page_id=P1, expected_version=hosted.version(P1),
                         properties={"Files": [BRIEF]}, icon="🌱")

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "kept.txt" in answer["error"] and "icon" in answer["error"], answer
    assert fake.patches() == []


@pytest.mark.parametrize("icon", [
    {"type": "emoji", "emoji": "🌵"},
    {"type": "external", "external": {"url": "https://example.test/icon.png"}},
    None,
])
def test_update_page_replaces_an_icon_that_no_file_of_notion_holds(
    daemon: Daemon, fake: FakeNotion, icon: dict | None
) -> None:
    fake.page(P1)["icon"] = icon
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         icon="🌱")

    assert answer["ok"] is True, answer
    assert fake.patches() == [(f"/v1/pages/{P1}", {"icon": {"type": "emoji", "emoji": "🌱"}})]


@pytest.mark.parametrize("icon", [
    {"type": "emoji", "emoji": "🌵"},
    {"type": "external", "external": {"url": "https://example.test/icon.png"}},
])
def test_update_page_destructive_over_an_icon_that_is_no_hosted_file_is_refused(
    daemon: Daemon, fake: FakeNotion, icon: dict
) -> None:
    fake.page(P1)["icon"] = icon
    answer = daemon.call(op="update_page_destructive", profile="editor", page_id=P1,
                         expected_version=daemon.version(P1), icon="🌱")

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "loses nothing" in answer["error"], answer
    assert fake.patches() == []


def test_update_page_keeps_an_icon_notion_hosts_when_it_writes_no_icon(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.page(P1)["icon"] = HOSTED_IMAGE
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Files": [BRIEF]})

    assert answer["ok"] is True, answer
    assert "icon" not in fake.patches()[0][1]


def _badge(badge: int, signed: str, dashed: bool = True) -> dict:
    own = f"00000000-0000-4000-8000-0000000000e{badge}"
    return {"type": "custom_emoji", "custom_emoji": {
        "id": own if dashed else own.replace("-", ""), "name": "badge",
        "url": f"https://example.test/badge.png?signature={signed}"}}


@pytest.mark.parametrize("badge, dashed, goes",
                         [(1, True, True), (1, False, True), (2, True, False)],
                         ids=["the same, its link signed anew", "its id without dashes",
                              "another"])
def test_a_custom_emoji_is_told_by_its_id_when_a_revert_is_reverted(
    daemon: Daemon, fake: FakeNotion, badge: int, dashed: bool, goes: bool
) -> None:
    fake.page(P1)["icon"] = _badge(1, "first")
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       icon="🌱")
    assert done["ok"] is True, done
    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"])
    assert back["ok"] is True, back
    fake.page(P1)["icon"] = _badge(badge, "second", dashed)

    again = daemon.call(op="revert", profile="editor", write_id=back["write_id"])

    assert again["ok"] is goes, again
    if not goes:
        assert again["code"] == "version_conflict" and "icon" in again["error"], again


def test_revert_of_a_write_that_replaced_an_icon_notion_hosts_is_refused(
    daemon: Daemon, fake: FakeNotion
) -> None:
    fake.page(P1)["icon"] = HOSTED_IMAGE
    done = daemon.call(op="update_page_destructive", profile="editor", page_id=P1,
                       expected_version=daemon.version(P1), icon="🌱")
    assert done["ok"] is True, done
    assert fake.patches() == [(f"/v1/pages/{P1}", {"icon": {"type": "emoji", "emoji": "🌱"}})]

    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert back["ok"] is False and back["code"] == "invalid_value", back
    assert "icon" in back["error"] and "by hand" in back["error"], back
    assert len(fake.patches()) == 1


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("before", [None, {"type": "emoji", "emoji": "🌵"}],
                         ids=["none", "emoji"])
def test_revert_keeps_an_icon_uploaded_after_the_write(
    daemon: Daemon, fake: FakeNotion, before: dict | None, dry_run: bool
) -> None:
    """No link puts such an icon back: neither another icon nor none is written over it."""
    fake.page(P1)["icon"] = before
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       icon="🌱")
    assert done["ok"] is True, done
    fake.page(P1)["icon"] = HOSTED_IMAGE

    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"],
                       dry_run=dry_run)

    assert back["ok"] is False and back["code"] == "version_conflict", back
    assert "icon" in back["error"], back
    assert len(fake.patches()) == 1
    assert fake.page(P1)["icon"] == HOSTED_IMAGE
    assert daemon.writes()[-1]["state"] == "refused"


def test_revert_of_a_write_of_no_icon_leaves_an_uploaded_one(
    daemon: Daemon, fake: FakeNotion
) -> None:
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       properties={"Amount": 5})
    fake.page(P1)["icon"] = HOSTED_IMAGE

    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert back["ok"] is True, back
    assert fake.page(P1)["icon"] == HOSTED_IMAGE


@pytest.fixture
def owner(daemon: Daemon) -> Daemon:
    daemon.profiles_path.write_text(PROFILES_4)
    return daemon


@pytest.mark.parametrize("dry_run", [False, True])
def test_a_database_icon_and_cover_notion_hosts_are_shown_without_their_link(
    owner: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    database = fake.database(database_of(DS_MAIN))
    database["icon"], database["cover"] = HOSTED_IMAGE, HOSTED_IMAGE
    answer = owner.call(op="update_database", profile="owner", collection="example_db",
                        icon="🗂", cover=BRIEF["url"], dry_run=dry_run)

    assert answer["ok"] is True, answer
    before = json.loads(json.loads(journal(owner, answer["write_id"]))[0])
    assert before == {"icon": {"type": "file", "file": {}}, "cover": {"type": "file", "file": {}}}
    if not dry_run:
        assert answer["diff"]["cover"] == [None, BRIEF["url"]]
    assert SIGNED not in json.dumps(answer) + journal(owner, answer["write_id"])


def test_a_database_read_with_a_cover_notion_hosts_shows_no_link(
    owner: Daemon, fake: FakeNotion
) -> None:
    fake.database(database_of(DS_MAIN))["cover"] = HOSTED_IMAGE
    answer = owner.call(op="update_database", profile="owner", collection="example_db",
                        title="Examples")

    assert answer["ok"] is True, answer
    assert answer["database"]["cover"] is None
    assert SIGNED not in json.dumps(answer) + journal(owner, answer["write_id"])


def test_revert_of_a_database_write_that_replaced_an_image_notion_hosts_is_refused(
    owner: Daemon, fake: FakeNotion
) -> None:
    fake.database(database_of(DS_MAIN))["cover"] = HOSTED_IMAGE
    done = owner.call(op="update_database", profile="owner", collection="example_db",
                      cover=BRIEF["url"])
    assert done["ok"] is True, done
    sent = len(fake.patches())

    back = owner.call(op="revert", profile="owner", write_id=done["write_id"])

    assert back["ok"] is False and back["code"] == "invalid_value", back
    assert "cover" in back["error"] and "by hand" in back["error"], back
    assert len(fake.patches()) == sent


@pytest.mark.parametrize("dry_run", [False, True])
def test_set_icon_keeps_an_icon_notion_hosts_without_its_link(
    owner: Daemon, fake: FakeNotion, dry_run: bool
) -> None:
    fake.source(DS_MAIN)["icon"] = HOSTED_IMAGE
    answer = schema(owner, {"op": "set_icon", "icon": "🧪"}, op="update_schema",
                    dry_run=dry_run)

    assert answer["ok"] is True, answer
    before = json.loads(json.loads(journal(owner, answer["write_id"]))[0])
    assert before["icon"] == {"type": "file", "file": {}}
    assert SIGNED not in json.dumps(answer) + journal(owner, answer["write_id"])


def test_revert_of_set_icon_over_an_icon_notion_hosts_is_refused(
    owner: Daemon, fake: FakeNotion
) -> None:
    fake.source(DS_MAIN)["icon"] = HOSTED_IMAGE
    done = schema(owner, {"op": "set_icon", "icon": "🧪"}, op="update_schema")
    assert done["ok"] is True, done
    sent = len(fake.patches())

    back = owner.call(op="revert", profile="owner", write_id=done["write_id"])

    assert back["ok"] is False and back["code"] == "invalid_value", back
    assert "icon" in back["error"] and "by hand" in back["error"], back
    assert len(fake.patches()) == sent


# -- a file object is a link only as `external` --------------------------------

LATER: dict[str, Any] = {"name": "later.bin", "type": "notion_hosted_v2", "notion_hosted_v2": {
    "url": "https://hosted.example.test/later.bin?signature=z"}}


@pytest.mark.parametrize("icon", [
    {"type": "file_upload", "file_upload": {"id": "00000000-0000-4000-8000-0000000000f1"}},
    {"type": "notion_hosted_v2", "notion_hosted_v2": {"url": SIGNED}},
])
def test_revert_over_an_icon_of_any_type_but_a_link_is_refused(
    daemon: Daemon, fake: FakeNotion, icon: dict
) -> None:
    fake.page(P1)["icon"] = icon
    done = daemon.call(op="update_page_destructive", profile="editor", page_id=P1,
                       expected_version=daemon.version(P1), icon="🌱")
    assert done["ok"] is True, done
    assert SIGNED not in json.dumps(done) + journal(daemon, done["write_id"])

    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert back["ok"] is False and back["code"] == "invalid_value", back
    assert "icon" in back["error"] and "by hand" in back["error"], back
    assert len(fake.patches()) == 1


@pytest.mark.parametrize("icon", [
    {"type": "emoji", "emoji": "🌵"},
    {"type": "custom_emoji", "custom_emoji": {
        "id": "00000000-0000-4000-8000-0000000000e1", "name": "badge",
        "url": "https://example.test/badge.png"}},
])
def test_revert_puts_back_an_icon_that_is_no_file(
    daemon: Daemon, fake: FakeNotion, icon: dict
) -> None:
    fake.page(P1)["icon"] = icon
    done = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                       icon="🌱")
    assert done["ok"] is True, done

    back = daemon.call(op="revert", profile="editor", write_id=done["write_id"])

    assert back["ok"] is True, back
    assert fake.patches()[-1][1] == {"icon": icon}


def test_a_file_of_a_type_notion_adds_later_is_one_notion_hosts(
    short_dir: Path, fake: FakeNotion
) -> None:
    fake.add_source(DS_MAIN, {"title": [], "properties": main_schema()})
    page = main_page(1, link=[T11])
    page["properties"]["Files"]["files"] = [LATER]
    fake.put_page(DS_MAIN, page)
    d = Daemon(short_dir, fake)
    try:
        refused = update(d, [BRIEF])
        assert refused["ok"] is False and "later.bin" in refused["error"], refused
        done = d.call(op="update_page_destructive", profile="editor", page_id=P1,
                      expected_version=d.version(P1), properties={"Files": [BRIEF]})
        assert done["ok"] is True, done
        assert done["diff"]["Files"][0] == [{"name": "later.bin", "url": None}]
        signed = LATER["notion_hosted_v2"]["url"]
        assert signed not in json.dumps(done) + journal(d, done["write_id"])
    finally:
        d.close()


def test_a_page_a_template_fills_with_a_file_notion_hosts_shows_no_link(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = fake._create_page

    def from_template(body: object) -> dict:
        page = made(body)
        fake._pages[page["id"]]["properties"]["Files"]["files"] = [HOSTED]
        page["properties"]["Files"]["files"] = [HOSTED]
        return page

    monkeypatch.setattr(fake, "_create_page", from_template)
    answer = daemon.call(op="create_page", profile="editor",
                         parent={"collection": "example_db"},
                         properties={"Name": "From the template"}, template="default")

    assert answer["ok"] is True, answer
    assert answer["page"]["Files"] == [{"name": "kept.txt", "url": None}]
    assert HOSTED["file"]["url"] not in json.dumps(answer) + journal(daemon, answer["write_id"])


# -- rows of the journal written before it kept no signed link ------------------


def _sign_again(d: Daemon, write_id: int, column: str, fix: object) -> None:
    """Make a row as a daemon before this fix wrote it: `fix` puts the signed
    link back into the stored JSON."""
    row = d.conn.execute(f"SELECT {column} FROM writes WHERE id = ?", (write_id,)).fetchone()
    value = json.loads(row[0])
    fix(value)  # type: ignore[operator]
    d.conn.execute(f"UPDATE writes SET {column} = ? WHERE id = ?",
                   (json.dumps(value), write_id))
    d.conn.commit()


def _rows(d: Daemon) -> list[tuple]:
    return [tuple(r) for r in d.conn.execute(
        "SELECT id, before_json, after_json FROM writes ORDER BY id")]


def test_old_rows_lose_the_signed_link_once_and_keep_the_rest(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A row an older daemon wrote keeps the signed link of a file Notion hosts
    in its before and after; the scrub leaves it as a write keeps it now: the
    file's name and type, a link written as external untouched. A second scrub,
    as after a stop half way, changes nothing. Its revert is still refused."""
    hosted = daemon
    done = update(hosted, [BRIEF])
    assert done["ok"] is True, done
    wid = done["write_id"]
    kept_now = _rows(hosted)

    def files_back(value: dict) -> None:
        value["properties"]["efil"]["files"] = [HOSTED, external(PLAN)]

    def icon_back(value: dict) -> None:
        value["icon"] = HOSTED_IMAGE

    _sign_again(hosted, wid, "before_json", files_back)
    _sign_again(hosted, wid, "after_json", icon_back)
    assert HOSTED["file"]["url"] in json.dumps(_rows(hosted))

    changed = write_journal.scrub_signed_links(hosted.conn)

    rows = _rows(hosted)
    assert changed == 1
    assert HOSTED["file"]["url"] not in json.dumps(rows) and SIGNED not in json.dumps(rows)
    before = json.loads(rows[0][1])
    assert before["properties"]["efil"]["files"] == [
        {"name": "kept.txt", "type": "file", "file": {}}, external(PLAN)]
    assert json.loads(rows[0][2])["icon"] == {"type": "file", "file": {}}
    assert json.loads(rows[0][2])["properties"] == json.loads(kept_now[0][2])["properties"]

    assert write_journal.scrub_signed_links(hosted.conn) == 0
    assert _rows(hosted) == rows

    sent = len(fake.patches())
    back = hosted.call(op="revert", profile="editor", write_id=wid)
    assert back["ok"] is False and back["code"] == "api_unsupported", back
    assert "kept.txt" in back["error"]
    assert len(fake.patches()) == sent


def test_an_old_database_row_loses_the_signed_link_of_its_image(
    owner: Daemon, fake: FakeNotion
) -> None:
    fake.database(database_of(DS_MAIN))["cover"] = HOSTED_IMAGE
    done = owner.call(op="update_database", profile="owner", collection="example_db",
                      cover=BRIEF["url"])
    assert done["ok"] is True, done

    def cover_back(value: dict) -> None:
        value["cover"] = HOSTED_IMAGE

    _sign_again(owner, done["write_id"], "before_json", cover_back)

    assert write_journal.scrub_signed_links(owner.conn) == 1

    assert SIGNED not in journal(owner, done["write_id"])
    back = owner.call(op="revert", profile="owner", write_id=done["write_id"])
    assert back["ok"] is False and "cover" in back["error"], back


def test_a_scrub_reads_only_the_rows_written_since_the_last(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """The scrub marks the last row it went through: the rows before it are
    not read again at the next start, a row written after it is (one an older
    daemon wrote after a downgrade)."""
    first = update(daemon, [BRIEF])
    assert first["ok"] is True, first

    def files_back(value: dict) -> None:
        value["properties"]["efil"]["files"] = [HOSTED]

    _sign_again(daemon, first["write_id"], "before_json", files_back)
    assert write_journal.scrub_signed_links(daemon.conn) == 1
    assert daemon.conn.execute(
        "SELECT value FROM sync_meta WHERE key = ?",
        (write_journal.SCRUBBED_THROUGH,)).fetchone()[0] == str(first["write_id"])

    second = update(daemon, [PLAN])
    assert second["ok"] is True, second
    _sign_again(daemon, second["write_id"], "before_json", files_back)
    _sign_again(daemon, first["write_id"], "before_json", files_back)

    assert write_journal.scrub_signed_links(daemon.conn) == 1
    assert HOSTED["file"]["url"] not in journal(daemon, second["write_id"])
    assert HOSTED["file"]["url"] in journal(daemon, first["write_id"])


@pytest.mark.parametrize("mark", ["soon", "", "1.5", "9" * 20, "9" * 5000, "-1", "-" + "9" * 20,
                                  str(write_journal.ROW_ID_MAX), "2"],
                         ids=["a word", "nothing", "a fraction", "no row id", "too long",
                              "below 0", "far below 0", "the largest id", "past the last row"])
def test_a_scrub_whose_mark_is_no_id_of_a_row_goes_from_the_first(
    daemon: Daemon, fake: FakeNotion, mark: str
) -> None:
    """A daemon would start on it no more; and it marks anew what it went through."""
    done = update(daemon, [BRIEF])
    assert done["ok"] is True, done

    def files_back(value: dict) -> None:
        value["properties"]["efil"]["files"] = [HOSTED]

    _sign_again(daemon, done["write_id"], "before_json", files_back)
    with daemon.conn:
        db.set_meta(daemon.conn, write_journal.SCRUBBED_THROUGH, mark, db.utc_now())

    assert write_journal.scrub_signed_links(daemon.conn) == 1

    assert HOSTED["file"]["url"] not in journal(daemon, done["write_id"])
    assert daemon.conn.execute(
        "SELECT value FROM sync_meta WHERE key = ?",
        (write_journal.SCRUBBED_THROUGH,)).fetchone()[0] == str(done["write_id"])


@pytest.mark.parametrize("mark", ["-1", "0", "7"])
def test_a_scrub_of_a_journal_with_no_row_ends(daemon: Daemon, mark: str) -> None:
    with daemon.conn:
        db.set_meta(daemon.conn, write_journal.SCRUBBED_THROUGH, mark, db.utc_now())

    assert write_journal.scrub_signed_links(daemon.conn) == 0


def test_after_a_scrub_a_revert_of_links_and_of_an_emoji_goes_as_before(
    daemon: Daemon, fake: FakeNotion
) -> None:
    assert update(daemon, [BRIEF, PLAN])["ok"] is True
    links = update(daemon, [PLAN])
    assert links["ok"] is True, links
    fake.page(P1)["icon"] = {"type": "emoji", "emoji": "🌵"}
    emoji = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                        icon="🌱")
    assert emoji["ok"] is True, emoji
    rows = _rows(daemon)

    assert write_journal.scrub_signed_links(daemon.conn) == 0
    assert _rows(daemon) == rows

    back = daemon.call(op="revert", profile="editor", write_id=emoji["write_id"])
    assert back["ok"] is True, back
    assert fake.patches()[-1][1] == {"icon": {"type": "emoji", "emoji": "🌵"}}
    back = daemon.call(op="revert", profile="editor", write_id=links["write_id"])
    assert back["ok"] is True, back
    assert back["page"]["Files"] == [BRIEF, PLAN]


def test_a_scrub_stopped_half_way_goes_on_after_the_last_row_it_scrubbed(
    daemon: Daemon, fake: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = update(daemon, [BRIEF]), update(daemon, [PLAN])
    assert first["ok"] is True and second["ok"] is True, (first, second)

    def files_back(value: dict) -> None:
        value["properties"]["efil"]["files"] = [HOSTED]

    for done in (first, second):
        _sign_again(daemon, done["write_id"], "before_json", files_back)
    strip, calls = strip_record, []
    monkeypatch.setattr(rewrite, "BATCH", 1)

    def broken(value: object) -> object:
        calls.append(value)
        if len(calls) > 2:  # before and after of the first row only
            raise RuntimeError("stopped")
        return strip(value)

    monkeypatch.setattr(write_journal, "strip_record", broken)
    with pytest.raises(RuntimeError):
        write_journal.scrub_signed_links(daemon.conn)
    monkeypatch.setattr(write_journal, "strip_record", strip)

    assert daemon.conn.execute(
        "SELECT value FROM sync_meta WHERE key = ?",
        (write_journal.SCRUBBED_THROUGH,)).fetchone()[0] == str(first["write_id"])
    assert HOSTED["file"]["url"] in journal(daemon, second["write_id"])
    assert write_journal.scrub_signed_links(daemon.conn) == 1
    assert HOSTED["file"]["url"] not in journal(daemon, second["write_id"])


def test_what_the_same_file_is_known_by_stays_in_the_row_and_is_not_answered() -> None:
    kept = {"name": "q3.pdf", "path_hash": "0f", "namesakes": ["1e"]}

    assert strip_record(kept) == kept and answered_after(kept) == {"name": "q3.pdf"}


def test_a_scrub_that_changes_nothing_still_marks_the_last_row(
    daemon: Daemon, fake: FakeNotion
) -> None:
    """A row with only a link written as external is read and left as it is;
    the mark still moves to it, so the next start does not read it again."""
    done = update(daemon, [BRIEF])
    assert done["ok"] is True, done

    assert write_journal.scrub_signed_links(daemon.conn) == 0
    assert daemon.conn.execute(
        "SELECT value FROM sync_meta WHERE key = ?",
        (write_journal.SCRUBBED_THROUGH,)).fetchone()[0] == str(done["write_id"])

    def files_back(value: dict) -> None:
        value["properties"]["efil"]["files"] = [HOSTED]

    _sign_again(daemon, done["write_id"], "before_json", files_back)
    assert write_journal.scrub_signed_links(daemon.conn) == 0
    assert HOSTED["file"]["url"] in journal(daemon, done["write_id"])
