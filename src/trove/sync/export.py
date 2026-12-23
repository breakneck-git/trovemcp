"""The Trove export.

After every whole full pass the sync writes into `export_dir` one file per
collection synced (`sources.known`, discovered ones too) that no override marks
`export = false`: `<collection>.json`, the answer of MCP
`query(<collection>, state="any")` with no limit, after `export_generated_at` and
`export_format`, the number of the form the file has (`contract.EXPORT_FORMAT`). The
answer is made by `answers.query` over a `Catalog` of its own (a `mode=ro`
reader of the same database): the code is the MCP's, so the contract is one.

The set is of one state of the database: every file is read in one read transaction
(`Catalog.one_state`), whatever is written meanwhile.

The set is published whole or not at all, up to its renames. Every file is written
to a hidden tmp beside it first. A collection that cannot be read (gone: a 404; no schema) gets
the file `{"export_generated_at", "export_format", "broken": <reason>}`, as MCP answers for it, and the
set is published with `export.last_error` naming it. When the database refuses the
reader, an answer breaks the readers' contract ([export.contract], `contract.py`), a write
fails or anything else goes wrong, the tmps are removed, nothing is
renamed, `export.last_error` in `sync_meta` says why and `export.last_at` stays where
it was: readers stay on the last whole set, and its `freshness.success_at` ages under
their thresholds. A collection whose last attempt failed but whose rows are held is
no refusal: it is exported, and its `freshness` says so.

A file is written over only when the last published set had it (the manifest) or
when there is none of its name. A `<collection>.json` the export did not write is
someone else's: that collection is left out of the set, the file is left as it is
and `export.last_error` names it. A folder with no manifest at all is one an earlier
version wrote: there a regular file that begins as every version wrote the body,
`{"export_generated_at": "`, is the export's too. Only that head is read: the file
may be anyone's, of any size or shape.

The manifest begins with its format line, `# trove export manifest v1`. A file of its
name that does not (or is no regular file: a link, a folder) is someone else's: it is
never read for a list of the export's files nor written over, and the export
publishes nothing, with `export.last_error` naming it. So is a file at a tmp name
(`.<collection>.json.tmp`, `.trove-export.manifest.tmp`) unless it is a regular file
that is empty or begins as the export's file of that kind does: what a killed export
leaves, taken back and made anew.

The manifest is written before the renames, naming what was published and what is
about to be, and again after the strays go, naming the set: a sync killed between
the two leaves every file it renamed in the manifest, the export's for the next pass.

A reader may land between two renames and see two `export_generated_at`: it
compares the stamp across the files it read and, when they differ, reads them again
once. The files are renamed one by one, and a rename cannot be taken back: one that
fails after another went through leaves the set on two stamps until the next export
makes it whole, and `export.last_error` names the files published on the new one.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from trove import answers, db, sources
from trove.catalog import Catalog
from trove.errors import CollectionUnavailable, TroveError
from trove.settings import Settings
from trove.sync import contract, write

log = logging.getLogger("trove.sync")

# The `sync_meta` key of the last attempt's refusal ("" after a published set); the
# runner's heartbeat reads it. (The allow-list in db.py spells it too: it cannot import
# this module, which imports db.)
ERROR_KEY = "export.last_error"
# The names of the files the last published set had, one a line, in the export
# folder itself: only those are ever removed from it.
MANIFEST = "trove-export.manifest"
# Its first line: a file of that name that does not begin so is not the export's.
_MANIFEST_HEAD = b"# trove export manifest v1\n"
# How every export file begins, whatever version wrote it: the body goes through
# `json.dumps` with its default separators, the stamp key first. The format is the
# second key, so a file of a version that wrote none is still known by this head.
_HEAD = json.dumps({"export_generated_at": ""}, ensure_ascii=False)[:-2].encode("utf-8")
# How much of a file is gathered before a write(2): the file goes to disk in pieces
# of about this size, never as one text of the whole answer.
PIECE = 1 << 20


class NotTheExports(Exception):
    """A file in the export folder the export did not write stands where it would
    write: it is left as it is and the set is not published."""

    def __init__(self, name: str) -> None:
        super().__init__(f"{name} in the export folder is not the export's")


class Exporter:
    """Writes the export of `settings` into its host's `export_dir`.

    `conn` is the sync's writer, used only for `sync_meta`; the answers are read by a
    `Catalog` made for each export and closed after it: between passes the export
    holds neither the collections it read nor a connection.
    """

    def __init__(
        self, conn: sqlite3.Connection, settings: Settings, *, clock: Callable[[], datetime]
    ) -> None:
        if settings.host.export_dir is None:
            raise ValueError("an Exporter needs a host with export_dir")
        self._conn = conn
        self._settings = settings
        self._clock = clock
        self._dir: Path = settings.host.export_dir
        self._catalog: Catalog | None = None

    def export(self) -> bool:
        """Write and publish the set; whether it was published."""
        stamp = db.stamp(self._clock())
        pending: list[tuple[Path, Path]] = []
        # The files renamed over so far: published on this stamp.
        renamed: list[str] = []
        refused: list[str] = []
        breaches: list[str] = []
        foreign: dict[str, str] = {}
        error: str | None = None
        try:
            before = self._published_before()
            catalog = self._open()
            # The daemon writes in a thread of its own meanwhile: a page it moves from
            # one collection to another is in one file of the set, not in none or two.
            with catalog.one_state():
                for source in sources.known(self._conn, self._settings):
                    if not source.export:
                        continue
                    final = self._dir / f"{source.name}.json"
                    if not _ours(final, before):
                        # A file of that name the export did not publish is someone
                        # else's: it is left as it is, and so is the collection.
                        reason = f"{final.name} in the export folder is not the export's"
                        foreign[source.name] = reason
                        refused.append(f"{source.name}: {reason}")
                        log.warning("export: %s not published: %s", source.name, reason)
                        continue
                    try:
                        answer = answers.query(catalog, source.name, limit=None, state="any",
                                               answer_chars=None)
                    except CollectionUnavailable as exc:
                        # One collection that cannot be read does not hold up the rest: its
                        # file says so in the block MCP gives an unreadable collection.
                        answer = {"broken": exc.reason}
                        refused.append(f"{source.name}: {exc.reason}")
                        log.warning("export: %s is broken: %s", source.name, exc.reason)
                    except TroveError as exc:
                        error = f"{stamp} {source.name}: {exc}"
                        log.warning("export not published: %s: %s", source.name, exc)
                        break
                    body = {"export_generated_at": stamp,
                            "export_format": contract.EXPORT_FORMAT, **answer}
                    if "broken" not in answer:  # a broken file goes out, and says why
                        breaches += contract.check(self._settings.export_contract, source.name, body)
                    tmp = self._dir / f".{source.name}.json.tmp"
                    # Listed once made: a tmp name someone else holds is never removed.
                    _write(tmp, _pieces(body), _HEAD)
                    pending.append((tmp, final))
            if error is None:
                # A contract collection the set lacks (export = false, renamed) would
                # vanish for its readers: the file left from before goes as a stray.
                exported = {final.stem for _, final in pending}
                breaches += [f"{name}: {foreign.get(name, 'not in the set')}"
                             for name in self._settings.export_contract
                             if name not in exported]
            if error is None and breaches:
                # What the readers cannot take is not published.
                error = f"{stamp} contract: {'; '.join(breaches)}"
                log.warning("export not published: %s", error)
            if error is None:
                published = {final.name for _, final in pending}
                # Named before it is renamed: a crash past here leaves no file of
                # the export that the next pass would take for someone else's.
                self._remember((before or set()) | published)
                for tmp, final in pending:
                    os.replace(tmp, final)
                    renamed.append(final.name)
                # Only what this export published before goes: the folder may
                # hold files of others.
                for name in sorted((before or set()) - published):
                    (self._dir / name).unlink(missing_ok=True)
                self._remember(published)
        except NotTheExports as exc:
            log.warning("export not published: %s", exc)
            error = f"{stamp} {exc}"
        except Exception as exc:
            log.exception("export failed")
            error = f"{stamp} {exc}"
            if renamed:
                # Past the first rename there is no going back: the set is mixed
                # until the next export makes it whole.
                error += (f"; the set is mixed: {', '.join(renamed)} published at {stamp},"
                          " the rest as before")
        finally:
            self.close()
        if error is not None:
            for tmp, _ in pending:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            self._record(error=error)
            return False
        self._record(error=f"{stamp} {'; '.join(refused)}" if refused else "", at=stamp)
        return True

    def close(self) -> None:
        """Close the reader, so the writer's close can leave the file in rollback mode."""
        if self._catalog is not None:
            self._catalog.close()
            self._catalog = None

    def _published_before(self) -> set[str] | None:
        """The names the last published set had, from the folder's manifest; None
        when the folder has none."""
        path = self._dir / MANIFEST
        if not os.path.lexists(path):
            return None
        data = _read_if_begins(path, _MANIFEST_HEAD, whole=True)
        if data is None:
            raise NotTheExports(MANIFEST)
        text = data[len(_MANIFEST_HEAD):].decode("utf-8")
        # A name with a separator, or one that is not a file of the set, is not
        # one the export wrote: it is never removed.
        return {name for name in text.splitlines()
                if name.endswith(".json") and "/" not in name and not name.startswith(".")}

    def _remember(self, published: set[str]) -> None:
        tmp = self._dir / f".{MANIFEST}.tmp"
        names = "".join(f"{name}\n" for name in sorted(published))
        _write(tmp, [_MANIFEST_HEAD.decode("utf-8") + names], _MANIFEST_HEAD)
        os.replace(tmp, self._dir / MANIFEST)

    def _open(self) -> Catalog:
        if self._catalog is None:
            self._catalog = Catalog(self._settings, now=self._clock)
        return self._catalog

    def _record(self, *, error: str, at: str | None = None) -> None:
        """`sync_meta`: a database error of the writer goes out, as in a pass."""
        now = db.stamp(self._clock())
        with write.transaction(self._conn):
            if at is not None:
                db.set_meta(self._conn, "export.last_at", at, now)
            db.set_meta(self._conn, ERROR_KEY, error, now)


