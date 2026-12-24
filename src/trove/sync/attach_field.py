"""The files of a files property, for an `attach_file` that puts one there.

Notion takes the property as a whole list: what a PATCH leaves out is gone from the page.
So the list is made only of a page just read, and anew of another read before each time it
goes again (`FileList`): a person may have added or removed a file meanwhile, and the link
a hosted file is sent back with lives an hour. No name tells a file from another. The path
of its link does, the same in every read: its sha256 is kept (`path_hash`), never the link
nor the path, which no answer, row or log says (`_linkless`).
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from typing import Any, NamedTuple
from urllib.parse import urlsplit

from trove.flatten import file_url, hosted
from trove.notion import NotionClient, NotionHTTPError, WriteUncertain
from trove.settings import Source
from trove.sync.page_write import PageWrites
from trove.sync.pages import by_id
from trove.sync.write_journal import (
    Failed,
    Journal,
    Unknown,
    as_compared,
    before_repeat,
)
from trove.version import canonical_json
from trove.write_base import Refused
from trove.write_values import FILES_MAX, resolve

Files = list[dict[str, Any]]


class Field(NamedTuple):
    """A files property."""

    pid: str
    name: str

    @classmethod
    def asked(cls, stored: sqlite3.Row, key: Any) -> Field:
        """The one `key` names, by name or by id, in the schema of the `stored` page."""
        if not isinstance(key, str) or not key:
            raise Refused("invalid_value", "property must be the name of a files property")
        prop = resolve(json.loads(stored["schema_json"] or "{}"), key)
        if prop.get("type") != "files":
            raise Refused("invalid_value", f"property {prop['name']!r} is of type "
                                           f"{prop.get('type')}: only one of type files takes a file")
        return cls(prop["id"], prop["name"])

    def files(self, page: Mapping[str, Any]) -> Files:
        """What it holds in the page as just read; Refused where the page has it no more."""
        held = by_id(page.get("properties") or {}).get(self.pid) or {}
        files = held.get("files")
        if not isinstance(files, list):
            raise Refused("invalid_value", f"the page has no files property {self.name!r} now")
        return files

    def full(self, files: Files) -> None:
        """Refused where the property takes no file more."""
        if len(files) >= FILES_MAX:
            raise Refused("invalid_value", f"property {self.name!r} holds {len(files)} files, and "
                                           f"a write of it takes at most {FILES_MAX}")


def _path(element: Mapping[str, Any]) -> str | None:
    """The path of the link of a file Notion hosts; None for any other."""
    kind = element.get("type")
    held = element.get(kind) if isinstance(kind, str) and hosted(element) else None
    url = held.get("url") if isinstance(held, Mapping) else None
    return urlsplit(url).path if isinstance(url, str) else None


def path_hash(element: Mapping[str, Any]) -> str | None:
    """What a file Notion hosts is known by; None for any other, and one without a link."""
    path = _path(element)
    return hashlib.sha256(path.encode()).hexdigest() if path else None


def _known_by(element: Mapping[str, Any]) -> str:
    return path_hash(element) or str(file_url(element))


def names(files: Files) -> list[str]:
    return [str(one.get("name")) for one in files]


def named(files: Files, name: str) -> list[str]:
    """The `path_hash` of each hosted file called `name`, "" of one without a link."""
    return [path_hash(one) or "" for one in files
            if hosted(one) and as_compared(str(one.get("name"))) == as_compared(name)]


def missing(sent: Files, now: Files) -> list[str]:
    """The names of the files `sent` that the property does not hold `now`, each as many
    times as it was sent."""
    left, gone = Counter(map(_known_by, now)), []
    for one in sent:
        if left[_known_by(one)] > 0:
            left[_known_by(one)] -= 1
        else:
            gone.append(one)
    return names(gone)


def came(before: Files, now: Files, name: str) -> tuple[str | None, list[str]]:
    """The `path_hash` of the one file called `name` that is `now` beside those of `before`,
    None where not one is; and the names of what is not as asked."""
    new = list((Counter(named(now, name))
                - Counter(path_hash(one) or "" for one in before)).elements())
    gone = missing(before, now)
    return (new[0], gone) if len(new) == 1 and new[0] else (None, [*gone, name])


class FileList:
    """The list a PATCH of the property sends: `make` gives it of the files the page `held`
    as last read."""

    def __init__(self, client: NotionClient, page_id: str, field: Field,
                 make: Callable[[Files], Files]) -> None:
        self._client = client
        self._page_id = page_id
        self._field = field
        self._make = make
        self.held: Files = []
        # One object, changed in place by the look before a repeat: the client encodes the
        # body anew each time it sends it, after a 429 too (a test of the client holds it).
        self.sent: Files = []

    def read(self, page: Mapping[str, Any]) -> None:
        self.held = self._field.files(page)
        self.sent[:] = self._make(self.held)

    @contextmanager
    def read_anew(self, page: Mapping[str, Any], again: Callable[[], dict]) -> Iterator[None]:
        """The list made of `page`, and before each later time it is sent, or once the client
        paused since, of the page as `again` reads it. In place of the look of
        `Places.held`, which `again` is to take."""
        self.read(page)
        with before_repeat(self._client, lambda: self.read(again()),
                           since=self._client.looked_at()):
            yield

    def patch(self) -> tuple[dict, Files]:
        """The page as the PATCH answers it, and what the property holds there."""
        body = {"properties": {self._field.pid: {"files": self.sent}}}
        try:
            page = self._client.patch_page(self._page_id, body)
        except NotionHTTPError as exc:
            raise NotionHTTPError(exc.status, exc.code,
                                  _linkless(exc.message or "", self.sent)) from None
        try:
            return page, self._field.files(page)
        except Refused:
            raise WriteUncertain("it does not give the files property") from None


_LINK = re.compile(r"://|%3A%2F%2F|:\\/\\/|X-Amz-", re.IGNORECASE)
# A shorter part of a path is no id, and may be a word.
_ID_CHARS_MIN = 8


def _linkless(words: str, files: Files) -> str:
    """Notion's `words` on a list it refused, without a link or a part of one: it may say
    again what it was sent. The last part of a path is the name of the file."""
    ids = {part for one in files for part in (_path(one) or "").split("/")[:-1]
           if len(part) >= _ID_CHARS_MIN}
    return " ".join("<link>" if _LINK.search(word) or any(part in word for part in ids) else word
                    for word in words.split())


class Row(NamedTuple):
    """The row of Trove whose property is written: what `PageWrites.taken_in` takes a page
    in by."""

    writes: PageWrites
    page_id: str
    source: Source
    stored: sqlite3.Row

    def done(self, journal: Journal, field: Field, page: dict, after: Mapping[str, Any]) -> dict:
        """The write that left `page` taken in and its row `done`, `after` kept; what the
        answer says of the page since."""
        with journal.failed_once_sent():
            try:
                _page, version, fresh = self.writes.taken_in(
                    self.page_id, self.source, json.loads(self.stored["schema_json"]),
                    self.stored, [], page)
            except Failed as exc:
                # Not `failed`: a row that says so made nothing, and the file would be put
                # there twice.
                raise Unknown(f"property {field.name!r} was written, and the page could not be "
                              f"read after it ({exc.message})") from None
            journal.end("done", reason=None, version_after=version,
                        after_json=canonical_json(after))
        said: dict[str, Any] = {"version": version, "db_fresh": fresh}
        if lost := after.get("not_as_asked"):
            said |= {"not_as_asked": lost, "warning": (
                f"property {field.name!r} is not as asked after the write: {', '.join(lost)}. "
                "A person may have changed it meanwhile; nothing more was written: look at "
                "the page")}
        return said


class InField:
    """The end of a files property, as a place an `attach_file` puts its file in: as
    `attach.InBody` is, of the body. `page`: as `Places.allow_held` read it."""

    # The page read back once the request is answered.
    gets = 1
    behind = "the write"

    def __init__(self, client: NotionClient, journal: Journal, row: Row, field: Field, name: str,
                 page: dict) -> None:
        self.turn = client.write_turn
        journal.sends_list = True
        self._journal, self._row, self._field, self._name = journal, row, field, name
        self._page = page
        self._list = FileList(client, row.page_id, field, self._with_ours)
        self._list.held = field.files(page)

    def _with_ours(self, held: Files) -> Files:
        self._field.full(held)
        return [*held, {"name": self._name, "type": "file_upload",
                        "file_upload": {"id": self._upload_id}}]

    def takes(self) -> None:
        self._field.full(self._list.held)

    def would(self, made: Mapping[str, Any] | None) -> dict:
        ours = None if made is None else made["path_hash"]
        return {"property": self._field.name, "created": made is None, "beside": names(
            [one for one in self._list.held if ours is None or path_hash(one) != ours])}

    def held(self, page: dict, again: Callable[[], dict],
             upload_id: str) -> AbstractContextManager[None]:
        self._upload_id = upload_id
        return self._list.read_anew(page, again)

    def learnt(self) -> dict:
        """What the file is told by where the answer is lost: those of its name before it."""
        return {"namesakes": named(self._list.held, self._name)}

    def put(self) -> dict:
        self._page, now = self._list.patch()
        ours, lost = came(self._list.held, now, self._name)
        return {**({} if ours is None else {"path_hash": ours}),
                **({"not_as_asked": lost} if lost else {})}

    def found(self, made: Mapping[str, Any], page: dict | None, *, created: bool
              ) -> Mapping[str, Any]:
        assert page is not None  # the file was found in it (`Earlier._put_in`)
        self._page = page
        if not created:
            return made
        lost = missing(self._list.held, self._field.files(page))
        # Not `BY_NAME`: found by the call that put it there.
        return {"path_hash": made["path_hash"], **({"not_as_asked": lost} if lost else {})}

    def there(self, _made: Mapping[str, Any]) -> dict:
        return {"property": self._field.name}

    def done(self, kept: Mapping[str, Any], made: Mapping[str, Any]) -> dict:
        after = {key: held for key, held in {**kept, **made}.items() if key != "namesakes"}
        return {**self.there(made),
                **self._row.done(self._journal, self._field, self._page, after)}
