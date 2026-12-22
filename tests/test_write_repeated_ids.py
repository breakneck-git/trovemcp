"""An id given twice in a relation or people list, in one spelling or two, is sent
once, in the order it first came: Notion keeps it once, so a write whose answer is
lost is found as asked."""

from __future__ import annotations

import pytest
from daemon import P1, T11, T12, Daemon, page_id
from fake_notion import FakeNotion
from test_write_create import create, daemon  # noqa: F401 - fixture

USER = page_id(401)
# T12 twice, the second time without its dashes; T11 after it.
RELATION = [T12, T11, T12.replace("-", "")]
PEOPLE = [USER, USER.replace("-", "").upper()]
SENT = {"eown": {"relation": [{"id": T12}, {"id": T11}]},
        "ewho": {"people": [{"id": USER}]}}


def update(d: Daemon) -> dict:
    return d.call(profile="editor", page_id=P1, expected_version=d.version(P1),
                  properties={"Owner": RELATION, "Who": PEOPLE})


def test_update_page_sends_each_id_once(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    answer = update(daemon)

    assert answer["ok"] is True, answer
    ((_path, body),) = fake.patches()
    assert {k: body["properties"][k] for k in SENT} == SENT


def test_create_page_sends_each_id_once(daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    answer = create(daemon, properties={"Name": "Fresh", "Owner": RELATION, "Who": PEOPLE})

    assert answer["ok"] is True, answer
    (body,) = fake.posts()
    assert {k: body["properties"][k] for k in SENT} == SENT


@pytest.mark.parametrize("field", ["Owner", "Who"])
def test_an_update_whose_answer_was_lost_is_found_as_asked(
        daemon: Daemon, fake: FakeNotion, field: str) -> None:  # noqa: F811
    fake.fail(f"^/v1/pages/{P1}$", 502, times=1, method="PATCH", applied=True)

    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={field: {"Owner": RELATION, "Who": PEOPLE}[field]})

    assert answer["ok"] is True, answer
    assert daemon.writes()[-1]["state"] == "done"


def test_a_create_whose_answer_was_lost_is_found_as_asked(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    fake.fail("^/v1/pages$", 503, times=1, method="POST", applied=True)

    answer = create(daemon, properties={"Name": "Fresh", "Owner": RELATION, "Who": PEOPLE},
                    idempotency_key="k-twice")

    assert answer["ok"] is True and "not_as_asked" not in answer, answer
    assert len(fake.posts()) == 1


HUNDRED = [page_id(500 + i) for i in range(100)]


def test_a_hundred_pages_one_given_twice_are_written(
        daemon: Daemon, fake: FakeNotion) -> None:  # noqa: F811
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Owner": [*HUNDRED, HUNDRED[0]]})

    assert answer["ok"] is True, answer
    ((_path, body),) = fake.patches()
    assert body["properties"]["eown"] == {"relation": [{"id": i} for i in HUNDRED]}


@pytest.mark.parametrize("extra, said", [
    (page_id(999), "a relation takes at most 100 pages"),
    ("not-an-id", "is not a page id"),
], ids=["a hundred and one pages", "a value not an id among them"])
def test_past_a_hundred_pages_is_refused(
        daemon: Daemon, fake: FakeNotion, extra: str, said: str) -> None:  # noqa: F811
    answer = daemon.call(profile="editor", page_id=P1, expected_version=daemon.version(P1),
                         properties={"Owner": [*HUNDRED, extra]})

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert said in answer["error"], answer
    assert fake.patches() == []