def exporter_for(
    conn: sqlite3.Connection, settings: Settings, *, clock: Callable[[], datetime]
) -> Exporter | None:
    """The host's exporter, or None when it names no `export_dir`."""
    if settings.host.export_dir is None:
        return None
    if not settings.export_contract:
        log.warning("export published without a readers' contract: no [export.contract]")
    return Exporter(conn, settings, clock=clock)


def _ours(path: Path, before: set[str] | None) -> bool:
    """Whether the export may write over `path`: there is none, the manifest names
    it, or, with no manifest, it is a file of an earlier version's export."""
    if not os.path.lexists(path):
        return True
    if before is not None:
        return path.name in before
    return _read_if_begins(path, _HEAD, whole=False) is not None


def _read_if_begins(path: Path, head: bytes, *, whole: bool) -> bytes | None:
    """What `path` holds (only `head` unless `whole`) when it is a regular file that
    begins with `head`; None when it is anything else.

    Only the head is read before the file is known: it may be anyone's, of any size
    or shape."""
    try:
        # O_NOFOLLOW: a link is never the export's; fstat on what was opened, so a
        # file swapped in after the check is not read for another.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:  # a link, unreadable
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None  # a folder, a pipe: never the export's
        data = b""
        while len(data) < len(head):
            chunk = os.read(fd, len(head) - len(data))
            if not chunk:
                break
            data += chunk
        if data != head:
            return None
        while whole and (chunk := os.read(fd, 1 << 16)):
            data += chunk
    except OSError:
        return None
    finally:
        os.close(fd)
    return data


