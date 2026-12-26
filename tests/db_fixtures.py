"""A synthetic sync database for the reading side: five sources of a tool
library, schemas whose property ids are bare numbers (`p001`), pages written through the sync's own
`write.upsert_pages`, so the rows are what the sync would leave.

Every id, name and text here is invented.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from trove import db
from trove.settings import Host, Settings, Source, SyncSettings
from trove.sync import write
from trove.version import page_version

NOW = "2026-10-18T08:00:00.000Z"
# The moment the reading tests ask at.
NOW_DT = datetime(2026, 10, 18, 8, 0, tzinfo=UTC)
# The keys a page carries beside its own fields, in an answer that gives the page.
ITEM_KEYS = {"id", "url", "created_time", "last_edited_time", "archived", "version"}


def upsert_one(
    conn: sqlite3.Connection,
    source: Source,
    page: dict,
    props: dict,
    version: str,
    incomplete: dict | None,
    now: str,
    *,
    fetched_at: str | None = None,
    keep_body: bool = False,
) -> write.Upsert:
    """Write one page as `write.upsert_pages` writes a listing answer of it alone;
    `fetched_at` is `now` if not given."""
    row = write.Row(page, props, version, incomplete, fetched_at if fetched_at is not None else now)
    (result,) = write.upsert_pages(conn, source, [row], now, keep_body=keep_body)
    return result


def ds_id(n: int) -> str:
    return f"00000000-0000-4000-8000-0000000000f{n}"


def page_id(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def spellings(dashed: str) -> list[str]:
    """An id as a client may write it: no dashes, capitals, in braces, after urn:uuid:."""
    plain = dashed.replace("-", "")
    return [plain, dashed.upper(), plain.upper(), "{" + dashed + "}", "urn:uuid:" + dashed]


# collection -> {property name: (property id, type)}
SCHEMAS: dict[str, dict[str, tuple[str, str]]] = {
    "loans": {
        "Name": ("p001", "title"),
        "Status": ("p002", "status"),
        "Member": ("p003", "relation"),
        "Due": ("p004", "date"),
        "Fee": ("p005", "number"),
    },
    "members": {
        "Name": ("p006", "title"),
        "Status": ("p007", "status"),
        "Left": ("p008", "checkbox"),
        "Loans": ("p009", "relation"),
    },
    "notices": {"Title": ("p010", "title"), "Member": ("p011", "relation")},
    "branches": {"Name": ("p012", "title"), "Disused": ("p013", "checkbox")},
    "checkins": {
        "Visit": ("p014", "title"),
        "Start": ("p015", "date"),
        "Loan": ("p016", "relation"),
    },
}

_DS = {name: ds_id(n) for n, name in enumerate(SCHEMAS, start=1)}


def sources() -> tuple[Source, ...]:
    return (
        Source(
            name="loans",
            data_source_id=_DS["loans"],
            date_fields={"p004": "start", "created_time": ""},
            relations={"p003": "members"},
        ),
        Source(
            name="members",
            data_source_id=_DS["members"],
            relations={"p009": "loans"},
        ),
        Source(name="notices", data_source_id=_DS["notices"], relations={"p011": "members"}),
        Source(name="branches", data_source_id=_DS["branches"]),
        Source(
            name="checkins",
            data_source_id=_DS["checkins"],
            window_field="p015",
            window_days=7,
            date_fields={"p015": "start"},
            relations={"p016": "loans"},
        ),
    )


def host_settings(
    *sources: Source, sync: SyncSettings | None = None, path: Path = Path("unused.db"),
    interval: float = 30, **rest: Any,
) -> Settings:
    """Settings of host `example-host` over `sources`; `rest` is `Settings`' other fields."""
    return Settings(
        sync=sync or SyncSettings(),
        host=Host(
            name="example-host",
            db_path=path,
            incremental_interval_s=interval,
        ),
        sources=sources,
        **rest,
    )


def settings_for(
    path: Path, *, stale_after_minutes: float = 20, timezone: str | None = None
) -> Settings:
    sync = SyncSettings(stale_after_minutes=stale_after_minutes)
    if timezone is not None:
        sync = dataclasses.replace(sync, timezone=timezone)
    return host_settings(*sources(), sync=sync, path=path)


