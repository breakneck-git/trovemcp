"""A template named by its id is one of the collection the page is in.

`create_page` and `apply_template` take `template`: "default" or the id of a
template page. The id is looked for among the templates of the page's own
collection, as `list_templates` lists them, before anything is written; an id
that is not one of them is refused and nothing goes to Notion. Every name and
id is invented.
"""

from __future__ import annotations

import pytest
from daemon import DS_MAIN, DS_OTHER, P1, Daemon
from fake_notion import FakeNotion

from trove.notion import SOURCE_NOT_FOUND

OWN = "00000000-0000-4000-8000-0000000000f1"
ELSEWHERE = "00000000-0000-4000-8000-0000000000f2"


@pytest.fixture
def templates(fake: FakeNotion) -> FakeNotion:
    for template in (OWN, ELSEWHERE):
        fake.put_loose_page({"id": template, "last_edited_time": "2026-11-01T00:00:00.000Z",
                             "properties": {}})
    fake.put_templates(DS_MAIN, [{"id": OWN, "name": "Own", "is_default": True}])
    fake.put_templates(DS_OTHER, [{"id": ELSEWHERE, "name": "Elsewhere",
                                   "is_default": True}])
    return fake


@pytest.mark.parametrize("dry_run", [True, False])
def test_create_page_refuses_a_template_of_another_collection(
    daemon: Daemon, templates: FakeNotion, dry_run: bool
) -> None:
    answer = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                         properties={"Name": "Made"}, template=ELSEWHERE.replace("-", ""),
                         dry_run=dry_run)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert "example_db" in answer["error"], answer
    assert templates.posts() == []
    assert [r["state"] for r in daemon.writes()] == ["refused"]


def test_create_page_takes_a_template_of_its_collection(
    daemon: Daemon, templates: FakeNotion
) -> None:
    answer = daemon.call(op="create_page", profile="wide", parent={"collection": "example_db"},
                         properties={"Name": "Made"}, template=OWN)

    assert answer["ok"] is True, answer
    (post,) = templates.posts()
    assert post["template"] == {"type": "template_id", "template_id": OWN}


def test_a_retry_with_the_key_answers_the_page_made_without_looking_at_templates(
    daemon: Daemon, templates: FakeNotion
) -> None:
    """The template is looked for before a page is made, not when one was: a retry
    with the key answers the page even once the template is gone."""
    asked = {"op": "create_page", "profile": "wide", "parent": {"collection": "example_db"},
             "properties": {"Name": "Made"}, "template": OWN, "idempotency_key": "k1"}
    first = daemon.call(**asked)
    assert first["ok"] is True and first["created"] is True, first
    templates.put_templates(DS_MAIN, [])
    listed = len(_template_gets(templates))

    again = daemon.call(**asked)

    assert again["ok"] is True and again["created"] is False, again
    assert again["id"] == first["id"]
    assert len(_template_gets(templates)) == listed
    assert len(templates.posts()) == 1


def _template_gets(fake: FakeNotion) -> list[str]:
    return [p for m, p, *_ in fake.requests if m == "GET" and p.split("?")[0].endswith(
        "/templates")]


@pytest.mark.parametrize("op", ["apply_template", "apply_template_destructive"])
def test_apply_template_refuses_a_template_of_another_collection(
    daemon: Daemon, templates: FakeNotion, op: str
) -> None:
    version = {}
    if op == "apply_template_destructive":
        read = daemon.call(op="read_body", page_id=P1)
        version = {"expected_body_version": read["body_version"]}
    answer = daemon.call(op=op, profile="wide", page_id=P1, template=ELSEWHERE, **version)

    assert answer["ok"] is False and answer["code"] == "invalid_value", answer
    assert templates.patches() == []


def test_apply_template_takes_a_template_of_the_pages_collection(
    daemon: Daemon, templates: FakeNotion
) -> None:
    answer = daemon.call(op="apply_template", profile="wide", page_id=P1, template=OWN)

    assert answer["ok"] is True, answer
    assert templates.patches() == [
        (f"/v1/pages/{P1}", {"template": {"type": "template_id", "template_id": OWN}})]


@pytest.mark.parametrize("op", ["apply_template", "apply_template_destructive"])
def test_apply_template_with_no_template_is_refused_with_what_to_give(
    daemon: Daemon, templates: FakeNotion, op: str
) -> None:
    answer = daemon.call(op=op, profile="wide", page_id=P1)

    assert answer["code"] == "invalid_value", answer
    assert 'template is required: "default" or the id of a template' in answer["error"], answer
    assert templates.patches() == []


def test_a_template_found_past_the_first_hundred_is_taken(
    daemon: Daemon, templates: FakeNotion
) -> None:
    many = [{"id": f"00000000-0000-4000-8000-0000001{i:05d}", "name": f"T{i}",
             "is_default": False} for i in range(100)]
    templates.put_templates(DS_MAIN, [*many, {"id": OWN, "name": "Own", "is_default": True}])

    answer = daemon.call(op="apply_template", profile="wide", page_id=P1, template=OWN)

    assert answer["ok"] is True, answer


@pytest.mark.parametrize("asked", [
    {"op": "create_page", "parent": {"collection": "example_db"}, "properties": {"Name": "Made"}},
    {"op": "apply_template", "page_id": P1},
    {"op": "apply_template_destructive", "page_id": P1},
], ids=lambda asked: asked["op"])
def test_a_404_of_the_collection_says_what_to_look_at(
    daemon: Daemon, templates: FakeNotion, asked: dict
) -> None:
    """As it does for `list_templates`: a template named by its id is looked for there."""
    templates.fail(f"/v1/data_sources/{DS_MAIN}/templates", 404, 1, code="object_not_found")

    answer = daemon.call(profile="wide", template=OWN, **asked)

    assert answer["code"] == "notion_error", answer
    assert SOURCE_NOT_FOUND in answer["error"], answer
    assert (templates.posts(), templates.patches()) == ([], [])