def _left_by_the_export(path: Path, head: bytes) -> bool:
    """Whether the file at a tmp name is one a killed export left: a regular file,
    empty (made, then killed before a byte was written) or beginning with `head`."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISREG(info.st_mode) and info.st_size == 0:
        return True
    return _read_if_begins(path, head, whole=False) is not None


def _create(path: Path, head: bytes) -> int:
    """`path` made anew (O_EXCL), so its mode is this one: a file left there would
    keep its own under O_TRUNC. One a killed export left goes first; anyone else's
    stays, and the export is refused."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    try:
        return os.open(path, flags, 0o640)
    except FileExistsError:
        if not _left_by_the_export(path, head):
            raise NotTheExports(path.name) from None
    path.unlink()
    return os.open(path, flags, 0o640)


def _pieces(body: dict[str, Any]) -> Iterator[str]:
    """`json.dumps(body, ensure_ascii=False)` piece by piece, the same text: the
    keys around `items` as that call writes them, then each item on its own, so no
    text of the whole answer is made beside it."""
    items = body.get("items")
    if not isinstance(items, list):
        yield json.dumps(body, ensure_ascii=False)
        return
    keys = list(body)
    at = keys.index("items")
    # `{..., "items": []}` less its `[]}`: the text up to the list.
    head = {**{key: body[key] for key in keys[:at]}, "items": []}
    yield json.dumps(head, ensure_ascii=False)[:-3]
    yield "["
    for n, item in enumerate(items):
        yield (", " if n else "") + json.dumps(item, ensure_ascii=False)
    yield "]"
    after = {key: body[key] for key in keys[at + 1:]}
    yield ", " + json.dumps(after, ensure_ascii=False)[1:] if after else "}"


def _write(path: Path, pieces: Iterable[str], head: bytes) -> None:
    """The file whole on disk, readable by the owner and the group only; `pieces`
    make a text that begins with `head`, as every file at that tmp name the export
    makes does. They are gathered to about `PIECE` bytes a write.

    write(2) may take less than it is given (a full disk takes part and fails only on
    the next call): it is called until all is written, so a cut file is an error and
    is never published. A file this call made and could not finish is removed."""
    fd = _create(path, head)
    try:
        gathered = bytearray()
        for piece in pieces:
            gathered += piece.encode("utf-8")
            if len(gathered) >= PIECE:
                _write_all(fd, gathered)
                gathered.clear()
        _write_all(fd, gathered)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        path.unlink(missing_ok=True)
        raise
    os.close(fd)


def _write_all(fd: int, data: bytearray) -> None:
    rest = memoryview(data)
    while rest:
        rest = rest[os.write(fd, rest):]