def settings_toml(path: Path, srcs: Iterable[Source] | None = None) -> str:
    """trove.toml text for host `example-host` reading `path`, with `srcs` (the five above by
    default) as [[sources]]: what `load_settings` reads back as `settings_for`."""
    q = json.dumps
    lines = [
        "[hosts.example-host]",
        f"db_path = {q(str(path))}",
        "incremental_interval_s = 30",
    ]
    for source in srcs if srcs is not None else sources():
        lines += ["", "[[sources]]", f"name = {q(source.name)}",
                  f"data_source_id = {q(source.data_source_id)}"]
        for key in ("window_field", "window_days"):
            if getattr(source, key) is not None:
                lines.append(f"{key} = {q(getattr(source, key))}")
        for table in ("date_fields", "relations"):
            lines.append(f"[sources.{table}]")
            lines += [f"{q(k)} = {q(v)}" for k, v in getattr(source, table).items()]
    return "\n".join(lines) + "\n"


def write_toml(socket: Path | str, profiles: Path) -> str:
    """The `[write]` table of a trove.toml, to append to `settings_toml`."""
    return (f"\n[write]\nsocket = {json.dumps(str(socket))}\n"
            f"profiles = {json.dumps(str(profiles))}\n")


# Properties the five schemas above lack, of several types.
WIDE_FIELDS: dict[str, dict[str, tuple[str, str]]] = {
    "loans": {
        "Stage": ("p101", "select"),
        "Member left": ("p102", "rollup"),
        "Returned": ("p103", "date"),
        "Tags": ("p104", "multi_select"),
        "Deposit": ("p105", "number"),
    },
    "members": {
        "Joined": ("p106", "date"),
        "Paid up": ("p107", "checkbox"),
        "Home branch": ("p108", "relation"),
        "Note": ("p109", "rich_text"),
    },
    "branches": {
        "Staff": ("p110", "relation"),
        "Opened": ("p111", "date"),
        "Seats": ("p112", "number"),
    },
    "checkins": {
        "Condition": ("p113", "select"),
        "Late days": ("p114", "number"),
        "Damaged": ("p115", "checkbox"),
        "Photo": ("p116", "url"),
        "Ended": ("p117", "date"),
    },
    "notices": {
        "Posted": ("p118", "date"),
        "Body": ("p119", "rich_text"),
        "Audience": ("p120", "multi_select"),
    },
}


# relation property id -> the collection it points at, those of `with_loan_checkins` and
# `with_member_branches` too.
_TARGETS = {
    "p003": "members", "p009": "loans", "p011": "members", "p016": "loans",
    "p018": "checkins", "p019": "branches", "p108": "branches", "p110": "members",
    "%3AkP%60": "members", "tL%7Cq": "loans",
}

# rollup property id -> what the API says of it. Its two ids are decoded, where the key of a
# property is encoded: `:kP`` for `%3AkP%60`.
_ROLLUPS = {
    "p102": {"function": "show_original",
             "relation_property_id": "p003", "relation_property_name": "Member",
             "rollup_property_id": "p008", "rollup_property_name": "Left"},
    "%5Bb%3F": {"function": "show_original",
                "relation_property_id": "tL|q", "relation_property_name": "Tool",
                "rollup_property_id": ":kP`", "rollup_property_name": "Keeper"},
}

# What `with_borrowers` adds: a relation of loans, and a rollup of checkins that shows it.
KEEPER = ("%3AkP%60", "relation")
TOOL = ("tL%7Cq", "relation")
BORROWER = ("%5Bb%3F", "rollup")


def _schema_body(pid: str, kind: str) -> dict[str, Any]:
    if kind == "rollup":
        return dict(_ROLLUPS.get(pid, {}))
    if kind != "relation" or pid not in _TARGETS:
        return {}
    return {"data_source_id": _DS[_TARGETS[pid]], "type": "single_property",
            "single_property": {}}


def schema(collection: str, extra: dict[str, tuple[str, str]] | None = None) -> dict:
    """The data source object as the API sends it, as `store_schema` keeps it."""
    props = {**SCHEMAS[collection], **(extra or {})}
    return {
        "object": "data_source",
        "id": _DS[collection],
        "properties": {
            name: {"id": pid, "name": name, "type": kind, kind: _schema_body(pid, kind)}
            for name, (pid, kind) in props.items()
        },
    }


