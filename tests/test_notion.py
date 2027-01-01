"""The read-only Notion client, against a fake Notion on 127.0.0.1.

No test here touches the network beyond loopback. Time is a fake clock that only
`sleep` advances, so back-off and the rate cap cost no real waiting.
"""

from __future__ import annotations

import ast
import gc
import inspect
import io
import logging
import threading
import urllib.error
import urllib.request
import warnings
from contextlib import AbstractContextManager, suppress
from email.message import Message
from typing import Any, Self

import pytest
from db_fixtures import page_id
from fake_notion import FakeNotion
from support import NOTION_VERSION

from trove.errors import TroveError
from trove.notion import (
    LOOPBACK,
    RETRY_AFTER_MAX_S,
    NotionClient,
    NotionHTTPError,
    NotionIncomplete,
    NotionUnavailable,
    RateLimited,
    RequestStats,
    ResultLimit,
    Stopped,
    WriteUncertain,
)

DS = "00000000-0000-4000-8000-0000000000f1"
TOKEN = "secret-xyz"


class FakeTime:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def stamp(n: int) -> str:
    return f"2026-10-17T07:{n // 60 % 60:02d}:{n % 60:02d}.000Z"


def make_page(n: int, **properties: dict) -> dict:
    return {"id": page_id(n), "last_edited_time": stamp(n), "properties": properties}


@pytest.fixture
def time_() -> FakeTime:
    return FakeTime()


@pytest.fixture
def fake(time_: FakeTime):
    with FakeNotion(clock=time_.clock) as fake:
        fake.add_source(DS, {"title": [], "properties": {}})
        yield fake


def timed_client(fake: FakeNotion, time_: FakeTime, **kwargs) -> NotionClient:
    return NotionClient(
        TOKEN,
        version=NOTION_VERSION,
        base_url=fake.base_url,
        sleep=time_.sleep,
        clock=time_.clock,
        **kwargs,
    )


