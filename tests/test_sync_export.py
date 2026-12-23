"""The Trove export: after a whole full pass the sync writes one file per
collection into `export_dir`, the answer of MCP `query` with no limit, published whole
or not at all.

Over the synthetic database of `db_fixtures.build`; the export directory is a fresh
one per test. Every id and value here is invented.
"""

from __future__ import annotations

import dataclasses
import errno
import json
import os
import shutil
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from db_fixtures import (
    NOW_DT,
    SyncDb,
    build_for_readers,
    ds_id,
    page_id,
    schema,
    settings_for,
    with_loan_checkins,
)
from support import FakeClock

from trove import answers, db, sources
from trove.answers import ANSWER_CHARS_MAX
from trove.catalog import Catalog
from trove.config import Scenarios
from trove.errors import DatabaseBusy
from trove.server import Tools
from trove.settings import Settings, Source
from trove.sync import export, write
from trove.sync.export import Exporter, exporter_for

FIRST = "2026-10-18T08:00:00.000Z"
LATER = "2026-10-18T08:05:00.000Z"
LATER_DT = datetime(2026, 10, 18, 8, 5, tzinfo=UTC)
# Every collection synced, the pages outside databases too: the export covers
# what the sync syncs (`sources.known`).
EXPORTED = ["loans", "members", "notices", "branches", "checkins", "pages"]


@pytest.fixture
def sync_db(tmp_path: Path) -> Iterator[SyncDb]:
    """The synthetic database given the properties the export's readers read: the
    export of the plain one breaks the readers' contract, and its gate publishes nothing."""
    folder = tmp_path / "sync"
    folder.mkdir()
    sync = build_for_readers(folder / "trove.db")
    yield sync
    sync.close()


@pytest.fixture
def settings(sync_db: SyncDb, out: Path) -> Settings:
    plain = settings_for(sync_db.path)
    return dataclasses.replace(plain, host=dataclasses.replace(plain.host, export_dir=out))


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW_DT)


@pytest.fixture
def ex(sync_db: SyncDb, settings: Settings, clock: FakeClock) -> Iterator[Exporter]:
    exporter = exporter_for(sync_db.conn, settings, clock=clock)
    assert exporter is not None
    yield exporter
    exporter.close()


def meta(sync_db: SyncDb) -> dict[str, str]:
    return dict(sync_db.conn.execute("SELECT key, value FROM sync_meta").fetchall())


def files(out: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in out.glob("*.json")}


def test_export_file_is_the_query_answer(ex: Exporter, settings: Settings, out: Path) -> None:
    assert ex.export() is True

    cat = Catalog(settings, now=lambda: NOW_DT)
    tools = Tools(cat, Scenarios())
    for name in EXPORTED:
        got = json.loads((out / f"{name}.json").read_text("utf-8"))
        got.pop("export_generated_at")
        got.pop("export_format")
        assert got == tools.query(name, limit=None, state="any", answer_chars=None)
    cat.close()
    assert sorted(files(out)) == sorted(f"{name}.json" for name in EXPORTED)


def test_the_file_is_byte_for_byte_the_answer_as_one_json_dumps_wrote_it(
    sync_db: SyncDb, out: Path
) -> None:
    """The readers take the file as it was when it was one `json.dumps` of the
    answer: the same keys in the same order, the same separators, the same text.
    Over a collection whose block says what it rests on (`truncated`,
    `outside_window`, `degraded`), and values not in ASCII."""
    plain = with_loan_checkins(sync_db, page_id(99))
    loans = schema("loans", {"Checkins": ("p018", "relation"), "Sparkle": ("tspk", "sparkle")})
    write.store_schema(sync_db.conn, sync_db.sources["loans"], loans, LATER)
    sync_db.put("loans", 14, Name="Café crème", Fee=2.5, Member=[page_id(1)],
                raw={"tspk": {"id": "tspk", "type": "sparkle", "sparkle": "x"}})
    settings = dataclasses.replace(plain, host=dataclasses.replace(plain.host, export_dir=out))
    exporter = Exporter(sync_db.conn, settings, clock=lambda: NOW_DT)
    assert exporter.export() is True
    exporter.close()

    cat = Catalog(settings, now=lambda: NOW_DT)
    tools = Tools(cat, Scenarios())
    for name in EXPORTED:
        answer = tools.query(name, limit=None, state="any", answer_chars=None)
        whole = json.dumps({"export_generated_at": FIRST, "export_format": 1, **answer},
                           ensure_ascii=False)
        assert (out / f"{name}.json").read_bytes() == whole.encode("utf-8")
    loans_answer = tools.query("loans", limit=None, state="any", answer_chars=None)
    cat.close()
    assert loans_answer["truncated"] and loans_answer["outside_window"]
    assert loans_answer["degraded"]


