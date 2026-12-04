"""Pure timestamp scheduling for ``redate``.

Everything here works on plain datetimes and epoch seconds: no git, no
subprocess, no filesystem access. The scheduler knows one idea, the *business
time line*: the window is cut into segments that contain only allowed working
instants (Mon-Fri 09:30-18:30 by default), commits are placed on that line, and
only then is each position mapped back to a real instant. A gap therefore never
lands on a closed period - a Friday evening commit is followed by Monday
morning, not by Saturday.

The timezone is used per instant (``datetime.fromtimestamp(epoch, tz)``), never
baked once, so a window that spans a DST change produces strictly increasing
instants with the correct offset for each one.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo
from random import Random
from typing import Sequence
from zoneinfo import ZoneInfo

WEEKDAY_NAMES: tuple[str, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

_WEEKDAY_LOOKUP: dict[str, int] = {}
for _index, _name in enumerate(WEEKDAY_NAMES):
    _WEEKDAY_LOOKUP[_name] = _index
for _index, _name in enumerate(
    ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
):
    _WEEKDAY_LOOKUP[_name] = _index

DEFAULT_WORKDAYS: frozenset[int] = frozenset({0, 1, 2, 3, 4})
ALL_WORKDAYS: frozenset[int] = frozenset(range(7))
DEFAULT_HOURS: tuple[time, time] = (time(9, 30), time(18, 30))
DEFAULT_MIN_GAP = 4 * 60
DEFAULT_JITTER = 7 * 60
MODES: tuple[str, ...] = ("even", "proportional")

_DURATION_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")


class ScheduleError(ValueError):
    """The requested schedule is impossible or malformed."""


@dataclass(frozen=True)
class Window:
    """The half-open instant range ``[start, end)`` the commits are spread over."""

    start: datetime
    end: datetime


@dataclass(frozen=True)
class Segment:
    """An allowed stretch of the business time line, in absolute epoch seconds."""

    start: int
    end: int

    @property
    def length(self) -> int:
        return self.end - self.start


@dataclass(frozen=True)
class ScheduleConfig:
    mode: str = "even"
    workdays: frozenset[int] = DEFAULT_WORKDAYS
    hours: tuple[time, time] | None = DEFAULT_HOURS
    min_gap: int = DEFAULT_MIN_GAP
    jitter: int = DEFAULT_JITTER
    seed: int = 0


@dataclass(frozen=True)
class Placement:
    """One commit's slot on the business time line."""

    index: int
    epoch: int
    instant: datetime


# --------------------------------------------------------------------------
# Parsing helpers - all of them raise ScheduleError with a usable message.
# --------------------------------------------------------------------------


def parse_duration(text: str) -> int:
    """Parse ``4m``, ``90s``, ``1h``, ``1h30m`` or a bare number of minutes."""

    value = text.strip().lower()
    if not value:
        raise ScheduleError("duration must not be empty")
    if value.isdigit():
        return int(value) * 60
    match = _DURATION_RE.match(value)
    if match is None or not any(match.groups()):
        raise ScheduleError(
            f"invalid duration {text!r}: use a number of minutes (4) or a suffix (4m, 90s, 1h, 1h30m)"
        )
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def parse_workdays(text: str) -> frozenset[int]:
    """Parse ``all`` or a comma-separated list such as ``mon,tue,fri``."""

    value = text.strip().lower()
    if not value:
        raise ScheduleError("--workdays must not be empty")
    if value == "all":
        return ALL_WORKDAYS
    selected: set[int] = set()
    for part in value.split(","):
        name = part.strip()
        if not name:
            raise ScheduleError(f"invalid --workdays {text!r}: empty entry")
        if name not in _WEEKDAY_LOOKUP:
            allowed = ", ".join(WEEKDAY_NAMES)
            raise ScheduleError(f"unknown weekday {name!r}: use {allowed} or all")
        selected.add(_WEEKDAY_LOOKUP[name])
    if not selected:
        raise ScheduleError("--workdays selected no day at all")
    return frozenset(selected)


def parse_hours(text: str) -> tuple[time, time]:
    """Parse a daily window such as ``09:30-18:30``."""

    value = text.strip()
    if value.lower() == "all":
        return (time(0, 0), time(23, 59, 59))
    separator = "-"
    if separator not in value:
        raise ScheduleError(f"invalid --hours {text!r}: expected HH:MM-HH:MM, e.g. 09:30-18:30")
    start_text, _, end_text = value.partition(separator)
    start = _parse_clock(start_text, text)
    end = _parse_clock(end_text, text)
    if end <= start:
        raise ScheduleError(
            f"invalid --hours {text!r}: the end {end.strftime('%H:%M')} is not after "
            f"the start {start.strftime('%H:%M')} (overnight windows are not supported)"
        )
    return (start, end)