def header(headers: dict[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def test_sends_version_and_token_headers(fake: FakeNotion, time_: FakeTime) -> None:
    timed_client(fake, time_).query_data_source(DS, filter=None)
    method, path, body, headers = fake.requests[0]
    assert (method, path) == ("POST", f"/v1/data_sources/{DS}/query")
    assert header(headers, "Authorization") == f"Bearer {TOKEN}"
    assert header(headers, "Notion-Version") == NOTION_VERSION
    assert header(headers, "Content-Type") == "application/json"
    assert body == {"page_size": 100}


def test_iter_query_follows_cursor(fake: FakeNotion, time_: FakeTime) -> None:
    for n in range(1, 251):
        fake.put_page(DS, make_page(n))
    client = timed_client(fake, time_)

    got = [(seq, page) for seq, _, page in client.iter_query_at(DS, None)]

    assert len(got) == 250
    assert len({page["id"] for _, page in got}) == 250
    assert len(fake.requests) == 3
    # Each page carries the number of the request that brought it.
    assert [seq for seq, _ in got] == [1] * 100 + [2] * 100 + [3] * 50
    assert client.seq == 3


class _SecondThreadInTheGap(urllib.request.OpenerDirector):
    """The client's opener: right after the first query is answered, and
    before iter_query_at sees the answer, another thread sends a request of its own
    on the same client and finishes it."""

    def __init__(self, client: NotionClient) -> None:
        super().__init__()
        self._client = client
        self._real = client._opener
        self._done = False

    def open(self, fullurl: Any, data: Any = None, timeout: float | None = None) -> Any:
        response = self._real.open(fullurl, data, timeout=timeout)
        if not self._done and fullurl.full_url.endswith("/query"):
            self._done = True
            other = threading.Thread(target=self._client.get_page, args=(page_id(1),))
            other.start()
            other.join()
        return response


def test_iter_query_numbers_pages_by_its_own_request_under_another_thread(
    fake: FakeNotion, time_: FakeTime
) -> None:
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    client._opener = _SecondThreadInTheGap(client)

    got = [(seq, page) for seq, _, page in client.iter_query_at(DS, None)]

    # The query was request 1, the other thread's read request 2.
    assert client.seq == 2
    assert [seq for seq, _ in got] == [1]


def test_iter_query_numbers_pages_by_its_own_request_after_this_thread_sent_another(
    fake: FakeNotion, time_: FakeTime
) -> None:
    # The consumer reads a page of its own between two pages of one answer:
    # the second page still came with the query, not with that read.
    fake.put_page(DS, make_page(1))
    fake.put_page(DS, make_page(2))
    client = timed_client(fake, time_)

    got = []
    for seq, _, _ in client.iter_query_at(DS, None):
        got.append(seq)
        if len(got) == 1:
            client.get_page(page_id(1))

    assert client.seq == 2
    assert got == [1, 1]


def test_iter_query_sends_the_filter_on_every_request(
    fake: FakeNotion, time_: FakeTime
) -> None:
    for n in range(1, 151):
        fake.put_page(DS, make_page(n))
    flt = {"timestamp": "last_edited_time", "last_edited_time": {"on_or_after": stamp(11)}}

    got = [(seq, page) for seq, _, page in timed_client(fake, time_).iter_query_at(DS, flt)]

    assert len(got) == 140
    assert [req[2]["filter"] for req in fake.requests] == [flt, flt]


def test_429_respects_retry_after(fake: FakeNotion, time_: FakeTime) -> None:
    fake.put_page(DS, make_page(1))
    fake.fail(r"/query$", 429, times=1, retry_after="2")
    client = timed_client(fake, time_)

    result = client.query_data_source(DS, filter=None)

    assert [p["id"] for p in result["results"]] == [page_id(1)]
    assert time_.sleeps == [2]
    assert client.stats() == RequestStats(requests=2, http_429=1)


@pytest.mark.parametrize("said", ["inf", "1e400"])
def test_429_with_a_retry_after_that_is_no_number_of_seconds_backs_off(
    fake: FakeNotion, time_: FakeTime, said: str
) -> None:
    fake.put_page(DS, make_page(1))
    fake.fail(r"/query$", 429, times=1, retry_after=said)
    client = timed_client(fake, time_)

    client.query_data_source(DS, filter=None)

    assert time_.sleeps == [0.5]


def test_429_without_header_backs_off(fake: FakeNotion, time_: FakeTime) -> None:
    fake.fail(r"/query$", 429, times=2)
    timed_client(fake, time_).query_data_source(DS, filter=None)
    assert time_.sleeps == [0.5, 1.0]


def test_429_with_unreadable_header_backs_off(
    fake: FakeNotion, time_: FakeTime
) -> None:
    fake.fail(r"/query$", 429, times=1, retry_after="soon")
    timed_client(fake, time_).query_data_source(DS, filter=None)
    assert time_.sleeps == [0.5]


def test_429_after_all_retries_is_rate_limited(
    fake: FakeNotion, time_: FakeTime
) -> None:
    fake.fail(r"/query$", 429, times=10, retry_after="7")
    client = timed_client(fake, time_)
    with pytest.raises(RateLimited) as caught:
        client.query_data_source(DS, filter=None)
    assert caught.value.retry_after_s == 7
    assert len(fake.requests) == 3
    assert time_.sleeps == [7, 7]
    assert client.stats().http_429 == 3


@pytest.mark.parametrize("status", [429, 529])
def test_under_raising_429_a_read_is_not_sent_again_after_one(
    fake: FakeNotion, time_: FakeTime, status: int
) -> None:
    fake.fail(r"/query$", status, times=1, retry_after="7")
    client = timed_client(fake, time_)

    with client.raising_429(), pytest.raises(RateLimited) as caught:
        client.query_data_source(DS, filter=None)

    assert caught.value.retry_after_s == client.wait_left_since(0) == 7
    assert (len(fake.requests), time_.sleeps) == (1, [])


def test_past_raising_429_a_read_is_sent_three_times_again(
    fake: FakeNotion, time_: FakeTime
) -> None:
    client = timed_client(fake, time_)
    with client.raising_429():
        client.query_data_source(DS, filter=None)
    mark = len(fake.requests)
    fake.fail(r"/query$", 429, times=10, retry_after="7")

    with pytest.raises(RateLimited):
        client.query_data_source(DS, filter=None)

    assert (len(fake.requests) - mark, time_.sleeps[-2:]) == (3, [7, 7])


def test_raising_429_in_one_thread_leaves_the_requests_of_another_as_they_were(
    fake: FakeNotion, time_: FakeTime
) -> None:
    """The sync reads bodies under it while the daemon answers calls on the same client."""
    fake.put_page(DS, make_page(1))
    fake.fail(r"/v1/pages/", 429, times=2, retry_after="7")
    client = timed_client(fake, time_)
    read: list[str] = []

    with client.raising_429():
        other = threading.Thread(target=lambda: read.append(client.get_page(page_id(1))["id"]))
        other.start()
        other.join()

    assert read == [page_id(1)]
    assert (len(fake.requests), time_.sleeps) == (3, [7, 7])


def test_raising_429_holds_past_the_end_of_one_inside_it(
    fake: FakeNotion, time_: FakeTime
) -> None:
    client = timed_client(fake, time_)
    fake.fail(r"/query$", 429, times=1, retry_after="7")

    with client.raising_429():
        with client.raising_429():
            pass
        with pytest.raises(RateLimited):
            client.query_data_source(DS, filter=None)

    assert (len(fake.requests), time_.sleeps) == (1, [])


def test_with_repeat_s_no_repeat_begins_once_that_time_is_out(
    fake: FakeNotion, time_: FakeTime
) -> None:
    """Counted from the entry, over every request sent inside: the second one's first
    pause ends at 1.5 s already."""
    fake.fail(r"/query$", 500, times=10)
    client = timed_client(fake, time_)

    with client.raising_429(repeat_s=1.2):
        with pytest.raises(NotionUnavailable):
            client.query_data_source(DS, filter=None)
        assert (len(fake.requests), time_.sleeps) == (2, [0.5])
        time_.sleep(0.5)
        with pytest.raises(NotionUnavailable):
            client.query_data_source(DS, filter=None)
        assert len(fake.requests) == 3
    with pytest.raises(NotionUnavailable):
        client.query_data_source(DS, filter=None)
    assert len(fake.requests) == 6


def test_the_time_of_one_outside_holds_inside_one_of_more(
    fake: FakeNotion, time_: FakeTime
) -> None:
    fake.fail(r"/query$", 500, times=10)
    client = timed_client(fake, time_)

    with (client.repeating_within(1.2), client.repeating_within(60),
          pytest.raises(NotionUnavailable)):
        client.query_data_source(DS, filter=None)

    assert (len(fake.requests), time_.sleeps) == (2, [0.5])


def test_under_raising_429_a_5xx_is_retried_as_ever(fake: FakeNotion, time_: FakeTime) -> None:
    fake.fail(r"/query$", 500, times=10)
    client = timed_client(fake, time_)

    with client.raising_429(), pytest.raises(NotionUnavailable):
        client.query_data_source(DS, filter=None)

    assert (len(fake.requests), time_.sleeps) == (3, [0.5, 1.0])


def test_5xx_retried_then_unavailable(fake: FakeNotion, time_: FakeTime) -> None:
    fake.fail(r"/query$", 500, times=10)
    with pytest.raises(NotionUnavailable):
        timed_client(fake, time_).query_data_source(DS, filter=None)
    # Three attempts and no fourth.
    assert len(fake.requests) == 3
    assert time_.sleeps == [0.5, 1.0]


def unclosed_after(call) -> list[str]:
    """The ResourceWarnings left once `call` is done and its garbage collected:
    an error answer whose connection the client did not close."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        call()
        gc.collect()
    return [str(w.message) for w in caught if issubclass(w.category, ResourceWarning)]


@pytest.mark.parametrize(("status", "error"), [(500, NotionUnavailable), (404, NotionHTTPError)])
def test_an_error_answer_leaves_no_connection_open(
    fake: FakeNotion, time_: FakeTime, status: int, error: type[Exception]
) -> None:
    fake.fail(r"/query$", status, times=10)

    def call() -> None:
        # Kept as a caller keeps it: the error, its traceback and this frame make
        # a cycle, freed by the collector in whatever order it takes.
        with pytest.raises(error) as caught:
            timed_client(fake, time_).query_data_source(DS, filter=None)
        assert caught.value is not None

    assert unclosed_after(call) == []
    assert len(fake.requests) == (3 if status >= 500 else 1)


def test_an_error_answer_whose_body_cannot_be_read_is_closed(
    fake: FakeNotion, time_: FakeTime
) -> None:
    """An error answer read to its end closes itself; one whose read fails does
    not, and the client closes it."""
    class Stalled(io.BytesIO):
        def read(self, *args: object) -> bytes:
            raise TimeoutError("timed out")

    body = Stalled()
    error = urllib.error.HTTPError("http://localhost", 404, "Not Found", Message(), body)

    def refuse(*args: object, **kwargs: object) -> None:
        raise error

    client = timed_client(fake, time_)
    client._opener.open = refuse  # type: ignore[method-assign]
    with pytest.raises(NotionHTTPError):
        client.get_page(page_id(404))

    assert body.closed


def test_5xx_then_success(fake: FakeNotion, time_: FakeTime) -> None:
    fake.fail(r"/query$", 503, times=1)
    result = timed_client(fake, time_).query_data_source(DS, filter=None)
    assert result["results"] == []
    assert time_.sleeps == [0.5]


def test_network_error_is_retried_then_unavailable(time_: FakeTime) -> None:
    with FakeNotion() as gone:
        url = gone.base_url
    client = NotionClient(
        TOKEN,
        version=NOTION_VERSION,
        base_url=url,
        sleep=time_.sleep,
        clock=time_.clock,
    )
    with pytest.raises(NotionUnavailable):
        client.get_page(page_id(1))
    assert time_.sleeps == [0.5, 1.0]
    assert client.stats().requests == 3


def test_4xx_not_retried(fake: FakeNotion, time_: FakeTime) -> None:
    client = timed_client(fake, time_)
    with pytest.raises(NotionHTTPError) as caught:
        client.get_page(page_id(404))
    assert caught.value.status == 404
    assert caught.value.code == "object_not_found"
    assert len(fake.requests) == 1
    assert time_.sleeps == []


def test_rate_is_capped(fake: FakeNotion, time_: FakeTime) -> None:
    client = timed_client(fake, time_, rps=3.0)
    for _ in range(10):
        client.query_data_source(DS, filter=None)
    gaps = [b - a for a, b in zip(fake.request_times, fake.request_times[1:])]
    assert len(gaps) == 9
    assert all(gap >= 1 / 3 - 1e-9 for gap in gaps)


def test_seq_and_saw_429_since(fake: FakeNotion, time_: FakeTime) -> None:
    client = timed_client(fake, time_)
    client.query_data_source(DS, filter=None)
    mark = client.seq
    assert mark == 1
    assert client.saw_429_since(0) is False

    fake.fail(r"/query$", 429, times=1)
    client.query_data_source(DS, filter=None)

    assert client.seq == 3  # the 429 and its retry are both requests
    assert client.saw_429_since(mark) is True
    assert client.saw_429_since(client.seq) is False


def _limited(client: NotionClient, fake: FakeNotion, status: int = 429,
             retry_after: str | None = None) -> None:
    """A request answered `status` and not sent again: nobody waited yet."""
    fake.fail(r"/query$", status, times=1, retry_after=retry_after)
    with client.raising_429(), pytest.raises(RateLimited):
        client.query_data_source(DS, filter=None)


def test_wait_left_since_is_what_is_left_of_the_longest_pause(
    fake: FakeNotion, time_: FakeTime
) -> None:
    client = timed_client(fake, time_)
    _limited(client, fake, retry_after="90")
    mark = client.seq
    assert client.wait_left_since(mark) == 0  # the 429 came before the mark
    for said in ("20", "50", "30"):
        _limited(client, fake, retry_after=said)

    # Each request waits a moment for the rate: the pauses end that much later.
    assert client.wait_left_since(mark) == pytest.approx(50, abs=1)
    assert client.wait_left_since(0) == pytest.approx(90, abs=1.5)
    time_.now += 40
    assert client.wait_left_since(mark) == pytest.approx(10, abs=1)
    time_.now += 40
    assert client.wait_left_since(mark) == 0


def test_a_pause_waited_out_before_the_repeat_is_not_left(
    fake: FakeNotion, time_: FakeTime
) -> None:
    client = timed_client(fake, time_)
    fake.fail(r"/query$", 429, times=1, retry_after="9")

    client.query_data_source(DS, filter=None)

    assert time_.sleeps == [9]
    assert client.saw_429_since(0) is True and client.wait_left_since(0) == 0


def test_wait_left_since_counts_529_and_the_back_off_step(
    fake: FakeNotion, time_: FakeTime
) -> None:
    client = timed_client(fake, time_)
    _limited(client, fake, 529, "4")
    assert client.wait_left_since(0) == 4

    mark = client.seq
    _limited(client, fake)  # no header: the first back-off step
    assert client.wait_left_since(mark) == pytest.approx(0.5)


def test_wait_left_since_ignores_a_blocked_429(fake: FakeNotion, time_: FakeTime) -> None:
    client = timed_client(fake, time_)
    fake.fail(r"/query$", 429, times=1, retry_after="60", code="public_api_request_blocked")
    with pytest.raises(NotionHTTPError):
        client.query_data_source(DS, filter=None)
    assert client.wait_left_since(0) == 0


def test_error_text_has_no_token(fake: FakeNotion, time_: FakeTime) -> None:
    caught: list[Exception] = []

    def collect(call) -> None:
        with pytest.raises(TroveError) as info:
            call()
        caught.append(info.value)

    client = timed_client(fake, time_)
    collect(lambda: client.get_page(page_id(404)))
    fake.fail(r"/query$", 500, times=3)
    collect(lambda: client.query_data_source(DS, filter=None))
    fake.fail(r"/query$", 429, times=3, retry_after="1")
    collect(lambda: client.query_data_source(DS, filter=None))
    with FakeNotion() as gone:
        url = gone.base_url
    dead = NotionClient(
        TOKEN, version=NOTION_VERSION, base_url=url, sleep=time_.sleep, clock=time_.clock
    )
    collect(lambda: dead.get_page(page_id(1)))

    assert {type(e) for e in caught} == {NotionHTTPError, NotionUnavailable, RateLimited}
    for exc in caught:
        assert TOKEN not in str(exc)
        assert TOKEN not in repr(exc)
        assert "Bearer" not in str(exc)
    assert TOKEN not in repr(client)


def test_list_users_goes_through_the_list_by_its_cursor(
    fake: FakeNotion, time_: FakeTime
) -> None:
    people = [{"object": "user", "id": page_id(n), "type": "person", "name": f"Person {n}"}
              for n in range(130)]
    fake.put_users(*people)
    client = timed_client(fake, time_)

    first = client.list_users()
    second = client.list_users(first["next_cursor"])

    assert [u["id"] for u in first["results"] + second["results"]] == [p["id"] for p in people]
    assert len(first["results"]) == 100 and second["has_more"] is False


def test_the_only_write_methods_are_patch_and_create_of_a_page() -> None:
    """Writes go through the daemon alone: PATCH and POST of a
    page, POST of its move, PATCH of a data source and a database, POST of a database and
    the views of level admin, PATCH of the children of a block, which
    appends to a body, PATCH of a block, which writes its own content or takes it
    out of the trash, DELETE of a block, which sends it to the trash, POST of a file
    upload and of its bytes.
    Nothing goes away for good: a page or a block goes to the trash,
    only a view is deleted and a body erased by a PATCH that applies a template."""
    public = {
        name
        for name, member in inspect.getmembers(NotionClient)
        if not name.startswith("_") and callable(member)
    }
    assert public == {
        "query_data_source",
        "list_templates",
        "get_page",
        "get_block",
        "block_children",
        "append_block_children",
        "update_block",
        "delete_block",
        "list_comments",
        "create_comment",
        "get_self",
        "list_users",
        "writes_sent",
        "get_property_item",
        "get_data_source",
        "search_data_sources",
        "iter_search_pages",
        "stats",
        "saw_429_since",
        "wait_left_since",
        "raising_429",
        "repeating_within",
        "answered_by",
        "deadline",
        "iter_query_at",
        "placed",
        "look_at_place",
        "received_at",
        "last_answer",
        "clock_ahead_s",
        "patch_page",
        "move_page",
        "create_page",
        "create_file_upload",
        "send_file_upload",
        "get_file_upload",
        "patch_data_source",
        "get_database",
        "patch_database",
        "create_database",
        "list_views",
        "get_view",
        "create_view",
        "patch_view",
        "delete_view",
        "priority",
        "calls_under_way",
        "before_repeat",
        "telling",
        "look_before_repeat",
        "look_if_paused",
        "look_last",
        "last_due",
        "look_due",
        "looked_at",
        "pauses",
        "asked",
        "lost_s",
        "anew_s",
    }


# The arguments each write of the client is called with, any that make a request.
WRITE_CALLS: dict[str, tuple[Any, ...]] = {
    "patch_page": ("x", {}),
    "move_page": ("x", {}),
    "append_block_children": ("x", {}),
    "update_block": ("x", {}),
    "delete_block": ("x",),
    "create_comment": ({},),
    "create_page": ({},),
    "create_file_upload": ("a.txt",),
    "send_file_upload": ("x", "a.txt", "text/plain", b"x"),
    "patch_data_source": ("x", {}),
    "patch_database": ("x", {}),
    "create_database": ({},),
    "create_view": ({},),
    "patch_view": ("x", {}),
    "delete_view": ("x",),
}
# What Notion reads by POST.
READS_BY_POST = {"query_data_source", "_search"}


def _requests_of_the_client() -> tuple[set[str], set[str]]:
    """The methods of the client whose source sends anything but a GET, and those
    that send a request as a write."""
    (client,) = ast.parse(inspect.getsource(NotionClient)).body
    assert isinstance(client, ast.ClassDef)
    not_get, writes = set(), set()
    for method in client.body:
        if not isinstance(method, ast.FunctionDef):
            continue
        for call in ast.walk(method):
            if (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "_call"):
                if ast.unparse(call.args[0]) != "'GET'":
                    not_get.add(method.name)
                if any(keyword.arg == "write" for keyword in call.keywords):
                    writes.add(method.name)
    return not_get, writes


WRITE_METHODS = sorted(_requests_of_the_client()[1])


def test_every_write_of_the_client_is_sent_as_one_and_is_listed_here() -> None:
    """A new method that writes takes a line in `WRITE_CALLS`, and the tests below."""
    not_get, writes = _requests_of_the_client()
    assert not_get - READS_BY_POST == writes
    assert writes == set(WRITE_CALLS)


@pytest.mark.parametrize("name", WRITE_METHODS)
def test_a_write_with_no_look_declared_is_not_sent_again_after_a_429(
    fake: FakeNotion, time_: FakeTime, name: str
) -> None:
    client = timed_client(fake, time_)
    fake.fail("^/v1/", 429, times=1, retry_after="7")

    with pytest.raises(RateLimited) as info:
        getattr(client, name)(*WRITE_CALLS[name])

    assert info.value.retry_after_s == 7
    assert len(fake.requests) == 1
    assert time_.sleeps == []


@pytest.mark.parametrize("name", WRITE_METHODS)
def test_a_write_with_a_look_declared_is_sent_again_after_it(
    fake: FakeNotion, time_: FakeTime, name: str
) -> None:
    client = timed_client(fake, time_)
    fake.fail("^/v1/", 429, times=1, retry_after="7")
    fake.fail("^/v1/", 200, times=1, raw=b"{}")
    sent_by_the_look: list[int] = []

    with client.before_repeat(lambda: sent_by_the_look.append(len(fake.requests))):
        getattr(client, name)(*WRITE_CALLS[name])

    assert sent_by_the_look == [1]
    first, second = fake.requests
    assert first[:3] == second[:3]
    assert 7 in time_.sleeps


def test_a_write_sent_again_carries_what_the_look_made_of_its_body(
    fake: FakeNotion, time_: FakeTime
) -> None:
    """The files of a property are sent as a whole list, made anew by the look
    (`attach_field.FileList`): a body encoded once would undo what a person did meanwhile."""
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    fake.fail("/v1/pages/", 429, times=1, method="PATCH")
    body = {"in_trash": True}

    with client.before_repeat(lambda: body.update(in_trash=False)):
        client.patch_page(page_id(1), body)

    assert [sent for _path, sent in fake.patches()] == [{"in_trash": True}, {"in_trash": False}]


def test_a_write_is_sent_again_only_after_the_look_declared_last(
    fake: FakeNotion, time_: FakeTime
) -> None:
    """The look of the inner context replaces the outer's, which is back after it;
    a read sent again, a look's own too, takes none."""
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    looks: list[str] = []

    def outer() -> None:
        looks.append("outer")
        fake.fail("/v1/pages/", 429, times=1, method="GET")
        client.get_page(page_id(1))

    def patch() -> None:
        fake.fail("/v1/pages/", 429, times=1, method="PATCH")
        client.patch_page(page_id(1), {"in_trash": False})

    with client.before_repeat(outer):
        patch()
        with client.before_repeat(lambda: looks.append("inner")):
            patch()
        patch()
    with pytest.raises(RateLimited):
        patch()

    assert looks == ["outer", "inner", "outer"]


@pytest.mark.parametrize("ends", ["landed", "its answer lost"])
def test_the_last_look_is_taken_until_a_write_may_have_landed(
    fake: FakeNotion, time_: FakeTime, ends: str
) -> None:
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    took: list[str] = []
    if ends != "landed":
        fake.fail("/v1/pages/", 502, times=1, method="PATCH")

    with client.before_repeat(lambda: took.append("look"), since=client.pauses(),
                              last=lambda: took.append("last")):
        with suppress(WriteUncertain):
            client.patch_page(page_id(1), {"in_trash": False})
        first, took[:] = took[:], []
        client.patch_page(page_id(1), {"in_trash": False})

    assert first == ["last"]
    assert took == ([] if ends == "landed" else ["look"])


def test_what_the_last_look_finds_is_looked_at_whole_before_the_write(
    fake: FakeNotion, time_: FakeTime
) -> None:
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    took: list[str] = []

    def last() -> None:
        if "last" not in took:
            client.look_due()
        took.append("last")

    with client.before_repeat(lambda: took.append("look"), since=client.pauses(), last=last):
        client.patch_page(page_id(1), {"in_trash": False})

    assert took == ["last", "look", "last"]


def test_the_last_look_of_the_outer_context_is_back_after_the_inner(
    fake: FakeNotion, time_: FakeTime
) -> None:
    """The write inside takes none: the inner look has none of its own."""
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    took: list[str] = []

    with client.before_repeat(lambda: None, since=client.pauses(),
                              last=lambda: took.append("last")):
        with client.before_repeat(lambda: None, since=client.pauses()):
            client.patch_page(page_id(1), {"in_trash": False})
        assert took == []
        client.patch_page(page_id(1), {"in_trash": False})

    assert took == ["last"]
    assert not client.last_due()


def test_a_look_declared_also_is_taken_after_the_outer_one(
    fake: FakeNotion, time_: FakeTime
) -> None:
    """Of a stop, the outer look's comes first: the inner one is not taken."""
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    looks: list[str] = []

    def patch() -> None:
        fake.fail("/v1/pages/", 429, times=1, method="PATCH")
        client.patch_page(page_id(1), {"in_trash": False})

    def stops() -> None:
        looks.append("outer stops")
        raise LookupError

    with client.before_repeat(lambda: looks.append("outer")):
        with client.before_repeat(lambda: looks.append("also"), also=True):
            patch()
        patch()
    with client.before_repeat(stops), client.before_repeat(
            lambda: looks.append("also"), also=True), pytest.raises(LookupError):
        patch()
    with pytest.raises(RuntimeError), client.before_repeat(lambda: None, also=True):
        pass

    assert looks == ["outer", "also", "outer", "outer stops"]


def test_the_look_declared_is_taken_on_demand_and_there_must_be_one(
    fake: FakeNotion, time_: FakeTime
) -> None:
    client = timed_client(fake, time_)

    def look() -> None:
        raise LookupError

    with pytest.raises(LookupError), client.before_repeat(look):
        client.look_before_repeat()
    with pytest.raises(RuntimeError):
        client.look_before_repeat()


def test_every_wait_before_a_request_goes_again_is_counted(
    fake: FakeNotion, time_: FakeTime
) -> None:
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    client.get_page(page_id(1))
    counts = [client.pauses()]
    for status in (429, 503):
        fake.fail("/v1/pages/", status, times=1, method="GET")
        client.get_page(page_id(1))
        counts.append(client.pauses())
    fake.fail("/v1/pages/", 429, times=1, method="PATCH")
    with client.before_repeat(lambda: counts.append(client.pauses())):
        client.patch_page(page_id(1), {"in_trash": False})

    assert counts == [0, 1, 2, 3]


def test_a_look_declared_with_the_pauses_before_it_is_taken_whole_once_one_came(
    fake: FakeNotion, time_: FakeTime
) -> None:
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    looks: list[int] = []
    waits = 0

    def wait() -> None:
        fake.fail("/v1/pages/", 429, times=1, method="GET")
        client.get_page(page_id(1))

    def look() -> None:
        nonlocal waits
        looks.append(client.pauses())
        if waits:
            waits -= 1
            wait()

    since = client.pauses()
    wait()
    with client.before_repeat(look, since=since):
        client.look_if_paused()
        client.look_if_paused()
        assert looks == [1]
        waits = 1
        wait()
        client.look_if_paused()  # a pause inside the first of its looks
        assert looks == [1, 2, 3]
        waits = 5
        with pytest.raises(NotionUnavailable):
            client.look_before_repeat()
        assert len(looks) == 3 + 3
    with client.before_repeat(look), pytest.raises(RuntimeError):
        client.look_if_paused()


@pytest.mark.parametrize("since", [True, False])
def test_a_write_sent_the_first_time_takes_the_look_a_pause_made_due(
    fake: FakeNotion, time_: FakeTime, since: bool
) -> None:
    """Only a look declared with the pauses before it is due; once taken, no more."""
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    looks: list[int] = []
    before = client.pauses()

    def look() -> None:
        looks.append(len(fake.patches()))

    with client.before_repeat(look, since=before if since else None):
        client.patch_page(page_id(1), {"in_trash": False})
        assert looks == []
        fake.fail("/v1/pages/", 429, times=1, method="GET")
        client.get_page(page_id(1))
        client.patch_page(page_id(1), {"in_trash": False})
        client.patch_page(page_id(1), {"in_trash": False})
    assert looks == ([1] if since else [])


@pytest.mark.parametrize("raises", [False, True])
def test_the_pauses_a_look_was_declared_with_are_forgotten_after_it(
    fake: FakeNotion, time_: FakeTime, raises: bool
) -> None:
    """However the context ends, the count before it is back: none, or the outer's."""
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    looks: list[str] = []

    def inner() -> None:
        with client.before_repeat(lambda: looks.append("inner"), since=client.pauses()):
            client.look_if_paused()
            if raises:
                raise LookupError

    def leave_inner() -> None:
        if raises:
            with pytest.raises(LookupError):
                inner()
        else:
            inner()

    leave_inner()
    with pytest.raises(RuntimeError):
        client.look_if_paused()

    with client.before_repeat(lambda: looks.append("outer"), since=client.pauses()):
        fake.fail("/v1/pages/", 429, times=1, method="GET")
        client.get_page(page_id(1))
        leave_inner()  # declared after the pause: the outer look is still due
        assert looks == []
        client.look_if_paused()
        client.look_if_paused()
    assert looks == ["outer"]


def test_a_look_that_raises_stops_the_write_and_is_forgotten_after(
    fake: FakeNotion, time_: FakeTime
) -> None:
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    fake.fail("/v1/pages/", 429, times=2, method="PATCH")

    def look() -> None:
        raise LookupError

    with pytest.raises(LookupError), client.before_repeat(look):
        client.patch_page(page_id(1), {"in_trash": False})
    assert len(fake.patches()) == 1

    with pytest.raises(RateLimited):
        client.patch_page(page_id(1), {"in_trash": False})
    assert len(fake.patches()) == 2


def _patch_ends(client: NotionClient, fake: FakeNotion, end: str) -> None:
    """One write of `client` that Notion took, refused, or whose answer was lost."""
    if end == "taken":
        client.patch_page(page_id(1), {"in_trash": False})
        return
    status, raised = {"refused": (400, NotionHTTPError), "limited": (429, RateLimited),
                      "lost": (503, WriteUncertain)}[end]
    fake.fail("/v1/pages/", status, times=1, method="PATCH", applied=end == "lost")
    with pytest.raises(raised):
        client.patch_page(page_id(1), {"in_trash": False})


@pytest.mark.parametrize(("ends", "expected"), [
    (("taken", "refused"), ["going", "going"]),
    (("taken", "limited"), ["going", "going"]),
    (("lost", "refused"), ["going", "going"]),
    (("lost", "limited"), ["going", "going"]),
    (("refused", "taken"), ["going", "nothing done", "going"]),
    (("refused", "refused"), ["going", "nothing done", "going", "nothing done"]),
    (("refused", "taken", "refused"), ["going", "nothing done", "going", "going"]),
])
def test_nothing_done_is_told_only_while_no_write_was_taken_or_lost(
    fake: FakeNotion, time_: FakeTime, ends: tuple[str, ...], expected: list[str]
) -> None:
    """What the first of two writes did, or may have, a refusal of the second leaves done."""
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    told: list[str] = []

    with client.telling(lambda: told.append("going"), lambda: told.append("nothing done")):
        for end in ends:
            _patch_ends(client, fake, end)

    assert told == expected


@pytest.mark.parametrize("end", ["taken", "lost"])
def test_what_one_telling_saw_done_is_not_carried_to_another(
    fake: FakeNotion, time_: FakeTime, end: str
) -> None:
    """The one inside, the one around it and the next of the thread each tell of their own
    writes."""
    fake.put_page(DS, make_page(1))
    client = timed_client(fake, time_)
    told: list[str] = []

    def telling(name: str) -> AbstractContextManager[None]:
        return client.telling(lambda: None, lambda: told.append(name))

    with telling("outer"):
        with telling("inner"):
            _patch_ends(client, fake, end)
        _patch_ends(client, fake, "refused")
        assert told == ["outer"]
        _patch_ends(client, fake, end)
        with telling("inner"):
            _patch_ends(client, fake, "refused")
        assert told == ["outer", "inner"]
        _patch_ends(client, fake, "refused")
        assert told == ["outer", "inner"]
    with telling("next"):
        _patch_ends(client, fake, "refused")
    assert told == ["outer", "inner", "next"]


def test_reads_page_data_source_and_property_item(
    fake: FakeNotion, time_: FakeTime
) -> None:
    fake.put_page(DS, make_page(1))
    fake.put_property_items(
        page_id(1), "p_rel", [{"object": "property_item", "n": n} for n in range(20)]
    )
    client = timed_client(fake, time_)

    assert client.get_page(page_id(1))["id"] == page_id(1)
    assert client.get_data_source(DS)["id"] == DS
    first = client.get_property_item(page_id(1), "p_rel")
    assert len(first["results"]) == 20 and first["has_more"] is False
    assert fake.requests[-1][1] == f"/v1/pages/{page_id(1)}/properties/p_rel"


def test_property_item_follows_the_cursor_it_is_given(
    fake: FakeNotion, time_: FakeTime
) -> None:
    fake.put_page(DS, make_page(1))
    fake.put_property_items(
        page_id(1), "p_rel", [{"object": "property_item", "n": n} for n in range(250)]
    )
    client = timed_client(fake, time_)

    first = client.get_property_item(page_id(1), "p_rel")
    second = client.get_property_item(
        page_id(1), "p_rel", start_cursor=first["next_cursor"]
    )
    rest = client.get_property_item(
        page_id(1), "p_rel", start_cursor=second["next_cursor"]
    )

    assert len(first["results"]) == 100 and first["has_more"] is True
    assert len(second["results"]) == 100 and second["has_more"] is True
    assert len(rest["results"]) == 50 and rest["has_more"] is False
    assert "start_cursor=" in fake.requests[-1][1]


def test_search_data_sources_reads_every_page(
    fake: FakeNotion, time_: FakeTime
) -> None:
    for n in range(2, 122):
        fake.add_source(f"00000000-0000-4000-8000-{n:012d}", {"title": []})
    found = timed_client(fake, time_).search_data_sources()
    assert len(found) == 121  # the 120 above and DS
    searches = [req for req in fake.requests if req[1] == "/v1/search"]
    assert len(searches) == 2
    assert searches[0][2]["filter"] == {"value": "data_source", "property": "object"}


# The fake is shared by other tests, so what it promises is pinned here.


def test_fake_filters_and_hides_trashed_pages(
    fake: FakeNotion, time_: FakeTime
) -> None:
    dated = {"date": {"start": "2026-10-12"}}
    fake.put_page(DS, make_page(1, p_start=dated))
    fake.put_page(DS, make_page(2, p_start={"date": None}))
    fake.put_page(DS, make_page(3, p_start={"date": {"start": "2026-10-01"}}))
    fake.put_page(DS, make_page(4))
    fake.trash(page_id(4))
    client = timed_client(fake, time_)

    def ids(flt):
        return [p["id"] for _, _, p in client.iter_query_at(DS, flt)]

    recent = {"property": "p_start", "date": {"on_or_after": "2026-10-10"}}
    empty = {"property": "p_start", "date": {"is_empty": True}}
    edited = {
        "timestamp": "last_edited_time",
        "last_edited_time": {"on_or_after": stamp(2)},
    }
    assert ids(None) == [page_id(1), page_id(2), page_id(3)]
    assert ids(recent) == [page_id(1)]
    assert ids({"or": [recent, empty]}) == [page_id(1), page_id(2)]
    assert ids({"and": [edited, {"or": [recent, empty]}]}) == [page_id(2)]
    assert client.get_page(page_id(4))["in_trash"] is True


def test_fake_deleted_page_is_404_and_odd_requests_are_400(
    fake: FakeNotion, time_: FakeTime
) -> None:
    fake.put_page(DS, make_page(1))
    fake.delete(page_id(1))
    client = timed_client(fake, time_)
    with pytest.raises(NotionHTTPError) as gone:
        client.get_page(page_id(1))
    assert gone.value.status == 404

    import urllib.error
    import urllib.request

    request = urllib.request.Request(
        f"{fake.base_url}/pages", data=b"{}", method="PATCH"
    )
    with pytest.raises(urllib.error.HTTPError) as odd:
        urllib.request.urlopen(request)
    odd.value.close()
    assert odd.value.code == 400


# -- further cases ----------------------------------------------------------


def test_property_id_as_returned_by_the_api_is_not_encoded_again(
    fake: FakeNotion, time_: FakeTime
) -> None:
    fake.put_page(DS, make_page(1))
    # The API hands ids out percent-encoded ("%3AUPp") and decodes them on the way in.
    fake.put_property_items(page_id(1), ":UPp", [{"object": "property_item"}])

    answer = timed_client(fake, time_).get_property_item(page_id(1), "%3AUPp")

    assert len(answer["results"]) == 1
    assert fake.requests[-1][1] == f"/v1/pages/{page_id(1)}/properties/%3AUPp"


def test_iter_query_reads_on_past_the_result_limit(fake: FakeNotion, time_: FakeTime) -> None:
    for n in range(1, 13):
        fake.put_page(DS, make_page(n))
    fake.limit_results(DS, 10)
    seen = [page["id"] for _, _, page in timed_client(fake, time_).iter_query_at(DS, None)]
    assert seen == [page_id(n) for n in range(1, 13)]


@pytest.mark.parametrize("reason", ["something_else", None])
def test_iter_query_stops_at_a_listing_incomplete_for_another_reason(
    fake: FakeNotion, time_: FakeTime, reason: str | None
) -> None:
    """Only the result limit says that a query from the last row on gives the rest."""
    for n in range(1, 201):
        fake.put_page(DS, make_page(n))
    fake.limit_results(DS, 150, reason)
    seen = []
    with pytest.raises(NotionIncomplete) as caught:
        for _, _, page in timed_client(fake, time_).iter_query_at(DS, None):
            seen.append(page["id"])
    assert not isinstance(caught.value, ResultLimit)
    assert len(seen) == 100  # what was read is still handed over
    assert len([r for r in fake.requests if r[1].endswith("/query")]) == 1


@pytest.mark.parametrize("broken", ["drop_next_cursor", "drop_has_more"])
def test_iter_query_past_the_limit_raises_when_a_part_is_not_read_to_its_end(
    fake: FakeNotion, time_: FakeTime, broken: str
) -> None:
    for n in range(1, 301):
        fake.put_page(DS, make_page(n))
    fake.limit_results(DS, 150)
    getattr(fake, broken)()
    with pytest.raises(NotionIncomplete) as caught:
        list(timed_client(fake, time_).iter_query_at(DS, None))
    assert not isinstance(caught.value, ResultLimit)
    assert len([r for r in fake.requests if r[1].endswith("/query")]) == 1


def test_a_cut_search_is_read_to_its_end_and_told_by_its_type(
    fake: FakeNotion, time_: FakeTime
) -> None:
    for n in range(1, 151):
        fake.put_page(DS, make_page(n))
    fake.cut_search()
    seen = []
    with pytest.raises(ResultLimit):
        for _, _, page in timed_client(fake, time_).iter_search_pages():
            seen.append(page["id"])
    assert len(seen) == 150


def test_iter_query_raises_when_has_more_comes_without_a_cursor(
    fake: FakeNotion, time_: FakeTime
) -> None:
    for n in range(1, 151):
        fake.put_page(DS, make_page(n))
    fake.drop_next_cursor()
    seen = []
    with pytest.raises(NotionIncomplete):
        for _, _, page in timed_client(fake, time_).iter_query_at(DS, None):
            seen.append(page["id"])
    assert len(seen) == 100  # the first page is still handed over


def test_iter_query_raises_when_the_answer_has_no_has_more(
    fake: FakeNotion, time_: FakeTime
) -> None:
    # A missing key is not "no more rows": the listing may be cut short.
    for n in range(1, 151):
        fake.put_page(DS, make_page(n))
    fake.drop_has_more()
    seen = []
    with pytest.raises(NotionIncomplete) as caught:
        for _, _, page in timed_client(fake, time_).iter_query_at(DS, None):
            seen.append(page["id"])
    assert len(seen) == 100  # the first page is still handed over
    assert TOKEN not in str(caught.value)


def test_search_raises_when_has_more_comes_without_a_cursor(
    fake: FakeNotion, time_: FakeTime
) -> None:
    for n in range(2, 122):
        fake.add_source(f"00000000-0000-4000-8000-{n:012d}", {"title": []})
    fake.drop_next_cursor()
    with pytest.raises(NotionIncomplete):
        timed_client(fake, time_).search_data_sources()


def test_search_raises_when_the_answer_has_no_has_more(
    fake: FakeNotion, time_: FakeTime
) -> None:
    for n in range(2, 122):
        fake.add_source(f"00000000-0000-4000-8000-{n:012d}", {"title": []})
    fake.drop_has_more()
    with pytest.raises(NotionIncomplete):
        timed_client(fake, time_).search_data_sources()


def test_search_raises_when_the_answer_is_marked_incomplete(
    fake: FakeNotion, time_: FakeTime
) -> None:
    # A cut search must never pass for the whole list of data sources.
    fake.cut_search()
    with pytest.raises(NotionIncomplete):
        timed_client(fake, time_).search_data_sources()
    assert len([r for r in fake.requests if r[1] == "/v1/search"]) == 1


def test_redirect_is_not_followed_and_the_token_does_not_travel(
    fake: FakeNotion, time_: FakeTime
) -> None:
    with FakeNotion() as elsewhere:
        elsewhere.add_source(DS, {"title": []})
        fake.put_page(DS, make_page(1))
        fake.fail(
            r"/pages/", 302, times=1, location=f"{elsewhere.base_url}/pages/{page_id(1)}"
        )
        with pytest.raises(NotionHTTPError) as caught:
            timed_client(fake, time_).get_page(page_id(1))
        assert caught.value.status == 302
        assert elsewhere.requests == []


def test_529_is_retried_like_429(fake: FakeNotion, time_: FakeTime) -> None:
    fake.fail(r"/query$", 529, times=1, retry_after="3", code="service_overload")
    client = timed_client(fake, time_)
    client.query_data_source(DS, filter=None)
    assert time_.sleeps == [3]
    assert client.stats().http_429 == 1


def test_a_blocked_429_is_not_retried(fake: FakeNotion, time_: FakeTime) -> None:
    fake.fail(r"/query$", 429, times=5, code="public_api_request_blocked")
    client = timed_client(fake, time_)
    with pytest.raises(NotionHTTPError) as caught:
        client.query_data_source(DS, filter=None)
    assert (caught.value.status, caught.value.code) == (429, "public_api_request_blocked")
    assert len(fake.requests) == 1
    assert time_.sleeps == []
    # A block is not load: it must not read as a reason to slow down.
    assert client.stats().http_429 == 0
    assert client.saw_429_since(0) is False


def test_wait_left_since_keeps_a_bounded_list(fake: FakeNotion, time_: FakeTime) -> None:
    # Ever shorter pauses: none ends as late as the one before, so without
    # a bound each 429 would stay for the life of the process.
    client = timed_client(fake, time_)
    for n in range(200):
        _limited(client, fake, retry_after=str(250 - n))  # under RETRY_AFTER_MAX_S
    mark = client.seq  # the last 429

    assert len(client._429_until) <= 64
    assert client.wait_left_since(mark - 1) == 51  # the latest 429 is kept
    assert client.wait_left_since(mark) == 0


class StopInAPause(threading.Event):
    """The stop of the process, asked for as soon as the client pauses on it: the wait ends
    there, however long it was to be. `waits` has how long each was: the pause first, then
    what was left of the interval between two requests."""

    def __init__(self) -> None:
        super().__init__()
        self.waits: list[float | None] = []

    def wait(self, timeout: float | None = None) -> bool:
        self.waits.append(timeout)
        self.set()
        return True


def test_stop_cuts_a_retry_after_pause_short(fake: FakeNotion) -> None:
    fake.fail(r"/query$", 429, times=3, retry_after="30")
    stop = StopInAPause()
    client = NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url, stop=stop)

    with pytest.raises(Stopped):
        client.query_data_source(DS, filter=None)

    assert stop.waits[:1] == [30]
    assert len(fake.requests) == 1  # the 429; no attempt after the stop


def test_a_retry_after_past_the_ceiling_waits_the_ceiling_and_says_so(
    fake: FakeNotion, time_: FakeTime, caplog: pytest.LogCaptureFixture
) -> None:
    fake.put_page(DS, make_page(1))
    fake.fail(r"/query$", 429, times=1, retry_after="1e9")
    client = timed_client(fake, time_)

    with caplog.at_level(logging.WARNING, logger="trove.notion"):
        client.query_data_source(DS, filter=None)

    assert time_.sleeps == [RETRY_AFTER_MAX_S] == [300]
    assert [r.getMessage() for r in caplog.records] == [
        "Notion asked to wait 1e+09 s; waiting 300 s"]


def test_the_log_of_a_retry_after_past_the_ceiling_says_the_number_not_the_text(
    fake: FakeNotion, time_: FakeTime, caplog: pytest.LogCaptureFixture
) -> None:
    fake.put_page(DS, make_page(1))
    fake.fail(r"/query$", 429, times=1, retry_after="9" + "0" * 60)
    client = timed_client(fake, time_)

    with caplog.at_level(logging.WARNING, logger="trove.notion"):
        client.query_data_source(DS, filter=None)

    assert [r.getMessage() for r in caplog.records] == [
        "Notion asked to wait 9e+60 s; waiting 300 s"]


def test_stop_cuts_a_pause_of_a_retry_after_past_the_ceiling_short(fake: FakeNotion) -> None:
    fake.fail(r"/query$", 429, times=3, retry_after="1e9")
    stop = StopInAPause()
    client = NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url, stop=stop)

    with pytest.raises(Stopped):
        client.query_data_source(DS, filter=None)

    assert stop.waits[:1] == [RETRY_AFTER_MAX_S]


