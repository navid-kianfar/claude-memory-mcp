"""The old -> new instant mapping that moves task dates with re-dated commits.

Pure: no git, no database. What a caller relies on is that the function never
runs backwards, that a time between two re-dated commits lands in working
hours like the commits do, and that the edges shift by the edge offset.
"""

from datetime import datetime, time, timezone
from random import Random

import pytest

from memory_mcp.redate import schedule
from memory_mcp.services.task_redate import (
    Anchor, TimeMapping, business_instant, business_position,
)

UTC = timezone.utc
HOURS = (time(9, 30), time(18, 30))
# Mon 2026-11-09 .. Sat 2026-11-14: five working days and a closed Saturday.
WINDOW = schedule.Window(
    start=datetime(2026, 11, 9, tzinfo=UTC), end=datetime(2026, 11, 14, tzinfo=UTC),
)


def _epoch(*parts: int) -> float:
    return datetime(*parts, tzinfo=UTC).timestamp()


@pytest.fixture
def segments():
    return schedule.build_segments(WINDOW, UTC, schedule.DEFAULT_WORKDAYS, HOURS)


@pytest.fixture
def anchors():
    # Old commits on one evening in 2021; new dates spread Mon..Fri in hours.
    return (
        Anchor(old=_epoch(2021, 3, 1, 20, 0), new=_epoch(2026, 11, 9, 10, 0)),
        Anchor(old=_epoch(2021, 3, 1, 21, 0), new=_epoch(2026, 11, 11, 17, 0)),
        Anchor(old=_epoch(2021, 3, 1, 22, 0), new=_epoch(2026, 11, 13, 18, 0)),
    )


def test_an_anchor_maps_exactly_to_its_new_date(segments, anchors):
    mapping = TimeMapping(anchors, segments)
    for anchor in anchors:
        assert mapping.map(anchor.old) == pytest.approx(anchor.new)


def test_the_mapping_never_runs_backwards(segments):
    rng = Random(7)
    olds = sorted(rng.uniform(_epoch(2021, 3, 1), _epoch(2021, 3, 8)) for _ in range(12))
    line_length = business_position(segments, WINDOW.end.timestamp())
    news = sorted(
        business_instant(segments, rng.uniform(0, line_length - 1)) for _ in range(12)
    )
    mapping = TimeMapping([Anchor(o, n) for o, n in zip(olds, news, strict=True)], segments)
    samples = sorted(rng.uniform(_epoch(2021, 2, 20), _epoch(2021, 3, 20)) for _ in range(2000))
    mapped = [mapping.map(sample) for sample in samples]
    assert all(later >= earlier for earlier, later in zip(mapped, mapped[1:], strict=False))


def test_a_time_between_anchors_lands_in_working_hours(segments, anchors):
    mapping = TimeMapping(anchors, segments)
    start, end = anchors[0].old, anchors[-1].old
    for step in range(1, 600):
        moment = start + (end - start) * step / 600
        landed = mapping.map(moment)
        assert schedule.in_business_time(int(landed), segments), datetime.fromtimestamp(landed, UTC)


def test_nothing_between_anchors_lands_on_the_closed_night(segments, anchors):
    mapping = TimeMapping(anchors, segments)
    halfway = (anchors[0].old + anchors[1].old) / 2
    landed = datetime.fromtimestamp(mapping.map(halfway), UTC)
    assert HOURS[0] <= landed.time() < HOURS[1]
    assert landed.weekday() < 5


def test_outside_the_anchors_the_edge_offset_applies(segments, anchors):
    mapping = TimeMapping(anchors, segments)
    first, last = anchors[0], anchors[-1]
    assert mapping.map(first.old - 3600) == pytest.approx(first.new - 3600)
    assert mapping.map(last.old + 7200) == pytest.approx(last.new + 7200)


def test_an_anchor_that_would_run_backwards_is_dropped(segments, anchors):
    # A cherry-picked commit keeps an old author date out of order.
    stray = Anchor(old=_epoch(2021, 3, 1, 21, 30), new=_epoch(2026, 11, 9, 11, 0))
    mapping = TimeMapping((*anchors, stray), segments)
    assert stray not in mapping.anchors
    assert mapping.map(stray.old) > anchors[1].new


def test_nothing_is_mapped_into_the_future(segments, anchors):
    ceiling = _epoch(2026, 11, 13, 18, 30)
    mapping = TimeMapping(anchors, segments, ceiling=ceiling)
    assert mapping.map(anchors[-1].old + 86400) == ceiling


def test_without_a_calendar_interpolation_is_plain_wall_clock():
    whole = schedule.build_segments(WINDOW, UTC, schedule.ALL_WORKDAYS, None)
    mapping = TimeMapping(
        (Anchor(0.0 + _epoch(2021, 1, 1), _epoch(2026, 11, 9)),
         Anchor(_epoch(2021, 1, 2), _epoch(2026, 11, 11))),
        whole,
    )
    assert mapping.map(_epoch(2021, 1, 1, 12)) == pytest.approx(_epoch(2026, 11, 10))