def _parse_clock(text: str, original: str) -> time:
    parts = text.strip().split(":")
    if len(parts) not in (2, 3):
        raise ScheduleError(f"invalid time {text!r} in --hours {original!r}: expected HH:MM")
    try:
        numbers = [int(part) for part in parts]
    except ValueError as error:
        raise ScheduleError(
            f"invalid time {text!r} in --hours {original!r}: expected numbers, not letters"
        ) from error
    if len(numbers) == 2:
        numbers.append(0)
    hours, minutes, seconds = numbers
    if not (0 <= hours <= 23 and 0 <= minutes <= 59 and 0 <= seconds <= 59):
        raise ScheduleError(f"invalid time {text!r} in --hours {original!r}: out of range")
    return time(hours, minutes, seconds)


def local_timezone() -> tzinfo:
    """Best-effort IANA zone for the machine's local time.

    ``TZ`` wins when it names a zone; otherwise the ``/etc/localtime`` symlink
    is used, which is how macOS and most Linux distributions record it. A fixed
    offset is only the last resort, and it cannot be DST-correct - callers pass
    ``--tz`` when that matters.
    """

    candidates: list[str] = []
    tz_env = os.environ.get("TZ")
    if tz_env:
        candidates.append(tz_env.lstrip(":"))
    symlink_target = _zoneinfo_from_localtime()
    if symlink_target:
        candidates.append(symlink_target)
    for name in candidates:
        try:
            return ZoneInfo(name)
        except (ValueError, KeyError, OSError):
            continue
    fallback = datetime.now().astimezone().tzinfo
    if fallback is None:
        return ZoneInfo("UTC")
    return fallback


def _zoneinfo_from_localtime() -> str | None:
    try:
        target = os.path.realpath("/etc/localtime")
    except OSError:
        return None
    marker = "/zoneinfo/"
    if marker not in target:
        return None
    return target.split(marker, 1)[1]


# --------------------------------------------------------------------------
# The business time line.
# --------------------------------------------------------------------------


def build_segments(
    window: Window,
    tz: tzinfo,
    workdays: frozenset[int],
    hours: tuple[time, time] | None,
) -> tuple[Segment, ...]:
    """Cut ``window`` into the stretches that are allowed working time."""

    start_epoch = _epoch(window.start)
    end_epoch = _epoch(window.end)
    if end_epoch <= start_epoch:
        raise ScheduleError(
            f"the window ends before it starts: {window.start.isoformat()} .. {window.end.isoformat()}"
        )

    if hours is None and workdays == ALL_WORKDAYS:
        return (Segment(start_epoch, end_epoch),)

    local_start = window.start.astimezone(tz)
    local_end = window.end.astimezone(tz)
    first_day: date = local_start.date() - timedelta(days=1)
    last_day: date = local_end.date() + timedelta(days=1)

    segments: list[Segment] = []
    day = first_day
    while day <= last_day:
        if day.weekday() in workdays:
            day_start, day_end = _day_edges(day, tz, hours)
            segment_start = max(start_epoch, _epoch(day_start))
            segment_end = min(end_epoch, _epoch(day_end))
            if segment_end > segment_start:
                segments.append(Segment(segment_start, segment_end))
        day += timedelta(days=1)

    if not segments:
        raise ScheduleError(
            f"no allowed working time in the window {window.start.isoformat()} .. "
            f"{window.end.isoformat()}: every day is closed by --workdays/--hours"
        )
    return tuple(segments)


def _day_edges(
    day: date, tz: tzinfo, hours: tuple[time, time] | None
) -> tuple[datetime, datetime]:
    if hours is None:
        # A whole calendar day, so the next midnight is the exclusive edge. Using
        # the next date (not +24h) keeps 23h and 25h DST days correct.
        return (
            datetime.combine(day, time(0, 0), tzinfo=tz),
            datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=tz),
        )
    return (
        datetime.combine(day, hours[0], tzinfo=tz),
        datetime.combine(day, hours[1], tzinfo=tz),
    )


def in_business_time(epoch: int, segments: Sequence[Segment]) -> bool:
    """True when ``epoch`` falls inside one of the allowed segments."""

    for segment in segments:
        if segment.start <= epoch < segment.end:
            return True
    return False


# --------------------------------------------------------------------------
# Scheduling.
# --------------------------------------------------------------------------


