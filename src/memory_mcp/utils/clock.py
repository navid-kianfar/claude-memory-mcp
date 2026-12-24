"""The one clock memories are dated by: UTC, stored without a zone.

Memories travel between machines and the newest edit wins, so their dates must
mean the same instant everywhere. Tasks are different: they stay in the
project database's local time, because asoode, the calendar and working hours
are read by a person on this machine.

A DuckDB TIMESTAMP carries no zone, and binding an AWARE datetime to one casts
it through the session's local zone. Every value bound to a memory or
provenance column therefore goes through `to_utc` first.
"""

from datetime import datetime, timezone

#: The current instant for a memory or provenance column. Bare
#: `current_timestamp` would be cast to local time.
UTC_NOW_SQL = "(current_timestamp AT TIME ZONE 'UTC')"


def to_utc(value: datetime | None) -> datetime | None:
    """Naive UTC, ready to store or compare. A naive value is UTC already."""
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def aware_utc(value: datetime | None) -> datetime | None:
    """A stored value with its zone attached, so a reader cannot take it for
    local time."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def local_to_utc(value: datetime | None) -> datetime | None:
    """A naive LOCAL time, as older versions wrote it, in naive UTC.

    The zone was never recorded, so this machine's is the only one to assume.
    An hour the clocks repeat reads as its second pass, which is how DuckDB
    converts the same row in the store; the two must agree to the microsecond.
    """
    if value is None or value.tzinfo is not None:
        return to_utc(value)
    return max(to_utc(value.replace(fold=f).astimezone(timezone.utc)) for f in (0, 1))


def local_text_to_utc(value: object) -> object:
    """`local_to_utc` for an ISO string. Anything else comes back unchanged."""
    if not isinstance(value, str):
        return value
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return value
    return local_to_utc(parsed).isoformat()


__all__ = ["UTC_NOW_SQL", "to_utc", "aware_utc", "local_to_utc", "local_text_to_utc"]
