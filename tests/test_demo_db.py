"""The demo runs on a sync database this repository can generate, through the same
code the server runs on a real one.

If any of this needs a code change to work, the claim that a different workspace
is a different config rather than a different server is false. Every row of the
demo is invented (a publishing house that does not exist).
"""

from __future__ import annotations

import dataclasses
import importlib.util
import re
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from trove.aggregate import aggregate
from trove.catalog import Answer, Catalog
from trove.query import run_query
from trove.selection import aggregated, queried
from trove.settings import load_settings

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
DEMO = EXAMPLES / "demo.toml"
# What a relation property holds before Notion cuts it off: the sync reads the
# rest.
RELATION_CAP = 25
FINISHED = ["Printed", "Withdrawn"]
# The condition README asks its question of the demo with.
IN_THE_WORKS = {"Stage": {"not_in": FINISHED}}


def _generator():
    spec = importlib.util.spec_from_file_location("make_demo_db", EXAMPLES / "make_demo_db.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # A .pyc written into examples/ holds the clone's absolute path.
    before, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = before
    return module


@pytest.fixture(scope="module")
def demo(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Answer]:
    path = tmp_path_factory.mktemp("demo") / "demo.db"
    _generator().build(path)
    settings = load_settings(DEMO)
    settings = dataclasses.replace(
        settings, host=dataclasses.replace(settings.host, db_path=path)
    )
    catalog = Catalog(settings, now=lambda: datetime.now(UTC))
    yield catalog.answer()
    catalog.close()


def test_loading_the_generator_leaves_no_bytecode_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    """A .pyc written into examples/ holds the clone's absolute path, which
    test_synthetic_guard would read as an id when that path has a uuid in it."""
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    for stale in (EXAMPLES / "__pycache__").glob("make_demo_db.*.pyc"):
        stale.unlink()

    _generator()

    assert list((EXAMPLES / "__pycache__").glob("make_demo_db.*.pyc")) == []


def test_demo_db_answers_demo_questions(demo: Answer) -> None:
    authors, manuscripts = demo.load("authors"), demo.load("manuscripts")
    assert len(authors.items) > 30
    assert len(manuscripts.items) > 200

    # Which imprints sign authors but have no manuscript in the works?
    by_author = aggregate(
        authors.items, group_by="Imprint", resolve=lambda v: demo.titles("imprints", v)
    )
    by_manuscript = aggregated(demo, "manuscripts", IN_THE_WORKS, "Imprint",
                               calendar=demo.calendar()).result

    signing = {g["key"] for g in by_author.groups}
    working = {g["key"] for g in by_manuscript.groups}

    assert signing - working, "every imprint has live work: the demo proves nothing"
    assert signing & working, "no imprint has live work: the demo proves nothing"
    assert signing - working == {"Lantern Books", "Quayside Press"}


def test_the_demo_holds_the_whole_relation_the_paged_api_cuts(demo: Answer) -> None:
    """An author with more manuscripts than Notion hands out in one property: the
    sync has read the rest, so the author's field and the manuscripts pointing back
    agree."""
    authors = demo.load("authors").items
    long = [a for a in authors if len(a.get("Manuscripts") or []) > RELATION_CAP]
    assert long, "no author outgrows the cap: the demo hides the problem"

    pointing = run_query(
        demo.load("manuscripts").items, where={"Author": {"contains": long[0]["id"]}}
    )
    assert pointing.count == len(long[0]["Manuscripts"])


def test_describe_names_the_options_the_demo_pages_hold(demo: Answer) -> None:
    """A writer reads the options of a status or multi-select from describe: the
    demo's schema carries every option its pages use, as a real one does."""
    from trove.describe import describe

    collections = describe(demo)["collections"]
    checked = 0
    for name, block in collections.items():
        for field, prop in block["properties"].items():
            if prop["type"] not in ("status", "multi_select", "select"):
                continue
            held = set()
            for item in demo.load(name).items:
                value = item.get(field)
                held |= set(value) if isinstance(value, list) else {value} - {None}
            assert held <= set(prop["options"]), (name, field)
            checked += bool(held)
    assert checked >= 3, "too few fields hold a value: the test proves nothing"


def test_describe_names_where_each_demo_relation_points(demo: Answer) -> None:
    """describe gives a relation's `target`, the collection its data source is:
    the demo's schema names the data source, as Notion's does."""
    from trove.describe import describe

    collections = describe(demo)["collections"]
    targets = {
        (name, field): prop.get("target")
        for name, block in collections.items()
        for field, prop in block["properties"].items()
        if prop["type"] == "relation"
    }
    assert targets[("manuscripts", "Author")] == "authors"
    assert targets[("reviews", "Manuscript")] == "manuscripts"
    assert all(target in collections for target in targets.values()), targets


def test_the_demo_needs_no_relation_declared(demo: Answer) -> None:
    """The schema says where each relation leads, and the rollup of the author's imprint."""
    from trove.describe import describe

    settings = demo._catalog._settings
    catalog = Catalog(dataclasses.replace(settings, sources=tuple(
        dataclasses.replace(source, relations={}) for source in settings.sources
    )), now=lambda: datetime.now(UTC))
    bare = catalog.answer()
    try:
        by_imprint = [
            aggregated(answer, "manuscripts", IN_THE_WORKS, "Imprint",
                       calendar=answer.calendar()).result.groups for answer in (demo, bare)]
        assert by_imprint[1] == by_imprint[0]
        assert "Harbour Light" in [group["key"] for group in by_imprint[1]]
        properties = [{name: block["properties"] for name, block in
                       describe(answer)["collections"].items()} for answer in (demo, bare)]
        assert properties[1] == properties[0]
        assert properties[1]["manuscripts"]["Imprint"] == {"type": "rollup", "target": "imprints"}
        declared = next(s for s in settings.sources if s.name == "manuscripts").relations
        assert "mImp" not in declared
    finally:
        catalog.close()


def test_every_demo_collection_is_kept_whole(demo: Answer) -> None:
    from trove.describe import describe

    collections = describe(demo)["collections"]
    assert {block["coverage"] for block in collections.values()} == {"full"}
    assert collections["reviews"]["count"] == 48


def test_the_demo_has_a_schema_of_its_own(demo: Answer) -> None:
    """A publishing house's words, in its collections, fields and stages:
    the demo shows a workspace, not the one Trove was first written against."""
    assert set(demo.names) - {"pages"} == {"manuscripts", "authors", "imprints", "reviews"}
    manuscripts = demo.load("manuscripts").items
    assert {m["Stage"] for m in manuscripts} == {
        "Submitted", "Editing", "Copyedit", "Printed", "Withdrawn"
    }
    assert all("Status" not in m and "Due" not in m for m in manuscripts)
    assert any(m["Due date"] for m in manuscripts)
    assert all(isinstance(m["Word count"], int) for m in manuscripts)
    assert {"Rating", "Outlet"} <= set(demo.load("reviews").items[0])


def test_the_demo_answers_what_a_newcomer_would_ask_it(demo: Answer) -> None:
    """A list, a count by week and a count by editor: a question the demo cannot answer
    would show an empty server to the first person who tries it."""
    calendar = demo.calendar()
    listed = queried(demo, "manuscripts", {"Stage": "Copyedit"}, sort="Word count", limit=10,
                     fields=["Title", "Editor", "Word count"], calendar=calendar)
    by_week = aggregated(demo, "reviews", {}, "Received", bucket="week", calendar=calendar)
    by_editor = aggregated(demo, "manuscripts", IN_THE_WORKS, "Editor", calendar=calendar)

    assert listed.result.items
    assert by_week.result.groups and by_editor.result.groups


def test_the_demo_titles_take_the_right_article(demo: Answer) -> None:
    titles = [m["Title"] for m in demo.load("manuscripts").items]
    titles += [r["Headline"] for r in demo.load("reviews").items]
    assert any(re.search(r"\bAn [AEIOU]", title) for title in titles)
    assert [t for t in titles if re.search(r"\bA [AEIOU]", t)] == []


def test_conditions_part_the_demo_into_live_and_finished_manuscripts(demo: Answer) -> None:
    """The numbers README gives: 103 in the works of 320."""
    calendar = demo.calendar()

    def ids(where: dict[str, Any]) -> set[str]:
        found = queried(demo, "manuscripts", where, fields=[], sort=None, limit=None,
                        calendar=calendar)
        return {item["id"] for item in found.result.items}

    live = ids(IN_THE_WORKS)
    finished = ids({"Stage": {"in": FINISHED}})

    assert (len(live), len(finished)) == (103, 217)
    assert live | finished == ids({}) and not live & finished