def test_a_stopped_client_sends_nothing(fake: FakeNotion, time_: FakeTime) -> None:
    stop = threading.Event()
    stop.set()
    client = timed_client(fake, time_, stop=stop)
    with pytest.raises(Stopped):
        client.get_page(page_id(1))
    assert fake.requests == []


def test_stop_is_checked_between_pages_of_a_listing(
    fake: FakeNotion, time_: FakeTime
) -> None:
    for n in range(1, 251):
        fake.put_page(DS, make_page(n))
    stop = threading.Event()
    client = timed_client(fake, time_, stop=stop)
    listing = client.iter_query_at(DS, None)
    for _ in range(100):
        next(listing)
    stop.set()  # SIGTERM while the first page of the listing is written

    with pytest.raises(Stopped):
        next(listing)
    assert len(fake.requests) == 1


class _RecordingTimeout:
    def __init__(self, real) -> None:
        self._real = real
        self.timeouts: list[float | None] = []

    def open(self, request, timeout=None):
        self.timeouts.append(timeout)
        return self._real.open(request, timeout=timeout)


def test_a_socket_waits_at_most_10_s_by_default(fake: FakeNotion) -> None:
    # A SIGTERM does not break a blocked recv (PEP 475): a request already
    # out may hold the stop that long, and launchd waits 20 s (ExitTimeOut).
    client = NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url)
    opener = _RecordingTimeout(client._opener)
    client._opener = opener  # type: ignore[assignment]
    client.get_data_source(DS)
    assert opener.timeouts == [10]