def _api_value(kind: str, value: Any) -> Any:
    if kind in ("title", "rich_text"):
        return [{"type": "text", "text": {"content": value, "link": None},
                 "annotations": {}, "plain_text": value}]
    if kind == "multi_select":
        return [{"id": f"opt-{v}", "name": v} for v in value]
    if kind == "rollup":  # show_original of a checkbox, as `Member left` is
        return {"type": "array", "function": "show_original",
                "array": [{"type": "checkbox", "checkbox": v} for v in value]}
    if kind in ("status", "select"):
        return {"id": f"opt-{value}", "name": value} if value is not None else None
    if kind == "relation":
        return [{"id": v} for v in value]
    if kind == "date":
        return {"start": value, "end": None, "time_zone": None} if value else None
    return value


_EMPTY: dict[str, Any] = {"title": "", "status": None, "relation": [], "date": None, "number": None,
          "checkbox": False, "rich_text": "", "select": None, "multi_select": [],
          "url": None, "rollup": [], "people": [], "created_by": None, "last_edited_by": None,
          "verification": None}


class SyncDb:
    """The sync's side of the file: a writer connection and the five sources, their
    schemas given the properties of `extra` besides their own."""

    def __init__(
        self, path: Path, extra: dict[str, dict[str, tuple[str, str]]] | None = None
    ) -> None:
        self.path = path
        self.conn: sqlite3.Connection = db.open_writer(path)
        self.sources = {s.name: s for s in sources()}
        self.extra = extra or {}

    def close(self) -> None:
        self.conn.close()

    def register(self, names: Iterable[str] | None = None, *, at: str = NOW) -> None:
        """`data_sources` and `sync_state` rows and the schema of each collection."""
        for name in names if names is not None else SCHEMAS:
            source = self.sources[name]
            write.ensure_source(self.conn, source, title=name.title())
            write.store_schema(self.conn, source, schema(name, self.extra.get(name)), at)

    def put(
        self,
        collection: str,
        n: int,
        *,
        incomplete: dict[str, dict[str, int]] | None = None,
        edited: str = "2026-10-17T10:00:00.000Z",
        now: str = NOW,
        as_id: str | None = None,
        page_keys: dict[str, Any] | None = None,
        **values: Any,
    ) -> str:
        """Upsert page `n` (or the page `as_id`) with the named values; fields not
        given are empty. `page_keys` are keys of the page itself as the API gives
        them (`icon`, `parent`)."""
        props = {}
        for name, (pid, kind) in {**SCHEMAS[collection], **self.extra.get(collection, {})}.items():
            value = values.pop(name, _EMPTY[kind])
            props[pid] = {"id": pid, "type": kind, kind: _api_value(kind, value)}
        for pid, raw in values.pop("raw", {}).items():
            props[pid] = raw
        assert not values, f"no such field in {collection}: {sorted(values)}"
        page = {
            "id": as_id or page_id(n),
            "created_time": "2026-10-01T09:00:00.000Z",
            "last_edited_time": edited,
            **(page_keys or {}),
        }
        upsert_one(
            self.conn, self.sources[collection], page, props, page_version(props),
            incomplete, now,
        )
        return page["id"]

    def put_loose(
        self, n: int, title: str, now: str = NOW, page_keys: dict[str, Any] | None = None
    ) -> str:
        """Upsert page `n` outside databases into `pages`: its title alone, and
        `page_keys` as `put` takes them."""
        props = {"title": {"id": "title", "type": "title", "title": _api_value("title", title)}}
        page = {"id": page_id(n), "created_time": "2026-10-01T09:00:00.000Z",
                "last_edited_time": "2026-10-17T10:00:00.000Z", **(page_keys or {})}
        source = Source(name=db.PAGES, data_source_id=db.PAGES)
        upsert_one(self.conn, source, page, props, page_version(props), None, now)
        return page["id"]

    def gone(self, collection: str, ids: Iterable[str], at: str = NOW) -> int:
        return write.mark_gone(self.conn, self.sources[collection], list(ids), at)

    def succeed(self, collection: str, at: str, *, kind: str = "incremental") -> None:
        """A pass over the collection that ended without error, as the runner records it:
        the data source answered, so its status mark is cleared."""
        write.record_attempt(self.conn, collection, kind, at, None)
        write.record_source_http(self.conn, collection, None)
        write.record_success(self.conn, collection, at)

    def fail(
        self, collection: str, at: str, error: str | None, *, http: int | None = None
    ) -> None:
        """An attempt that failed with `error`; `http` is the status the data source
        itself answered (403 / 404), left as it was when not given."""
        write.record_attempt(self.conn, collection, "incremental", at, error)
        if http is not None:
            write.record_source_http(self.conn, collection, http)

    def full(self, collection: str, at: str, error: str | None = None) -> None:
        write.record_full(self.conn, collection, at, error)

    def last_read(self, collection: str, at: str) -> None:
        """The collection last read whole at `at`, by both kinds of pass: its data is
        as old as that."""
        self.succeed(collection, at)
        self.full(collection, at)

    def succeed_all(self, at: str = NOW) -> None:
        """Every collection synced at `at`, the pages outside databases with them."""
        for name in (*SCHEMAS, db.PAGES):
            self.succeed(name, at)
            self.full(name, at)

    def data_rev(self, collection: str) -> int:
        row = self.conn.execute(
            "SELECT data_rev FROM sync_state WHERE collection = ?", (collection,)
        ).fetchone()
        return row[0]


