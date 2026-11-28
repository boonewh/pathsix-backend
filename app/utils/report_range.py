"""One date-range and time-zone contract for every report.

A report range is whole calendar days in the viewer's time zone, with both the
start and the end day included. Columns come in two kinds:

- instants (created_at, converted_on, deleted_at, activity timestamps) are naive
  UTC, so they are compared with the range converted to UTC;
- wall-clock values (interaction contact_date and follow_up, subscription and
  project dates) are the user's local time without a zone, so they are compared
  with the local range directly.
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.parser import isoparse

UTC = ZoneInfo("UTC")


def parse_zone(name):
    if name is None or name == "":
        return UTC
    if not isinstance(name, str) or len(name) > 64:
        raise ValueError("Invalid time zone")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError("Invalid time zone") from exc


def _parse_day(value, zone):
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError("Invalid date")
    if len(value) == 10:
        parsed = datetime.strptime(value, "%Y-%m-%d").date()
        if parsed.isoformat() != value:
            raise ValueError("Use YYYY-MM-DD dates")
        return parsed
    # Older callers sent ISO datetimes. A range is whole days, so take the day
    # that instant falls on in the viewer's zone.
    parsed = isoparse(value)
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(zone)
    return parsed.date()


def _to_utc(local, zone):
    return local.replace(tzinfo=zone).astimezone(timezone.utc).replace(tzinfo=None)


@dataclass(frozen=True)
class ReportRange:
    zone: ZoneInfo
    start: date | None  # first day, included
    end: date | None  # last day, included

    @property
    def local_start(self):
        return datetime.combine(self.start, time()) if self.start else None

    @property
    def local_end(self):
        """Exclusive upper bound: midnight after the last day."""
        return datetime.combine(self.end + timedelta(days=1), time()) if self.end else None

    @property
    def utc_start(self):
        return _to_utc(self.local_start, self.zone) if self.start else None

    @property
    def utc_end(self):
        return _to_utc(self.local_end, self.zone) if self.end else None

    def instant(self, column):
        """Conditions for a naive-UTC instant column."""
        conditions = []
        if self.start:
            conditions.append(column >= self.utc_start)
        if self.end:
            conditions.append(column < self.utc_end)
        return conditions

    def wall(self, column):
        """Conditions for a local wall-clock (or date-at-midnight) column."""
        conditions = []
        if self.start:
            conditions.append(column >= self.local_start)
        if self.end:
            conditions.append(column < self.local_end)
        return conditions

    def describe(self):
        return {
            "start_date": self.start.isoformat() if self.start else None,
            "end_date": self.end.isoformat() if self.end else None,
            "timezone": self.zone.key,
        }


def report_range(start=None, end=None, zone=UTC):
    first, last = _parse_day(start, zone), _parse_day(end, zone)
    if first and last and first > last:
        raise ValueError("Start date must be on or before end date")
    return ReportRange(zone, first, last)


def local_now(zone):
    """The viewer's current wall-clock time, naive."""
    return datetime.now(zone).replace(tzinfo=None)


def local_today(zone):
    return datetime.now(zone).date()