def test_a_file_goes_to_disk_in_pieces_not_as_one_text(
    ex: Exporter, sync_db: SyncDb, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer is not made into one text of the whole file, and that text into
    bytes, beside the answer itself: each write(2) takes at most a piece."""
    for n in range(40):
        sync_db.put("loans", 100 + n, Name="w" * (export.PIECE // 8), Status="Open")
    real = os.write
    sizes: list[int] = []

    def counted(fd: int, data: bytes) -> int:
        sizes.append(len(data))
        return real(fd, data)

    monkeypatch.setattr(os, "write", counted)

    assert ex.export() is True

    assert (out / "loans.json").stat().st_size > 4 * export.PIECE
    assert max(sizes) <= 2 * export.PIECE


@pytest.mark.parametrize("body", [
    {"export_generated_at": FIRST, "count": 2, "items": [{"a": "é", "b": [1, 2.5]}, {}],
     "fields_not_returned": {"x": None}},
    {"export_generated_at": FIRST, "items": []},
    {"export_generated_at": FIRST, "broken": "gone"},
])
def test_the_pieces_make_the_text_of_one_json_dumps(body: dict[str, Any]) -> None:
    assert "".join(export._pieces(body)) == json.dumps(body, ensure_ascii=False)


def test_the_reader_is_let_go_after_each_export(ex: Exporter, sync_db: SyncDb) -> None:
    """Between passes the export holds neither the collections it read nor its
    connection: the writer's close leaves the file whole without `close` of the export."""
    assert ex.export() is True

    db.close_writer(sync_db.conn, sync_db.path)

    assert not sync_db.path.with_name(f"{sync_db.path.name}-wal").exists()


def test_an_export_past_the_bound_of_a_query_answer_is_whole(
    ex: Exporter, sync_db: SyncDb, out: Path
) -> None:
    # The bound of an answer of the query tool is not the export's: its file is the
    # whole collection.
    for n in range(8):
        sync_db.put("loans", 100 + n, Name="w" * (ANSWER_CHARS_MAX // 4), Status="Open")

    assert ex.export() is True

    got = json.loads((out / "loans.json").read_text("utf-8"))
    assert got["returned"] == got["count"] == len(got["items"]) == 10
    assert "cut" not in got


def test_every_kind_of_value_goes_out_as_the_readers_take_it(ex: Exporter, out: Path) -> None:
    """A reader takes the values from the set, not from Notion: a date, a text, a
    multi-select, a number, a checkbox and a url, each in the form MCP gives."""
    assert ex.export() is True

    (notice,) = json.loads((out / "notices.json").read_text("utf-8"))["items"]
    assert notice["Posted"]["start"] == "2026-10-12"
    assert notice["Body"] == "Closed on Mondays"
    assert notice["Audience"] == ["members"]
    (entry,) = json.loads((out / "checkins.json").read_text("utf-8"))["items"]
    assert entry["Late days"] == 2
    assert entry["Damaged"] is False
    assert entry["Photo"] == "https://example.invalid/drill.jpg"
    assert entry["Condition"] == "Worn"


def test_pages_marked_not_exported_has_no_file_and_loses_the_old_one(
    sync_db: SyncDb, ex: Exporter, settings: Settings, out: Path, clock: FakeClock
) -> None:
    """`pages` is turned off as any collection is: an override with export = false."""
    assert ex.export() is True
    assert (out / "pages.json").exists()
    off = Source(name=db.PAGES, data_source_id=db.PAGES, export=False)
    settings = dataclasses.replace(settings, sources=(*settings.sources, off))
    exporter = Exporter(sync_db.conn, settings, clock=clock)
    try:
        assert exporter.export() is True
    finally:
        exporter.close()

    assert sorted(files(out)) == sorted(f"{name}.json" for name in EXPORTED if name != "pages")


def test_a_source_not_exported_has_no_file(sync_db: SyncDb, settings: Settings,
                                           out: Path, clock: FakeClock) -> None:
    """`export = false` on a source no reader takes keeps it out of the set."""
    private = Source(name="private", data_source_id=ds_id(9), export=False)
    settings = dataclasses.replace(settings, sources=(*settings.sources, private))
    exporter = Exporter(sync_db.conn, settings, clock=clock)
    try:
        assert exporter.export() is True
    finally:
        exporter.close()

    assert sorted(files(out)) == sorted(f"{name}.json" for name in EXPORTED)


def test_every_file_carries_one_stamp(ex: Exporter, sync_db: SyncDb, out: Path) -> None:
    ex.export()

    stamps = {json.loads(body)["export_generated_at"] for body in files(out).values()}
    assert stamps == {FIRST}
    recorded = meta(sync_db)
    assert recorded["export.last_at"] == FIRST
    assert recorded["export.last_error"] == ""


def test_files_are_640_and_no_tmp_left(ex: Exporter, out: Path) -> None:
    ex.export()

    assert {oct(p.stat().st_mode & 0o777) for p in out.glob("*.json")} == {"0o640"}
    assert list(out.glob(".*")) == []


@pytest.mark.parametrize("left", [
    pytest.param('{"export_generated_at": "2026-10-01T00:00:00.000Z", "it', id="cut"),
    pytest.param("", id="empty"),
])
def test_a_tmp_file_the_export_left_with_0644_does_not_lend_its_mode_to_the_export(
    ex: Exporter, out: Path, left: str
) -> None:
    """A temporary file a killed export left keeps its mode under O_TRUNC: the
    export makes its own file instead. A cut one begins as every export file does;
    an empty one is all a crash right after its creation leaves."""
    stale = out / ".loans.json.tmp"
    stale.write_text(left)
    stale.chmod(0o644)

    assert ex.export() is True

    assert oct((out / "loans.json").stat().st_mode & 0o777) == "0o640"
    assert not stale.exists()


@pytest.mark.parametrize("name", [".loans.json.tmp", f".{export.MANIFEST}.tmp"])
def test_a_tmp_name_taken_by_someone_else_refuses_the_export(
    ex: Exporter, sync_db: SyncDb, out: Path, name: str
) -> None:
    """A file at a tmp name that does not begin as the export's tmps do is someone
    else's: it is neither removed nor written over, and nothing is published."""
    theirs = out / name
    theirs.write_text("theirs")

    assert ex.export() is False

    assert theirs.read_text() == "theirs"
    assert files(out) == {}
    assert [p.name for p in out.glob(".*")] == [name]
    error = meta(sync_db)["export.last_error"]
    assert name in error and "not the export's" in error


def test_a_link_at_a_tmp_name_is_someone_elses(
    ex: Exporter, sync_db: SyncDb, out: Path, tmp_path: Path
) -> None:
    target = tmp_path / "elsewhere"
    target.write_text("")
    (out / ".members.json.tmp").symlink_to(target)

    assert ex.export() is False

    assert (out / ".members.json.tmp").is_symlink()
    assert target.read_text() == ""
    assert ".members.json.tmp" in meta(sync_db)["export.last_error"]


def test_the_manifest_begins_with_its_format(ex: Exporter, out: Path) -> None:
    assert ex.export() is True

    lines = (out / export.MANIFEST).read_text("utf-8").splitlines()
    assert lines == ["# trove export manifest v1", *sorted(f"{n}.json" for n in EXPORTED)]


def test_a_manifest_without_the_format_line_is_someone_elses(
    ex: Exporter, sync_db: SyncDb, out: Path
) -> None:
    """A file named as the manifest that does not begin with its format line is not
    read for a list of the export's files: nothing it names is removed or written
    over, it stays as it is, and the export says why."""
    (out / "members.json").write_text('{"export_generated_at": "x"}')
    (out / "foo.json").write_text("{}")
    theirs = "members.json\nfoo.json\n"
    (out / export.MANIFEST).write_text(theirs)

    assert ex.export() is False

    assert (out / export.MANIFEST).read_text() == theirs
    assert (out / "members.json").read_text() == '{"export_generated_at": "x"}'
    assert (out / "foo.json").read_text() == "{}"
    assert sorted(files(out)) == ["foo.json", "members.json"]
    assert list(out.glob(".*")) == []
    error = meta(sync_db)["export.last_error"]
    assert export.MANIFEST in error and "not the export's" in error


def test_a_link_at_the_manifest_is_someone_elses(
    ex: Exporter, sync_db: SyncDb, out: Path, tmp_path: Path
) -> None:
    """Even one to a file that begins as the manifest does."""
    target = tmp_path / "elsewhere"
    target.write_text("# trove export manifest v1\nmembers.json\n")
    (out / export.MANIFEST).symlink_to(target)

    assert ex.export() is False

    assert (out / export.MANIFEST).is_symlink()
    assert target.read_text() == "# trove export manifest v1\nmembers.json\n"
    assert files(out) == {}
    assert export.MANIFEST in meta(sync_db)["export.last_error"]


def test_a_gone_collection_is_published_broken(
    ex: Exporter, sync_db: SyncDb, out: Path, clock: FakeClock
) -> None:
    ex.export()
    sync_db.fail("notices", LATER, "Could not find database", http=404)  # its rows are held
    clock.now = LATER_DT

    assert ex.export() is True

    notes = json.loads((out / "notices.json").read_text("utf-8"))
    assert list(notes) == ["export_generated_at", "export_format", "broken"]
    assert notes["export_format"] == 1
    assert "Could not find database" in notes["broken"]
    assert {json.loads(body)["export_generated_at"] for body in files(out).values()} == {LATER}
    assert json.loads((out / "loans.json").read_text("utf-8"))["items"]  # the rest hold data
    assert list(out.glob(".*")) == []
    recorded = meta(sync_db)
    assert recorded["export.last_at"] == LATER
    assert recorded["export.last_error"].startswith(f"{LATER} notices: ")


def test_a_database_refusal_publishes_nothing(
    ex: Exporter, sync_db: SyncDb, out: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex.export()
    before = files(out)
    real = answers.query

    def busy_on_notes(catalog: Catalog, collection: str, **kwargs: Any) -> dict[str, Any]:
        if collection == "notices":
            raise DatabaseBusy(sync_db.path, "SQLITE_BUSY")
        return real(catalog, collection, **kwargs)

    monkeypatch.setattr(answers, "query", busy_on_notes)
    clock.now = LATER_DT

    assert ex.export() is False

    assert files(out) == before
    assert list(out.glob(".*")) == []
    recorded = meta(sync_db)
    assert recorded["export.last_error"].startswith(f"{LATER} notices: ")
    assert recorded["export.last_at"] == FIRST


@pytest.mark.parametrize(("read_first", "read_last"), [("loans", "notices"), ("notices", "loans")])
def test_a_page_moved_between_the_reads_of_two_collections_is_in_one_file(
    ex: Exporter, sync_db: SyncDb, settings: Settings, out: Path,
    monkeypatch: pytest.MonkeyPatch, read_first: str, read_last: str,
) -> None:
    """The daemon's thread moves a page between the two while the export runs: the
    whole set is of one moment, so the page is in one file, not in none or in two."""
    conn = sync_db.conn
    ordered = [s.name for s in sources.known(conn, settings)]
    between = min(read_first, read_last, key=ordered.index)
    ids = {name: ds for ds, name in conn.execute("SELECT id, collection FROM data_sources")}
    moved = conn.execute(
        "SELECT id FROM pages WHERE data_source_id = ? AND gone_at IS NULL ORDER BY id",
        (ids[read_last],)).fetchone()[0]
    real = answers.query

    def query(catalog: Catalog, collection: str, **kwargs: Any) -> dict[str, Any]:
        got = real(catalog, collection, **kwargs)
        if collection == between:
            with write.transaction(conn):
                conn.execute("UPDATE pages SET data_source_id = ? WHERE id = ?",
                             (ids[read_first], moved))
                conn.execute("UPDATE sync_state SET data_rev = data_rev + 1")
        return got

    monkeypatch.setattr(answers, "query", query)

    assert ex.export() is True

    def holding() -> list[str]:
        return [name.removesuffix(".json") for name, data in files(out).items()
                if any(item["id"] == moved for item in json.loads(data).get("items", []))]

    assert holding() == [read_last]
    monkeypatch.setattr(answers, "query", real)
    assert ex.export() is True
    assert holding() == [read_first]  # the next export has it where it went


def test_a_failing_collection_with_data_is_exported_with_its_error(
    ex: Exporter, sync_db: SyncDb, out: Path
) -> None:
    sync_db.fail("notices", LATER, "HTTP 500")  # no http=: the rows are still served

    assert ex.export() is True

    notes = json.loads((out / "notices.json").read_text("utf-8"))
    # The freshness of an answer names the collection beside its error (catalog._errors).
    assert notes["collection_freshness"]["attempt_error"] == "notices: HTTP 500"


def test_write_failure_records_error_and_sync_goes_on(
    ex: Exporter, sync_db: SyncDb, out: Path
) -> None:
    shutil.rmtree(out)  # the directory is gone

    assert ex.export() is False  # and nothing is raised

    recorded = meta(sync_db)
    assert recorded["export.last_error"].startswith(f"{FIRST} ")
    assert str(out) in recorded["export.last_error"]  # the OSError names the path
    assert "export.last_at" not in recorded  # nothing was ever published


def _short_writes(monkeypatch: pytest.MonkeyPatch, *, then_full_disk: bool) -> None:
    """write(2) takes half of what it is given, as it may on a full disk; with
    `then_full_disk` the next call on that file fails as a full disk does."""
    real = os.write
    written: set[int] = set()

    def short(fd: int, data: bytes) -> int:
        file = os.fstat(fd).st_ino  # an fd number is reused by the next file
        if then_full_disk and file in written:
            raise OSError(errno.ENOSPC, "No space left on device")
        written.add(file)
        return real(fd, bytes(data[: max(1, len(data) // 2)]))

    monkeypatch.setattr(os, "write", short)


def test_a_short_write_on_a_full_disk_publishes_nothing(
    ex: Exporter, sync_db: SyncDb, out: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    ex.export()
    before = files(out)
    clock.now = LATER_DT
    _short_writes(monkeypatch, then_full_disk=True)

    assert ex.export() is False

    assert files(out) == before
    assert list(out.glob(".*")) == []
    recorded = meta(sync_db)
    assert recorded["export.last_error"].startswith(f"{LATER} ")
    assert recorded["export.last_at"] == FIRST


def test_short_writes_still_write_the_whole_file(
    ex: Exporter, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_writes(monkeypatch, then_full_disk=False)

    assert ex.export() is True

    for body in files(out).values():
        assert json.loads(body)["export_generated_at"] == FIRST


def test_a_file_the_export_did_not_write_is_left_alone(ex: Exporter, out: Path) -> None:
    """The folder may hold other files: only what the export itself published
    before is ever removed."""
    (out / "foo.json").write_text("{}")
    (out / "keep.txt").write_text("x")

    assert ex.export() is True
    assert ex.export() is True

    assert (out / "foo.json").read_text() == "{}"
    assert (out / "keep.txt").exists()


def test_a_file_of_the_same_name_the_export_did_not_write_survives(
    ex: Exporter, sync_db: SyncDb, out: Path
) -> None:
    """A file named like a collection's, not in the manifest, is someone else's:
    that collection is not published over it, the rest are, and the journal says why."""
    (out / "loans.json").write_text('{"mine": true}')

    assert ex.export() is True

    assert (out / "loans.json").read_text() == '{"mine": true}'
    assert json.loads((out / "members.json").read_text("utf-8"))["items"]
    assert "loans.json" not in (out / export.MANIFEST).read_text("utf-8").split()
    assert list(out.glob(".*")) == []
    error = meta(sync_db)["export.last_error"]
    assert "loans" in error and "not the export's" in error


@pytest.mark.parametrize("given", [
    pytest.param("[" * 200_000, id="deep-nesting"),
    pytest.param('{"other": 1, "export_generated_at": "x"}', id="stamp-not-first"),
    pytest.param('[{"export_generated_at": "x"}]', id="not-an-object"),
    pytest.param('{"generated": "x"}', id="no-stamp-key"),
])
def test_a_file_without_a_manifest_that_is_not_an_export_is_someone_elses(
    ex: Exporter, sync_db: SyncDb, out: Path, given: str
) -> None:
    (out / "members.json").write_text(given)

    assert ex.export() is True

    assert (out / "members.json").read_text() == given
    assert "members.json" not in (out / export.MANIFEST).read_text("utf-8").split()


def test_a_big_file_without_a_manifest_is_judged_by_its_head(
    ex: Exporter, out: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An export file of an earlier version is known by how it begins: the export
    reads its first bytes, not the whole of a file that may be anyone's."""
    with (out / "members.json").open("wb") as file:
        file.write(b'{"export_generated_at": "2026-10-01T00:00:00.000Z", "items": [')
        file.truncate(256 * 1024 * 1024)  # sparse: big on paper, nothing on disk
    real = os.read
    taken: list[int] = []

    def counted(fd: int, n: int) -> bytes:
        data = real(fd, n)
        taken.append(len(data))
        return data

    monkeypatch.setattr(os, "read", counted)

    assert ex.export() is True

    assert sum(taken) <= 64
    assert json.loads((out / "members.json").read_text("utf-8"))["export_generated_at"] == FIRST


def test_a_file_of_a_version_that_wrote_no_format_is_the_exports(
    ex: Exporter, out: Path
) -> None:
    """The stamp stays the first key, so a set 0.3.2 left with no manifest is known by
    how it begins, and written over with the format."""
    (out / "members.json").write_text(
        '{"export_generated_at": "2026-10-01T00:00:00.000Z", "count": 0, "items": []}')

    assert ex.export() is True

    members = json.loads((out / "members.json").read_text("utf-8"))
    assert list(members)[:2] == ["export_generated_at", "export_format"]
    assert (members["export_generated_at"], members["export_format"]) == (FIRST, 1)


def test_a_link_to_an_export_file_is_someone_elses(
    ex: Exporter, out: Path, tmp_path: Path
) -> None:
    """A symlink is never taken for the export's, whatever it points at."""
    target = tmp_path / "elsewhere.json"
    target.write_text('{"export_generated_at": "x"}')
    (out / "members.json").symlink_to(target)

    assert ex.export() is True

    assert (out / "members.json").is_symlink()
    assert target.read_text() == '{"export_generated_at": "x"}'


def test_a_crash_before_the_manifest_leaves_the_published_files_the_exports(
    sync_db: SyncDb, ex: Exporter, settings: Settings, out: Path, clock: FakeClock,
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sync dies after the files are renamed and before the manifest names
    them: they are still the export's, and one no longer exported goes."""
    real = os.replace
    renamed: list[str] = []

    def dies_at_the_last_manifest(src: Any, dst: Any) -> None:
        if Path(dst).name == export.MANIFEST and renamed:
            raise OSError("killed")
        real(src, dst)
        if Path(dst).suffix == ".json":
            renamed.append(Path(dst).name)

    monkeypatch.setattr(os, "replace", dies_at_the_last_manifest)
    assert ex.export() is False
    assert (out / "loans.json").exists()
    monkeypatch.setattr(os, "replace", real)
    off = Source(name="loans", data_source_id=ds_id(1), export=False)
    without = dataclasses.replace(
        settings, sources=tuple(s for s in settings.sources if s.name != "loans") + (off,)
    )
    clock.now = LATER_DT
    exporter = Exporter(sync_db.conn, without, clock=clock)
    try:
        assert exporter.export() is True
    finally:
        exporter.close()

    assert not (out / "loans.json").exists()
    assert json.loads((out / "members.json").read_text("utf-8"))["export_generated_at"] == LATER
    assert meta(sync_db)["export.last_error"] == ""


def test_a_rename_that_fails_partway_says_the_set_is_mixed(
    sync_db: SyncDb, ex: Exporter, out: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set of files cannot be renamed at once: a rename that fails after another
    went through leaves the published files on two stamps. The error says which are
    on the new one, and the next export makes the set whole."""
    assert ex.export() is True
    real = os.replace
    renamed: list[str] = []

    def fails_at_the_second(src: Any, dst: Any) -> None:
        if Path(dst).suffix == ".json" and renamed:
            raise OSError("input/output error")
        real(src, dst)
        if Path(dst).suffix == ".json":
            renamed.append(Path(dst).name)

    monkeypatch.setattr(os, "replace", fails_at_the_second)
    clock.now = LATER_DT
    assert ex.export() is False

    stamps = {name: json.loads(body)["export_generated_at"] for name, body in files(out).items()}
    assert set(stamps.values()) == {FIRST, LATER}
    error = meta(sync_db)["export.last_error"]
    assert "mixed" in error and renamed[0] in error, error
    assert meta(sync_db)["export.last_at"] == FIRST

    monkeypatch.setattr(os, "replace", real)
    assert ex.export() is True
    assert {json.loads(body)["export_generated_at"] for body in files(out).values()} == {LATER}


def test_a_file_the_export_published_before_is_written_over(
    ex: Exporter, out: Path, clock: FakeClock
) -> None:
    assert ex.export() is True
    clock.now = LATER_DT

    assert ex.export() is True

    assert json.loads((out / "loans.json").read_text("utf-8"))["export_generated_at"] == LATER


def test_a_file_no_longer_exported_is_removed(
    sync_db: SyncDb, ex: Exporter, settings: Settings, out: Path, clock: FakeClock
) -> None:
    assert ex.export() is True
    assert (out / "loans.json").exists()
    off = Source(name="loans", data_source_id=ds_id(1), export=False)
    without = dataclasses.replace(
        settings, sources=tuple(s for s in settings.sources if s.name != "loans") + (off,)
    )
    exporter = Exporter(sync_db.conn, without, clock=clock)
    try:
        assert exporter.export() is True
    finally:
        exporter.close()

    assert not (out / "loans.json").exists()


def test_an_exporter_is_there_only_with_an_export_dir(
    sync_db: SyncDb, settings: Settings
) -> None:
    named = exporter_for(sync_db.conn, settings, clock=FakeClock(NOW_DT))
    assert named is not None
    named.close()
    assert exporter_for(sync_db.conn, settings_for(sync_db.path), clock=FakeClock(NOW_DT)) is None


def test_close_releases_the_reader(ex: Exporter, sync_db: SyncDb) -> None:
    ex.export()
    ex.close()
    ex.close()  # twice is fine

    db.close_writer(sync_db.conn, sync_db.path)

    assert not sync_db.path.with_name(f"{sync_db.path.name}-wal").exists()