def with_loan_checkins(sync: SyncDb, old_log: str, at: str = "2026-10-18T08:05:00.000Z") -> Settings:
    """loans given a relation `Checkins` (`p018`) into the windowed checkins; loan 13
    points at checkin 41, in the database, and at `old_log`, which is not (older than
    the window), and the field is marked cut. The settings to read it with."""
    settings = settings_for(sync.path)
    srcs = tuple(
        dataclasses.replace(s, relations={**s.relations, "p018": "checkins"})
        if s.name == "loans" else s
        for s in settings.sources
    )
    write.store_schema(sync.conn, sync.sources["loans"],
                       schema("loans", {"Checkins": ("p018", "relation")}), at)
    sync.put("loans", 13, Name="Varnish it", raw={"p018": {
        "id": "p018", "type": "relation",
        "relation": [{"id": page_id(41)}, {"id": old_log}], "has_more": False,
    }}, incomplete={"p018": {"known": 2}})
    return dataclasses.replace(settings, sources=srcs)


def with_member_branches(sync: SyncDb, at: str = "2026-10-18T08:05:00.000Z") -> Settings:
    """members given a relation `Branch` (`p019`) into branches; Greta (member 1) is in
    the branch Hill (31) that `build` made. The settings to read it with."""
    settings = settings_for(sync.path)
    srcs = tuple(
        dataclasses.replace(s, relations={**s.relations, "p019": "branches"})
        if s.name == "members" else s
        for s in settings.sources
    )
    write.store_schema(sync.conn, sync.sources["members"],
                       schema("members", {"Branch": ("p019", "relation")}), at)
    sync.put("members", 1, Name="Greta", Status="Active", Loans=[page_id(11), page_id(12)],
             raw={"p019": {"id": "p019", "type": "relation", "relation": [{"id": page_id(31)}],
                           "has_more": False}})
    return dataclasses.replace(settings, sources=srcs)


def shown_pages(*pages: list[str]) -> dict[str, Any]:
    """The value of the rollup `Borrower` over `pages`, the ids each page it reads holds."""
    return {"id": BORROWER[0], "type": "rollup", "rollup": {
        "type": "array", "function": "show_original",
        "array": [{"type": "relation", "relation": [{"id": each} for each in ids]}
                  for ids in pages]}}


