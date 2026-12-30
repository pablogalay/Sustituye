"""Single source of truth for time in the application.

Two kinds of temporal values exist and must never be mixed:

* Local calendar dates of school activity (an absence's ``date``, a corridor duty's
  ``date``): plain ``datetime.date`` values meaning "that day in Madrid". They carry
  no time zone and are never converted.
* Instants (``created_at``, ``sent_at``, token expiry, backup timestamps): timezone-aware
  ``datetime`` values in UTC, stored as ``timestamptz`` and serialised with an offset.

"Today" is always the current date in Europe/Madrid, never the server's local date nor
the UTC date: between 00:00 and 01:00 (02:00 in summer) Madrid time the UTC date is
still the previous day.
"""
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

SCHOOL_TZ = ZoneInfo('Europe/Madrid')


def now_utc() -> datetime:
    """Current instant as an aware UTC datetime."""
    return datetime.now(timezone.utc)


def ensure_utc(value: datetime) -> datetime:
    """Normalises an instant to aware UTC. Naive values are UTC by convention in this
    codebase (legacy rows and SQLite drop the offset), so they are tagged, not shifted."""
    if value.tzinfo is None: return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def local_date(instant: datetime) -> date:
    """Calendar date in Madrid of a given instant."""
    return ensure_utc(instant).astimezone(SCHOOL_TZ).date()


def today_local(now: datetime | None = None) -> date:
    """Today's date in Madrid. ``now`` lets tests pin the instant."""
    return local_date(now if now is not None else now_utc())