def test_stopped_is_a_trove_error() -> None:
    # The runner takes it as one pass's failure, the attempt records it, and
    # the process leaves through its loop with the writer closed.
    assert issubclass(Stopped, TroveError)


def test_loopback_does_not_go_through_a_proxy(
    fake: FakeNotion, time_: FakeTime, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    assert timed_client(fake, time_).query_data_source(DS, filter=None)["results"] == []


class _RecordingProxy:
    """An HTTP proxy on 127.0.0.1 that only notes what reached it."""

    def __init__(self) -> None:
        import http.server

        seen: list[tuple[str, str | None]] = []
        self.seen = seen

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                seen.append((self.path, header(dict(self.headers), "Authorization")))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"


@pytest.mark.parametrize("host", ["127.0.0.1", "[::1]", "localhost"])
def test_every_loopback_host_goes_past_the_proxy(
    time_: FakeTime, monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    with _RecordingProxy() as proxy:
        monkeypatch.setenv("http_proxy", proxy.url)
        monkeypatch.setenv("HTTP_PROXY", proxy.url)
        # Port 9 (discard) has no listener: past the proxy the read fails.
        client = NotionClient(
            TOKEN, version=NOTION_VERSION, base_url=f"http://{host}:9/v1",
            sleep=time_.sleep, clock=time_.clock, max_retries=1,
        )
        try:
            client.get_page(page_id(1))
        except NotionUnavailable:
            pass
        assert proxy.seen == []


def test_loopback_hosts_are_the_runner_s() -> None:
    from trove.sync import runner

    assert set(LOOPBACK) == {"127.0.0.1", "::1", "localhost"}
    assert vars(runner)["LOOPBACK"] is LOOPBACK


def test_last_answer_gives_the_date_notion_sent_and_the_round_trip() -> None:
    with FakeNotion() as fake:
        fake.add_source(DS, {"title": [], "properties": {}})
        fake.date = lambda: "Sat, 17 Oct 2026 12:00:50 GMT"
        readings = iter([0.0, 10.0, 13.5])  # the throttle, the send, the answer
        client = NotionClient(TOKEN, version=NOTION_VERSION, base_url=fake.base_url,
                              sleep=lambda s: None, clock=lambda: next(readings))
        assert client.last_answer() is None

        client.get_data_source(DS)

        answer = client.last_answer()
        assert answer is not None
        assert (answer.date, answer.rtt_s) == ("Sat, 17 Oct 2026 12:00:50 GMT", 3.5)


def test_a_network_error_names_its_cause_and_not_the_address() -> None:
    """The journal says why the network failed (the OS error), never the URL: its
    text could carry a query string."""
    time_ = FakeTime()
    client = NotionClient(TOKEN, version=NOTION_VERSION, base_url="http://127.0.0.1:1",
                          sleep=time_.sleep, clock=time_.clock)
    with pytest.raises(NotionUnavailable) as raised:
        client.get_page("00000000-0000-4000-8000-000000000001")
    text = str(raised.value)
    assert text.startswith("Notion is unavailable: network error (URLError: ")
    assert "refused" in text.lower()
    assert "127.0.0.1" not in text and "/pages" not in text and TOKEN not in text


@pytest.mark.parametrize(
    "raw",
    [
        b'{"a \\ud83d": [{"b": "x \\uD83D"}, "\\ude00", "\\ud83d\\ude00", 1, null]}',
        b'{"a \xed\xa0\xbd": [{"b": "x \xed\xa0\xbd"}, "\xed\xb8\x80", "\xf0\x9f\x98\x80", 1, null]}',
    ],
    ids=["escaped", "bytes"],
)
def test_a_lone_surrogate_is_read_as_the_replacement_character(
    fake: FakeNotion, time_: FakeTime, raw: bytes
) -> None:
    client = timed_client(fake, time_)
    fake.fail("/pages/", 200, times=1, raw=raw)

    answer = client.get_page(page_id(1))

    assert answer == {"a \ufffd": [{"b": "x \ufffd"}, "\ufffd", "\U0001f600", 1, None]}


def test_a_lone_surrogate_in_the_message_of_a_refusal_is_replaced_too(
    fake: FakeNotion, time_: FakeTime
) -> None:
    client = timed_client(fake, time_)
    fake.fail("/pages/", 400, times=1, raw=b'{"code": "validation_error", "message": "\\ud83d"}')

    with pytest.raises(NotionHTTPError) as refusal:
        client.get_page(page_id(1))

    assert refusal.value.message == "\ufffd"