def plan_schedule(
    originals: Sequence[int],
    window: Window,
    tz: tzinfo,
    config: ScheduleConfig,
) -> tuple[Placement, ...]:
    """Place ``len(originals)`` commits on the business time line of ``window``.

    ``originals`` is only read in ``proportional`` mode, where the original
    spacing between commits is preserved. The returned placements are strictly
    increasing, all inside an allowed segment, and inside ``window``.
    """

    count = len(originals)
    if count == 0:
        raise ScheduleError("nothing to schedule: no commits were selected")
    if config.mode not in MODES:
        raise ScheduleError(f"unknown mode {config.mode!r}: use one of {', '.join(MODES)}")
    segments = build_segments(window, tz, config.workdays, config.hours)
    available = sum(segment.length for segment in segments)

    # Strictly increasing timestamps need at least one second between commits;
    # a caller asking for --min-gap 0 still gets distinct instants.
    min_gap = max(1, config.min_gap)
    needed = (count - 1) * min_gap
    if count > 1 and available - 1 < needed:
        raise ScheduleError(_capacity_message(count, min_gap, needed, available, window, tz))

    positions = _base_positions(originals, count, available, config.mode)
    positions = _spread(positions, count, available, min_gap, config.jitter, config.seed)

    epochs = tuple(_instant_for(segments, position) for position in positions)
    instants = tuple(datetime.fromtimestamp(epoch, tz) for epoch in epochs)
    placements = tuple(
        Placement(index=index, epoch=epoch, instant=instant)
        for index, (epoch, instant) in enumerate(zip(epochs, instants, strict=True))
    )
    _assert_guarantees(placements, segments, window)
    return placements


def _base_positions(
    originals: Sequence[int], count: int, available: int, mode: str
) -> list[int]:
    last = available - 1
    if count == 1:
        return [last]
    if mode not in MODES:
        raise ScheduleError(f"unknown mode {mode!r}: use one of {', '.join(MODES)}")
    if mode == "proportional":
        first = originals[0]
        span = originals[-1] - first
        if span > 0:
            return [round((value - first) * last / span) for value in originals]
    return [round(index * last / (count - 1)) for index in range(count)]


def _spread(
    positions: Sequence[int],
    count: int,
    available: int,
    min_gap: int,
    jitter: int,
    seed: int,
) -> list[int]:
    """Apply seeded jitter, then re-normalise to a strictly increasing sequence."""

    last = available - 1
    if count == 1:
        # A single commit lands on the last business instant before the window ends.
        return [last]

    random_source = Random(seed)
    spread = max(0, jitter)
    values: list[int] = []
    for index, position in enumerate(positions):
        offset = round(random_source.uniform(-spread, spread)) if spread else 0
        lower_bound = (values[-1] + min_gap) if values else 0
        candidate = max(position + offset, lower_bound, 0)
        values.append(candidate)

    if values[-1] > last:
        values[-1] = last
        for index in range(count - 2, -1, -1):
            values[index] = min(values[index], values[index + 1] - min_gap)
    if values[0] < 0:
        raise ScheduleError(
            "internal scheduling error: the jitter could not be normalised inside the window"
        )
    return values


def _instant_for(segments: Sequence[Segment], position: int) -> int:
    remaining = position
    for segment in segments:
        if remaining < segment.length:
            return segment.start + remaining
        remaining -= segment.length
    raise ScheduleError("internal scheduling error: a slot fell outside the business time line")


def _assert_guarantees(
    placements: Sequence[Placement], segments: Sequence[Segment], window: Window
) -> None:
    epochs = [placement.epoch for placement in placements]
    for previous, current in zip(epochs, epochs[1:], strict=False):
        if current <= previous:
            raise ScheduleError(
                f"internal scheduling error: timestamps are not strictly increasing "
                f"({previous} -> {current})"
            )
    start_epoch = _epoch(window.start)
    end_epoch = _epoch(window.end)
    if epochs[0] < start_epoch:
        raise ScheduleError("internal scheduling error: the first commit is before the window")
    if epochs[-1] > end_epoch:
        raise ScheduleError("internal scheduling error: the last commit is after the window")
    for epoch in epochs:
        if not in_business_time(epoch, segments):
            raise ScheduleError(
                f"internal scheduling error: {epoch} is outside every allowed working segment"
            )


def _capacity_message(
    count: int,
    min_gap: int,
    needed: int,
    available: int,
    window: Window,
    tz: tzinfo,
) -> str:
    start = window.start.astimezone(tz).isoformat()
    end = window.end.astimezone(tz).isoformat()
    return (
        f"insufficient working time: {count} commits with a {_minutes(min_gap)} minimum gap "
        f"need {_minutes(needed)}, but only {_minutes(available)} is available in the window "
        f"({start} .. {end}, {zone_label(tz)}). Widen --days/--start/--end, lower --min-gap, "
        f"or pass --any-hours."
    )


def _minutes(seconds: int) -> str:
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds / 60:.1f}m"


def _epoch(moment: datetime) -> int:
    return int(moment.timestamp())


def zone_label(tz: tzinfo) -> str:
    key = getattr(tz, "key", None)
    if isinstance(key, str):
        return key
    return str(tz)