def with_borrowers(sync: SyncDb, function: str = "show_original") -> Settings:
    """loans given a relation `Keeper` into members, checkins a relation `Tool` into loans and
    a rollup `Borrower` of `function` that shows the keepers of its tools. The settings that
    declare the target of the rollup."""
    sync.extra = {**sync.extra, "loans": {"Keeper": KEEPER},
                  "checkins": {"Tool": TOOL, "Borrower": BORROWER}}
    for name in ("loans", "checkins"):
        raw = schema(name, sync.extra[name])
        if name == "checkins":
            raw["properties"]["Borrower"]["rollup"]["function"] = function
        write.store_schema(sync.conn, sync.sources[name], raw, NOW)
    greta, amos = page_id(1), page_id(2)
    sync.put("loans", 11, Name="Drill", Status="Open", Keeper=[greta])
    sync.put("loans", 12, Name="Bench saw", Status="Done", Keeper=[greta, amos])
    for n, visit, tools, shown in (
        (41, "Drill back", [11], [[greta]]),
        (42, "Both back", [11, 12], [[greta], [greta, amos]]),
        (43, "Nothing back", [], []),
    ):
        value = shown_pages(*shown)
        if function == "count":
            value["rollup"] = {"type": "number", "function": function, "number": len(shown)}
        value["rollup"]["function"] = function
        sync.put("checkins", n, Visit=visit, Start="2026-10-17", Tool=[page_id(t) for t in tools],
                 raw={BORROWER[0]: value})
    settings = settings_for(sync.path)
    return dataclasses.replace(settings, sources=tuple(
        dataclasses.replace(s, relations={**s.relations, BORROWER[0]: "members"})
        if s.name == "checkins" else s
        for s in settings.sources
    ))


def build(path: Path) -> SyncDb:
    """Five registered sources, a few pages each, every pass a success at NOW."""
    sync = SyncDb(path)
    sync.register()
    sync.put("members", 1, Name="Greta", Status="Active", Loans=[page_id(11), page_id(12)])
    sync.put("members", 2, Name="Amos", Status="Done", Left=True)
    sync.put("loans", 11, Name="Drill", Status="Open", Member=[page_id(1)],
             Due="2026-10-20", Fee=3)
    sync.put("loans", 12, Name="Bench saw", Status="Done", Member=[page_id(1)])
    sync.put("notices", 21, Title="Schedule", Member=[page_id(1)])
    sync.put("branches", 31, Name="Hill")
    sync.put("checkins", 41, Visit="Drill back", Start="2026-10-17T09:00:00+02:00",
             Loan=[page_id(11)])
    sync.succeed_all()
    return sync


def put_in_place(whole: SyncDb, sync: SyncDb) -> None:
    """The file of `whole` at the path of `sync`, whose own is gone; both are closed."""
    for each in (sync, whole):
        db.close_writer(each.conn, each.path)
    whole.path.rename(sync.path)


def build_wide(path: Path) -> SyncDb:
    """`build` with `WIDE_FIELDS` filled in."""
    sync = SyncDb(path, WIDE_FIELDS)
    sync.register()
    sync.put("members", 1, Name="Greta", Status="Active",
             Loans=[page_id(11), page_id(12)], Joined="2025-03-01",
             Note="prefers mornings",
             **dict[str, Any]({"Paid up": True, "Home branch": [page_id(31)]}))
    sync.put("members", 2, Name="Amos", Status="Done", Left=True, Joined="2024-07-15")
    sync.put("loans", 11, Name="Drill", Stage="Out", Member=[page_id(1)],
             Due="2026-10-20", Tags=["power", "heavy"], Deposit=20,
             **dict[str, Any]({"Member left": [False]}))
    sync.put("loans", 12, Name="Bench saw", Stage="Back", Status="Done",
             Member=[page_id(1)], Returned="2026-10-15",
             **dict[str, Any]({"Member left": [False]}))
    sync.put("notices", 21, Title="Schedule", Member=[page_id(1)],
             Posted="2026-10-12", Body="Closed on Mondays", Audience=["members"])
    sync.put("branches", 31, Name="Hill", Staff=[page_id(1)],
             Opened="2019-05-04", Seats=12)
    sync.put("checkins", 41, Visit="Drill back",
             Start="2026-10-17T09:00:00+02:00", Ended="2026-10-17T09:20:00+02:00",
             Loan=[page_id(11)], Condition="Worn", Damaged=False,
             Photo="https://example.invalid/drill.jpg", **dict[str, Any]({"Late days": 2}))
    sync.put_loose(61, "Loose note")
    sync.succeed_all()
    return sync
