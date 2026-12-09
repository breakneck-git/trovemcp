"""Generate a synthetic sync database for the demo.

Everything here is invented: a small publishing house that does not exist. It
has nested rollups, long relations and a rolling window, so the demo exercises
those paths of the code. The rows are written through the sync's own `write`
functions, so the file is what a sync would leave.

    python3 examples/make_demo_db.py            # writes examples/demo.db
    TROVE_HOST=demo TROVE_CONFIG=examples/demo.toml uv run trove

Rerunning is safe: the generator is seeded and starts the file afresh, so it
produces the same database.
"""

from __future__ import annotations

import random
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))

from trove import db
from trove.settings import Settings, load_settings, offset_zone
from trove.sync import write
from trove.version import page_version
from trove.write_values import OPTION_KINDS

DEFAULT_PATH = HERE / "demo.db"

IMPRINTS = [
    "Harbour Light",
    "Greywether",
    "Small Hours",
    "Copperleaf",
    "Lantern Books",
    "Quayside Press",
]

# Imprints that keep authors under contract but have nothing in the works — the
# demo question exists to find these, so the fixture has to contain some.
DORMANT = {"Lantern Books", "Quayside Press"}

# A house name: one pen name a series is written under, so it gathers more
# manuscripts than a relation property hands out in one page response.
HOUSE_NAME = "A. N. Holloway"

GIVEN = ["Ada", "Bram", "Cleo", "Dov", "Elin", "Fenn", "Gita", "Hal"]
FAMILY = ["Ashdown", "Brierley", "Corran", "Dunmore", "Ellery"]

TITLE_WORDS = [
    "Lighthouse", "Orchard", "Cipher", "Atlas", "Errata", "Wharf", "Fog",
    "Kitchen", "Lantern", "Almanac", "Margin", "Tide",
]
TITLE_FORMS = ["The {} Year", "A {} in Winter", "{} and Salt", "Notes on the {}"]

GENRES = ["Essays", "Mystery", "Poetry", "Travel", "Children's"]
EDITORS = ["Ines Varga", "Tomas Reid", "Priya Lund", "Owen Marsh"]
OUTLETS = ["The Weekly Folio", "Margins Radio", "Shelf Talk"]

OPEN = ["Submitted", "Editing", "Copyedit"]
CLOSED = ["Printed", "Withdrawn"]

# collection -> {property name: (property id, type)}. The ids are the ones
# demo.toml names in its [[sources]] roles.
SCHEMAS: dict[str, dict[str, tuple[str, str]]] = {
    "manuscripts": {
        "Title": ("mTitle", "title"),
        "Stage": ("mStage", "status"),
        "Author": ("mAuth", "relation"),
        "Imprint": ("mImp", "rollup"),
        "Author retired": ("mRet", "rollup"),
        "Genres": ("mGen", "multi_select"),
        "Due date": ("mDue", "date"),
        "Sent to print": ("mPrint", "date"),
        "Word count": ("mWords", "number"),
        "Editor": ("mEd", "rich_text"),
    },
    "authors": {
        "Pen name": ("aName", "title"),
        "Imprint": ("aImp", "relation"),
        "Manuscripts": ("aMan", "relation"),
        "Retired": ("aRet", "checkbox"),
    },
    "imprints": {
        "Label": ("iName", "title"),
        "Authors": ("iAuth", "relation"),
        "Closed down": ("iShut", "checkbox"),
    },
    "reviews": {
        "Headline": ("rHead", "title"),
        "Received": ("rRecv", "date"),
        "Manuscript": ("rMan", "relation"),
        "Outlet": ("rOut", "select"),
        "Rating": ("rRate", "number"),
        "Reply sent": ("rReply", "checkbox"),
    },
}

# Page-level fields; the rest of a generated row is a property.
_PAGE = ("id", "created_time", "last_edited_time")

KINDS = {"m": 1, "a": 2, "i": 3, "r": 4}


def uid(prefix: str, n: int) -> str:
    # Eight leading zeros mark an id as invented (tests/test_synthetic_guard.py).
    return f"00000000-{KINDS[prefix]:04x}-4000-8000-{n:012d}"


