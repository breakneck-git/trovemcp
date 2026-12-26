"""A data source removed or unshared: from the sync's request to the MCP's refusal.

The sync keeps the HTTP status of Notion's answer to the data source itself — GET
or query — in `sync_state.attempt_http`: 403 / 404 sets it, a successful answer of
either clears it, nothing else touches it, and a pass does not reset it when it
begins. The MCP refuses the collection by that status, not by the text of
`attempt_error`, and only for a 404 (removed, or not shared): a 403 (the token lacks
a permission, or the workspace is past a limit) serves the rows as stale, with a
warning that names it. Notion is the fake on 127.0.0.1; the database is the synthetic
one of `db_fixtures`, written further by the sync's own passes. Every id and value
here is invented.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime

import pytest
from db_fixtures import SyncDb, ds_id, page_id, schema, settings_for
from fake_notion import FakeNotion
from support import NOTION_VERSION, client_for

from trove.catalog import Catalog
from trove.errors import CollectionUnavailable
from trove.notion import (
    SOURCE_NOT_FOUND,
    STOPPED,
    NotionClient,
    NotionHTTPError,
    NotionUnavailable,
    RateLimited,
    token_refused,
)
from trove.server import Tools
from trove.sync import passes, write

T1 = "2026-10-18T08:01:00.000Z"
T2 = "2026-10-18T08:02:00.000Z"
T3 = "2026-10-18T08:03:00.000Z"
PROJECTS_DS = ds_id(2)
# How a 404 is told, before what to look at.
NOT_GIVEN = "Notion does not give the data source: Notion answered 404"


@pytest.fixture
def fake() -> Iterator[FakeNotion]:
    with FakeNotion() as fake:
        fake.add_source(PROJECTS_DS, schema("members"))
        yield fake


def incremental(sync: SyncDb, client: NotionClient, at: str) -> None:
    source = sync.sources["members"]
    passes.incremental_pass(sync.conn, client, settings_for(sync.path), source, at)


def full(sync: SyncDb, client: NotionClient, at: str) -> None:
    source = sync.sources["members"]
    passes.full_pass(sync.conn, client, settings_for(sync.path), source, at)


def state(sync: SyncDb) -> dict:
    return dict(sync.conn.execute(
        "SELECT * FROM sync_state WHERE collection = 'members'"
    ).fetchone())


def remove_source(sync: SyncDb, fake: FakeNotion, status: int = 404) -> None:
    """The data source went between passes: the incremental query answers `status`."""
    fake.fail(r"/query$", status, times=1, code="object_not_found")
    with pytest.raises(NotionHTTPError):
        incremental(sync, client_for(fake), T1)


def test_query_refused_marks_the_source_gone(sync, fake, cat) -> None:
    status = 404
    mark = len(fake.requests)
    remove_source(sync, fake, status)

    # An incremental pass asks only by query: GET of the data source is not sent.
    assert [m for m, *_ in fake.requests[mark:]] == ["POST"]
    assert state(sync)["attempt_http"] == status
    with pytest.raises(CollectionUnavailable) as caught:
        cat.answer().load("members")
    assert str(status) in caught.value.reason
    assert cat.answer().load("loans").items


def test_get_refused_marks_the_source_gone(sync, fake, cat) -> None:
    fake.fail(rf"/data_sources/{PROJECTS_DS}$", 404, times=1, code="object_not_found")
    with pytest.raises(NotionHTTPError):
        full(sync, client_for(fake), T1)

    assert state(sync)["attempt_http"] == 404
    with pytest.raises(CollectionUnavailable):
        cat.answer().load("members")


def test_restored_source_is_served_again(sync, fake, cat) -> None:
    remove_source(sync, fake)

    incremental(sync, client_for(fake), T2)

    assert state(sync)["attempt_http"] is None
    assert cat.answer().load("members").items


def test_successful_get_clears_the_mark(sync, fake, cat) -> None:
    remove_source(sync, fake)
    # GET answers, the listing does not: the data source is there again.
    fake.fail(r"/query$", 500, times=10)
    with pytest.raises(NotionUnavailable):
        full(sync, client_for(fake), T2)

    assert state(sync)["attempt_http"] is None
    assert cat.answer().load("members").items


class _Watching(NotionClient):
    """A client that looks at the MCP's answer just before each request about the
    data source is sent."""

    def __init__(self, fake: FakeNotion, cat: Catalog) -> None:
        super().__init__("t", version=NOTION_VERSION, base_url=fake.base_url, sleep=lambda s: None)
        self.cat = cat
        self.seen: list[tuple[str | None, int | None, str]] = []

    def _look(self) -> None:
        answer = self.cat.answer()
        row = answer._state("members")
        try:
            answer.load("members")
            reason = "served"
        except CollectionUnavailable as exc:
            reason = exc.reason
        self.seen.append((row["attempt_error"], row["attempt_http"], reason))

    def get_data_source(self, ds_id: str) -> dict:
        self._look()
        return super().get_data_source(ds_id)

    def query_data_source(self, ds_id: str, **kwargs) -> dict:
        self._look()
        return super().query_data_source(ds_id, **kwargs)


@pytest.mark.parametrize("run", [incremental, full])
def test_refusal_holds_while_the_next_pass_runs(sync, fake, cat, run) -> None:
    remove_source(sync, fake)
    watching = _Watching(fake, cat)

    run(sync, watching, T2)

    # At the first request of the pass the outcome of the attempt before it stands,
    # its error and its status: still a refusal, and its text says why.
    error, http, reason = watching.seen[0]
    assert (error, http) == ("Notion answered 404 (object_not_found)", 404)
    assert reason == f"{NOT_GIVEN} (object_not_found); {SOURCE_NOT_FOUND}"
    # The data source answered: the collection is served again (a full pass over
    # the empty fake has marked its rows gone, so there may be none).
    cat.answer().load("members")


@pytest.mark.parametrize("before", [None, 404])
def test_other_refusals_leave_the_mark(sync, fake, before) -> None:
    if before is not None:
        remove_source(sync, fake, before)
    fake.fail(r"/query$", 400, times=1, code="validation_error")

    with pytest.raises(NotionHTTPError):
        incremental(sync, client_for(fake), T2)

    assert state(sync)["attempt_http"] == before


@pytest.mark.parametrize(
    ("status", "raised"), [(429, RateLimited), (500, NotionUnavailable), (503, NotionUnavailable)]
)
@pytest.mark.parametrize("before", [None, 404])
def test_limits_and_outages_leave_the_mark(sync, fake, cat, status, raised, before) -> None:
    if before is not None:
        remove_source(sync, fake, before)
    fake.fail(r"/query$", status, times=10, retry_after="0")

    with pytest.raises(raised):
        incremental(sync, client_for(fake), T2)

    assert state(sync)["attempt_http"] == before
    if before is None:
        # Notion out of reach: the rows are served, as stale.
        assert cat.answer().load("members").items


def refusal(cat: Catalog) -> str:
    """What `query` on the removed data source is refused with."""
    with pytest.raises(CollectionUnavailable) as caught:
        Tools(cat).query("members")
    return caught.value.reason


def test_the_refusal_names_both_causes_and_what_to_look_at(sync, fake, cat) -> None:
    """Notion answers 404 for a database deleted and for one the integration has no access
    to, and does not say which."""
    remove_source(sync, fake, 404)

    said = refusal(cat)

    for words in ("it is deleted", "or the integration has no access to it", "it is there",
                  "the integration is connected to its database",
                  "the token is of that integration"):
        assert words in said, said
    assert "is gone" not in said


@pytest.mark.parametrize("ask", [
    lambda client: client.get_data_source(PROJECTS_DS),
    lambda client: client.query_data_source(PROJECTS_DS, filter=None),
    lambda client: client.patch_data_source(PROJECTS_DS, {"title": []}),
    lambda client: client.list_templates(PROJECTS_DS),
], ids=["schema", "rows", "write", "templates"])
def test_a_404_of_a_data_source_carries_what_to_look_at(fake, ask) -> None:
    fake.fail("", 404, times=1, code="object_not_found")

    with pytest.raises(NotionHTTPError) as caught:
        ask(client_for(fake))

    assert caught.value.advice == SOURCE_NOT_FOUND


@pytest.mark.parametrize(("status", "ask"), [
    (404, lambda client: client.get_page(page_id(1))),
    (404, lambda client: client.block_children(page_id(1))),
    (404, lambda client: client.patch_page(page_id(1), {"in_trash": True})),
    (403, lambda client: client.get_data_source(PROJECTS_DS)),
], ids=["page", "blocks", "write of a page", "403"])
def test_another_refusal_does_not_carry_it(fake, status, ask) -> None:
    fake.fail("", status, times=1, code="object_not_found")

    with pytest.raises(NotionHTTPError) as caught:
        ask(client_for(fake))

    assert (caught.value.status, caught.value.advice) == (status, None)


def test_refusal_quotes_the_refusal_once_with_its_code(sync, fake, cat) -> None:
    remove_source(sync, fake, 404)

    assert refusal(cat) == f"{NOT_GIVEN} (object_not_found); {SOURCE_NOT_FOUND}"


@pytest.mark.parametrize(("later", "raised"), [(503, NotionUnavailable), (429, RateLimited)])
def test_a_later_failure_follows_the_cause_of_the_refusal(
    sync, fake, cat, later, raised
) -> None:
    status = 404
    remove_source(sync, fake, status)
    fake.fail(r"/query$", later, times=10, retry_after="0")
    with pytest.raises(raised):
        incremental(sync, client_for(fake), T2)
    error = state(sync)["attempt_error"]

    assert refusal(cat) == (
        f"{NOT_GIVEN}; {SOURCE_NOT_FOUND}; "
        f"the last sync attempt failed: {error}"
    )


def test_a_token_refused_since_says_what_to_do_after_the_cause(sync, fake, cat) -> None:
    remove_source(sync, fake, 404)
    fake.fail(r"/query$", 401, times=1, code="unauthorized")
    with pytest.raises(NotionHTTPError):
        incremental(sync, client_for(fake), T2)

    assert refusal(cat) == (
        f"{NOT_GIVEN}; {SOURCE_NOT_FOUND}; the last sync attempt failed: "
        f"Notion answered 401 (unauthorized); {token_refused('TROVE_NOTION_TOKEN')}"
    )


def test_another_status_in_the_error_is_not_the_cause(sync, fake, cat) -> None:
    remove_source(sync, fake, 403)
    write.record_source_http(sync.conn, "members", 404)

    assert refusal(cat) == (
        f"{NOT_GIVEN}; {SOURCE_NOT_FOUND}; "
        "the last sync attempt failed: Notion answered 403 (object_not_found)"
    )


def test_refusal_with_no_error_of_an_attempt_names_the_status(sync, fake, cat) -> None:
    remove_source(sync, fake)
    # As a pass leaves the row when it begins.
    write.record_attempt(sync.conn, "members", "incremental", T2, None)

    assert refusal(cat) == f"{NOT_GIVEN}; {SOURCE_NOT_FOUND}"


def test_an_empty_error_of_an_attempt_adds_nothing(sync, fake, cat) -> None:
    remove_source(sync, fake)
    write.record_attempt(sync.conn, "members", "incremental", T2, "")

    assert refusal(cat) == f"{NOT_GIVEN}; {SOURCE_NOT_FOUND}"


def test_a_stop_after_the_refusal_is_not_called_a_failure(sync, fake, cat) -> None:
    remove_source(sync, fake)
    write.record_attempt(sync.conn, "members", "incremental", T2, STOPPED)

    assert refusal(cat) == f"{NOT_GIVEN} (object_not_found); {SOURCE_NOT_FOUND}"


def test_a_stop_of_the_pass_after_the_refusal_is_said_and_not_called_a_failure(
    sync, fake, cat
) -> None:
    """The pass began anew, with no error kept, and the daemon was stopped in it."""
    remove_source(sync, fake)
    for error in (None, STOPPED):
        write.record_attempt(sync.conn, "members", "incremental", T2, error)

    assert refusal(cat) == f"{NOT_GIVEN}; {SOURCE_NOT_FOUND}; {STOPPED}"


def _served(cat: Catalog) -> dict:
    return Tools(cat).query("members")


def test_a_403_serves_the_rows_stale_with_a_warning(sync, fake) -> None:
    """403 (`restricted_resource`): the token lacks a permission, or the workspace
    is past a limit. The data source is not gone; its rows are served as they were
    last read, stale, and the warning names the refusal and its time."""
    cat = Catalog(settings_for(sync.path), now=lambda: datetime.fromisoformat(T2))
    incremental(sync, client_for(fake), T1)
    before = _served(cat)
    fake.fail(r"/query$", 403, times=1, code="restricted_resource")
    with pytest.raises(NotionHTTPError):
        incremental(sync, client_for(fake), T2)

    answer = _served(cat)

    assert state(sync)["attempt_http"] == 403
    assert answer["items"] == before["items"] and answer["items"]
    freshness = answer["freshness"]
    assert freshness["stale"] is True
    assert freshness["warning"] == (
        f"Notion refused the data source (403 restricted_resource) at {T2}; "
        f"rows as of {T1}"
    )


def test_a_403_then_another_failure_names_both(sync, fake, cat) -> None:
    fake.fail(r"/query$", 403, times=1, code="restricted_resource")
    with pytest.raises(NotionHTTPError):
        incremental(sync, client_for(fake), T1)
    fake.fail(r"/query$", 503, times=10, retry_after="0")
    with pytest.raises(NotionUnavailable):
        incremental(sync, client_for(fake), T2)
    error = state(sync)["attempt_error"]

    warning = _served(cat)["freshness"]["warning"]

    assert warning.startswith(f"Notion refused the data source (403) at {T2}; rows as of ")
    assert f"the last sync attempt failed: members: {error}" in warning


def _long_listing(fake: FakeNotion) -> None:
    """105 pages: the listing is two pages, 100 and 5."""
    for n in range(1, 106):
        fake.put_page(PROJECTS_DS, {**_page(n), "last_edited_time": "2026-10-18T08:00:30.000Z"})


def _queries(fake: FakeNotion, mark: int) -> int:
    return sum(1 for m, path, *_ in fake.requests[mark:] if m == "POST" and path.endswith("/query"))


@pytest.mark.parametrize("run", [incremental, full])
@pytest.mark.parametrize("status", [404, 403])
def test_refusal_on_a_later_page_marks_the_source_gone(sync, fake, run, status) -> None:
    _long_listing(fake)
    # The first page of the listing is answered, the second is refused.
    fake.fail(r"/query$", status, times=1, after=1, code="object_not_found")
    mark = len(fake.requests)

    with pytest.raises(NotionHTTPError):
        run(sync, client_for(fake), T2)

    assert _queries(fake, mark) == 2
    assert state(sync)["attempt_http"] == status


@pytest.mark.parametrize("run", [incremental, full])
@pytest.mark.parametrize("status", [404, 403])
def test_later_page_refusal_follows_a_cleared_mark(sync, fake, run, status) -> None:
    _long_listing(fake)
    remove_source(sync, fake)
    run(sync, client_for(fake), T2)
    assert state(sync)["attempt_http"] is None
    fake.fail(r"/query$", status, times=1, after=1, code="object_not_found")
    mark = len(fake.requests)

    with pytest.raises(NotionHTTPError):
        run(sync, client_for(fake), T3)

    assert _queries(fake, mark) == 2
    assert state(sync)["attempt_http"] == status


def test_page_gone_is_not_the_source_gone(sync, fake, cat) -> None:
    # The fake lists member 1 only; member 2 is read by id and answers 404.
    fake.put_page(PROJECTS_DS, _page(1))

    full(sync, client_for(fake), T3)

    assert fake.requests[-1][1].endswith(f"/pages/{page_id(2)}")
    assert state(sync)["attempt_http"] is None
    assert state(sync)["attempt_error"] is None
    assert cat.answer().load("members").items


def _page(n: int) -> dict:
    return {
        "id": page_id(n),
        "object": "page",
        "parent": {"type": "data_source_id", "data_source_id": PROJECTS_DS},
        "created_time": "2026-10-01T09:00:00.000Z",
        "last_edited_time": "2026-10-17T10:00:00.000Z",
        "in_trash": False,
        "archived": False,
        "properties": {
            "Name": {"id": "p006", "type": "title", "title": []},
        },
    }
