"""Rules that turn stored fields into meaning.

Each rule here is one whose absence produces a plausible wrong answer rather
than an error, and each is parameterised by the config: a workspace names its
own dates, and a different workspace names different ones.
"""

from __future__ import annotations

import operator
import re
from copy import copy
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from typing import Any

from trove.config import Collection


@dataclass(frozen=True)
class Calendar:
    """What "today" and "a day" mean for one answer: a date and the zone it is in."""

    zone: tzinfo
    today: date

    def is_utc(self) -> bool:
        """Whether the clock of the zone is that of UTC, whatever its name, in every month of
        the last twenty years, which is more than a page of Notion is old."""
        return not any(datetime(year, month, 1, tzinfo=self.zone).utcoffset()
                       for year in range(self.today.year - 19, self.today.year + 1)
                       for month in range(1, 13))


# Stands in a value for what lies behind a missing page on the way of a path: it equals
# no operand, so such a value is neither empty nor anything a condition names.
UNSEEN = object()


class Reading(list):
    """A relation's value as a condition reads it, of a field or at the end of a path: the
    ids and the titles of the pages, flat. `stored` is the list of ids, which a list
    operand is compared with: `{"Author": [id]}` means that very list of ids. `texts` are
    the titles among them, which `contains` reads by a part; an id only whole. `lost`
    says that a page it needs is not held. `ids_known` says that its ids are all known
    all the same, so only the title of that page is not; `unseen` (a missing page on the
    way of a path) takes that away.

    `untitled` is given at the end of a path only, where a list operand may name the
    titles instead: `texts` as written, then the ids of the missing pages."""

    def __init__(
        self, ids: list[str], titles: list[str], stored: Any, lost: bool = False,
        unseen: bool = False, untitled: list[str] | None = None,
    ) -> None:
        hidden = [UNSEEN] if unseen else []
        super().__init__([*ids, *titles, *hidden])
        self.stored = [*stored, *hidden] if unseen else stored
        self.texts = titles
        self.untitled = None if untitled is None else [*untitled, *hidden]
        self.lost = lost or unseen
        self.ids_known = not unseen


class Reached(list):
    """The values a path that does not end in a relation reached from one item. `lost`
    says that a link on the way led to a page the database does not hold: a reference
    that leads nowhere, which is not "no value" (the same distinction `unresolved` makes
    for a lone relation). `texts` are the values `contains` reads by a part: a field
    holding one text. `stored` is what a list operand is compared with, the values
    themselves unless other spellings of ids stand beside them; `shown` is the same as the
    cells show it, which a list of texts is compared with. `ids_known` is as of
    `Reading`: a path ending in `id` knows the id of a missing page it ends at. `blank`
    says that the field at the end may hold an empty text."""

    def __init__(
        self, values: list[Any] | None = None, lost: bool = False,
        texts: list[str] | None = None, stored: Any = None,
        ids_known: bool = False, shown: Any = None, blank: bool = False,
    ) -> None:
        super().__init__(values or [])
        self.stored = list(self) if stored is None else stored
        self.shown = self.stored if shown is None else shown
        self.lost = lost
        self.texts = texts or []
        self.ids_known = ids_known
        self.blank = blank


_FLAGS = {True: object(), False: object()}


def apart(value: Any) -> Any:
    """`value` to be compared by: true and false, in a list of any depth too, each a mark that
    equals itself alone, for to Python they are 1 and 0. A value with none is itself; what is
    inside an object stays."""
    if isinstance(value, bool):
        return _FLAGS[value]
    if not isinstance(value, (list, tuple, set)) or isinstance(value, Reading):  # ids and names
        return value
    marked = [apart(each) for each in value]
    if all(map(operator.is_, marked, value)):
        return value
    if not isinstance(value, Reached):
        return type(value)(marked)
    out = copy(value)
    out[:] = marked
    out.stored, out.shown = apart(value.stored), apart(value.shown)
    return out


# How many of the ids outside the window an answer lists; the rest are counted. A
# long-running item points at thousands of old log entries, which no reader needs by name.
OUTSIDE_SAMPLE = 20


def outside_entry(ids: list[str]) -> dict[str, Any]:
    """`{"count": all of them, "ids": the first OUTSIDE_SAMPLE, "truncated": whether ids
    is fewer than count}`: the ids a relation holds beyond the window."""
    return {
        "count": len(ids), "ids": ids[:OUTSIDE_SAMPLE], "truncated": len(ids) > OUTSIDE_SAMPLE
    }


def date_of(item: dict[str, Any], field: str, collection: Collection) -> str | None:
    """Read a date out of a field by the rule declared for that field.

    Within one workspace a deadline is an object with the date inside it while a
    creation time is a plain string, so there is no single rule to guess.
    """
    value = item.get(field)
    key = collection.date_fields.get(field)
    if key:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value if isinstance(value, str) else None


_RELATIVE = re.compile(r"today(?:([+-])(\d+)d)?")
_START_OF = ("start_of_week", "start_of_month", "start_of_quarter")
# The start of a date given by its week with no day, which Python reads as the Monday. What a
# caller says so, in a condition or in a write, is no date; a value from Notion is read as it is.
WEEK_ALONE = re.compile(r"\d{4}-?W(?!\d\d-?\d(?!\d))")