def encode(kind: str, value: Any) -> Any:
    """A flat value turned back into what the API sends for a property of `kind`."""
    if kind == "title" or kind == "rich_text":
        return [{"type": "text", "text": {"content": value, "link": None},
                 "annotations": {}, "plain_text": value}]
    if kind in ("status", "select"):
        return {"id": f"opt-{value}", "name": value} if value else None
    if kind == "multi_select":
        return [{"id": f"opt-{name}", "name": name} for name in value]
    if kind == "relation":
        return [{"id": v} for v in value]
    if kind == "rollup":
        # A rollup reaches through a relation, so each element is itself a
        # property: it nests one level deeper than a direct relation does.
        return {"type": "array", "function": "show_original",
                "array": [_element(v) for v in value]}
    if kind == "date":
        return {"start": value["start"], "end": value["end"],
                "time_zone": value["time_zone"]} if value else None
    return value


def _element(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"type": "checkbox", "checkbox": value}
    return {"type": "relation", "relation": [{"id": v} for v in value]}


def put(conn, source, schema_names: dict[str, tuple[str, str]], row: dict[str, Any], at: str) -> None:
    props = {}
    for name, (pid, kind) in schema_names.items():
        if kind == "checkbox":
            value = row.get(name, False)
        elif kind in ("relation", "multi_select", "rollup"):
            value = row.get(name, [])
        else:
            value = row.get(name)
        props[pid] = {"id": pid, "type": kind, kind: encode(kind, value)}
    page = {key: row[key] for key in _PAGE}
    write.upsert_page(conn, source, page, props, page_version(props), None, at)


def schema(settings: Settings, collection: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The data source's schema; a status or multi-select lists as its options every
    value the rows hold, with the ids `encode` gives them, and a relation names the
    data source it points into, as demo.toml's relations say."""
    source = next(s for s in settings.sources if s.name == collection)
    ids = {s.name: s.data_source_id for s in settings.sources}

    def body(pid: str, name: str, kind: str) -> dict[str, Any]:
        if kind in OPTION_KINDS:
            return {"options": _options(rows, name)}
        if kind == "relation":
            return {"data_source_id": ids[source.relations[pid]]}
        return {}

    return {
        "object": "data_source",
        "id": source.data_source_id,
        "properties": {
            name: {"id": pid, "name": name, "type": kind, kind: body(pid, name, kind)}
            for name, (pid, kind) in SCHEMAS[collection].items()
        },
    }


def _options(rows: list[dict[str, Any]], name: str) -> list[dict[str, str]]:
    held: set[str] = set()
    for row in rows:
        value = row.get(name)
        if isinstance(value, list):
            held |= set(value)
        elif value is not None:
            held.add(value)
    return [{"id": f"opt-{v}", "name": v} for v in sorted(held)]


def generate() -> dict[str, list[dict[str, Any]]]:
    """The invented rows, one flat dict per page, by collection."""
    rng = random.Random(7)

    imprints: list[dict[str, Any]] = [
        {
            "id": uid("i", i),
            "Label": label,
            "Authors": [],
            "Closed down": False,
            "created_time": "2023-02-14T10:00:00.000Z",
            "last_edited_time": "2026-03-01T10:00:00.000Z",
        }
        for i, label in enumerate(IMPRINTS)
    ]

    authors: list[dict[str, Any]] = []
    for i in range(40):
        imprint = imprints[i % len(imprints)]
        name = HOUSE_NAME if i == 0 else (
            f"{GIVEN[i % len(GIVEN)]} {FAMILY[(i // len(GIVEN)) % len(FAMILY)]}"
        )
        authors.append(
            {
                "id": uid("a", i),
                "Pen name": name,
                "Imprint": [imprint["id"]],
                "Manuscripts": [],
                # Two authors have stopped writing: the checkbox is what people tick.
                "Retired": i in (11, 23),
                "created_time": "2024-05-02T09:00:00.000Z",
                "last_edited_time": "2026-03-02T09:00:00.000Z",
            }
        )
        imprint["Authors"].append(uid("a", i))
    label_of = {imprint["id"]: imprint["Label"] for imprint in imprints}

    manuscripts: list[dict[str, Any]] = []
    for i in range(320):
        author = authors[0] if i < 90 else rng.choice(authors)
        imprint = author["Imprint"][0]
        # A dormant imprint's books are all printed or withdrawn.
        stages = CLOSED if label_of[imprint] in DORMANT else OPEN + CLOSED + CLOSED
        manuscripts.append(
            {
                "id": uid("m", i),
                "Title": rng.choice(TITLE_FORMS).format(rng.choice(TITLE_WORDS)),
                "Stage": rng.choice(stages),
                "Author": [author["id"]],
                # A rollup reaches through the author, so it nests one level
                # deeper than a direct relation does.
                "Imprint": [[imprint]],
                "Author retired": [author["Retired"]],
                "Genres": rng.sample(GENRES, i % 3),
                # The end of the range serialises first in a real export, which
                # is exactly what makes sorting by the raw object wrong.
                "Due date": (
                    {"end": "2026-04-02", "start": "2026-03-20", "time_zone": None}
                    if i % 40 == 0
                    else {"end": None, "start": "2026-02-11", "time_zone": None}
                    if i % 27 == 0
                    else None
                ),
                "Sent to print": None,
                "Word count": rng.randrange(40_000, 140_000, 500),
                "Editor": rng.choice(EDITORS),
                "created_time": "2025-09-11T12:00:00.000Z",
                "last_edited_time": "2026-03-03T12:00:00.000Z",
            }
        )
        author["Manuscripts"].append(uid("m", i))

    printed = [m for m in manuscripts if m["Stage"] == "Printed"]
    reviews = []
    for i in range(48):
        outlet = OUTLETS[i % len(OUTLETS)]
        book = rng.choice(printed)
        reviews.append(
            {
                "id": uid("r", i),
                "Headline": f"{outlet} on {book['Title']}",
                # The older ones fall before the window's edge and are pruned, as a
                # rolling window leaves them.
                "Received": {"start": f"2026-02-{20 + i % 9:02d}", "end": None,
                             "time_zone": None},
                "Manuscript": [book["id"]],
                "Outlet": outlet,
                "Rating": 1 + i % 5,
                "Reply sent": i % 4 == 0,
                "created_time": "2026-03-04T08:00:00.000Z",
                "last_edited_time": "2026-03-04T08:00:00.000Z",
            }
        )
    return {"manuscripts": manuscripts, "authors": authors, "imprints": imprints,
            "reviews": reviews}


def build(path: Path = DEFAULT_PATH, config: Path = HERE / "demo.toml") -> None:
    """Write the demo database at `path`, starting the file afresh."""
    settings = load_settings(config, "demo")
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    rows = generate()
    conn = db.open_writer(path)
    try:
        for source in settings.sources:
            write.ensure_source(conn, source, title=source.name.title())
            write.store_schema(
                conn, source, schema(settings, source.name, rows[source.name]), now
            )
            for row in rows[source.name]:
                put(conn, source, SCHEMAS[source.name], row, now)
        # The log keeps a rolling window; the boundary travels with the answer.
        reviews = next(s for s in settings.sources if s.name == "reviews")
        zone = offset_zone("+01:00")
        write.prune_window(conn, reviews, "rRecv",
                           datetime.fromisoformat("2026-02-26T00:00:00+01:00"), zone)
        for source in settings.sources:
            # Stamped at generation time: a database kept for months really is
            # stale, and the server should say so rather than pretend.
            write.record_attempt(conn, source.name, "incremental", now, None)
            write.record_source_http(conn, source.name, None)
            write.record_success(conn, source.name, now)
            write.record_full(conn, source.name, now, None)
        for key, value in (("host", "demo"), ("role", "replica"), ("integration", "demo"),
                           ("timezone", "+01:00")):
            db.set_meta(conn, key, value, now)
    finally:
        conn.close()


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_PATH
    build(target)
    print(f"wrote {target}")