DATE_FORMS = (
    "a date such as 2026-10-21, a time such as 2026-10-21T09:00:00+02:00, "
    "today, today+Nd, today-Nd, start_of_week, start_of_month or start_of_quarter"
)


def resolve_bound(text: str, calendar: Calendar | None) -> date | datetime | None:
    """What a date operand stands for, or None when it is none of the accepted forms.

    A day word counts from the calendar's today, so one query means the same thing
    whenever it is read; the week starts on Monday. A bound with a time is
    returned as an aware datetime, one without as a date — the two are compared
    differently (`compare_date`). A time with no offset is read in the calendar's
    zone. A week with no day (`WEEK_ALONE`) is no bound.
    """
    relative = _RELATIVE.fullmatch(text)
    if relative or text in _START_OF:
        if calendar is None:
            return None
        today = calendar.today
        if relative:
            sign, count = relative.groups()
            return today + timedelta(days=int(count or 0) * (-1 if sign == "-" else 1))
        if text == "start_of_week":
            return today - timedelta(days=today.weekday())
        if text == "start_of_month":
            return today.replace(day=1)
        return today.replace(month=3 * ((today.month - 1) // 3) + 1, day=1)
    if WEEK_ALONE.match(text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _instant(moment, _zone(calendar))


def instant_of(stored: str, calendar: Calendar | None) -> datetime | None:
    """The moment a stored date stands for, or None when the text is no date.

    The same reading `compare_date` gives a stored value against a bound with a
    time: a date alone is the start of that day, a time without an offset is the
    wall clock of the calendar's zone."""
    moment = _parse(stored)
    return None if moment is None else _instant(moment, _zone(calendar))


def compare_date(stored: str, bound: date | datetime, calendar: Calendar | None) -> int | None:
    """-1, 0 or 1 for a stored date against a bound; None when the stored text is
    no date, which puts the item outside every range.

    Against a bound without a time the stored value is the day it falls on in the
    calendar's zone: 23:30 at +02:00 and 00:30 at +02:00 are two days, and 23:30Z
    is the next day at +02:00. Against a bound with a time it is an instant, and a
    stored date alone is the start of that day.
    """
    zone = _zone(calendar)
    if isinstance(bound, datetime):
        left: Any = instant_of(stored, calendar)
        if left is None:
            return None
        right: Any = bound
    else:
        local = _local(stored, zone)
        if local is None:
            return None
        left, right = local.date(), bound
    return (left > right) - (left < right)


BUCKETS = ("day", "week", "month", "quarter", "weekday", "hour")


def bucket_of(stored: str, bucket: str, calendar: Calendar | None) -> str | int | None:
    """Which bucket of the calendar a stored date falls in, or None when it has none.

    Read in the calendar's zone, as `compare_date` reads it, so a filter by day and
    a count by day cut at the same midnight. Keys: day "2026-10-21"; week the
    Monday it starts on, "2026-10-19", so a week across New Year keeps one name;
    month "2026-10"; quarter "2026-Q4"; weekday 1..7 with Monday as 1; hour 0..23.
    A date with no time has no hour.
    """
    local = _local(stored, _zone(calendar))
    if local is None:
        return None
    day = local.date()
    try:
        if bucket == "day":
            return day.isoformat()
        if bucket == "week":
            return (day - timedelta(days=day.weekday())).isoformat()
    except OverflowError:
        return None
    if bucket == "month":
        return f"{day.year:04d}-{day.month:02d}"
    if bucket == "quarter":
        return f"{day.year:04d}-Q{(day.month - 1) // 3 + 1}"
    if bucket == "weekday":
        return day.isoweekday()
    if bucket == "hour":
        return None if _is_date_only(stored) else local.hour
    raise ValueError(f"unknown bucket {bucket!r}")


def _is_date_only(stored: str) -> bool:
    try:
        date.fromisoformat(stored)
    except ValueError:
        return False
    return True


def _parse(stored: str) -> datetime | None:
    try:
        return datetime.fromisoformat(stored)
    except ValueError:
        return None


def _instant(moment: datetime, zone: tzinfo) -> datetime:
    """The moment with its offset; a time without one is the wall clock of `zone`.

    The offset is fixed for the date, not left to the zone: two times that share a
    zone with a name are compared by their wall clocks, which is wrong for an hour the
    clocks skip."""
    if moment.tzinfo:
        return moment
    offset = zone.utcoffset(moment)
    assert offset is not None
    return moment.replace(tzinfo=timezone(offset))


def _local(stored: str, zone: tzinfo) -> datetime | None:
    """The stored time as the wall clock of `zone` (no offset left on it), or None
    when it is no date or the move leaves the calendar: 9999-12-31T23:00-05:00 has
    no day at +02:00."""
    moment = _parse(stored)
    if moment is None:
        return None
    try:
        return moment.astimezone(zone).replace(tzinfo=None) if moment.tzinfo else moment
    except OverflowError:
        return None


def _zone(calendar: Calendar | None) -> tzinfo:
    return calendar.zone if calendar else UTC
