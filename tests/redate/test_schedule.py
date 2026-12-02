"""Pure scheduler tests: no git, no subprocess, no filesystem writes."""

from __future__ import annotations

import unittest
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from memory_mcp.redate import schedule

UTC = timezone.utc
ISTANBUL = ZoneInfo("Europe/Istanbul")
BERLIN = ZoneInfo("Europe/Berlin")


def window(start: datetime, end: datetime) -> schedule.Window:
    return schedule.Window(start=start, end=end)


def schedule_commits(
    count: int,
    start: datetime,
    end: datetime,
    tz: object = UTC,
    **overrides: object,
) -> tuple[schedule.Placement, ...]:
    config = schedule.ScheduleConfig(**overrides)  # type: ignore[arg-type]
    originals = [0] * count
    return schedule.plan_schedule(originals, window(start, end), tz, config)  # type: ignore[arg-type]


class InstantHelpers(unittest.TestCase):
    def test_parse_duration_accepts_minutes_and_suffixes(self) -> None:
        self.assertEqual(schedule.parse_duration("4m"), 240)
        self.assertEqual(schedule.parse_duration("4"), 240)
        self.assertEqual(schedule.parse_duration("90s"), 90)
        self.assertEqual(schedule.parse_duration("1h"), 3600)
        self.assertEqual(schedule.parse_duration("1h30m"), 5400)

    def test_parse_duration_rejects_nonsense(self) -> None:
        for value in ("", "abc", "4 minutes", "-4m"):
            with self.subTest(value=value):
                with self.assertRaises(schedule.ScheduleError):
                    schedule.parse_duration(value)

    def test_parse_workdays(self) -> None:
        self.assertEqual(schedule.parse_workdays("all"), schedule.ALL_WORKDAYS)
        self.assertEqual(schedule.parse_workdays("mon,wed,fri"), frozenset({0, 2, 4}))
        self.assertEqual(schedule.parse_workdays("monday,SUN"), frozenset({0, 6}))
        with self.assertRaises(schedule.ScheduleError):
            schedule.parse_workdays("funday")

    def test_parse_hours(self) -> None:
        self.assertEqual(schedule.parse_hours("09:30-18:30"), (time(9, 30), time(18, 30)))
        with self.assertRaises(schedule.ScheduleError):
            schedule.parse_hours("18:30-09:30")
        with self.assertRaises(schedule.ScheduleError):
            schedule.parse_hours("nine to five")


class EvenScheduling(unittest.TestCase):
    def setUp(self) -> None:
        self.start = datetime(2026, 11, 9, 0, 0, tzinfo=UTC)  # Monday 00:00 UTC
        self.end = datetime(2026, 11, 16, 0, 0, tzinfo=UTC)  # next Monday 00:00 UTC

    def test_strictly_increasing_and_inside_the_window(self) -> None:
        placements = schedule_commits(20, self.start, self.end)
        self.assertEqual(len(placements), 20)
        epochs = [placement.epoch for placement in placements]
        self.assertEqual(epochs, sorted(epochs))
        self.assertEqual(len(set(epochs)), 20)
        self.assertGreaterEqual(epochs[0], int(self.start.timestamp()))
        self.assertLessEqual(epochs[-1], int(self.end.timestamp()))

    def test_spreads_across_the_window(self) -> None:
        placements = schedule_commits(10, self.start, self.end)
        first = placements[0].instant
        last = placements[-1].instant
        business_start = datetime(2026, 11, 9, 9, 30, tzinfo=UTC)  # Monday opening
        business_end = datetime(2026, 11, 13, 18, 30, tzinfo=UTC)  # Friday closing
        # The first commit lands near the opening and the last near the closing,
        # not bunched into one day.
        self.assertLess(first - business_start, timedelta(hours=1))
        self.assertLess(business_end - last, timedelta(hours=2))
        self.assertGreater(last - first, timedelta(days=3))

    def test_nothing_on_a_weekend_or_outside_working_hours(self) -> None:
        placements = schedule_commits(20, self.start, self.end, tz=ISTANBUL)
        for placement in placements:
            local = placement.instant.astimezone(ISTANBUL)
            with self.subTest(instant=local.isoformat()):
                self.assertLess(local.weekday(), 5, "a commit landed on a weekend")
                self.assertGreaterEqual(local.time(), time(9, 30))
                self.assertLess(local.time(), time(18, 30))

    def test_every_instant_is_inside_an_allowed_segment(self) -> None:
        config = schedule.ScheduleConfig()
        placements = schedule_commits(30, self.start, self.end)
        segments = schedule.build_segments(window(self.start, self.end), UTC, config.workdays, config.hours)
        for placement in placements:
            self.assertTrue(schedule.in_business_time(placement.epoch, segments), placement.epoch)

    def test_min_gap_is_respected(self) -> None:
        placements = schedule_commits(15, self.start, self.end, min_gap=600, jitter=0)
        gaps = [b.epoch - a.epoch for a, b in zip(placements, placements[1:], strict=False)]
        self.assertTrue(all(gap >= 600 for gap in gaps), gaps)

    def test_single_commit_lands_on_the_last_business_instant(self) -> None:
        end = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)  # Tuesday noon
        placements = schedule_commits(1, datetime(2026, 11, 10, 0, 0, tzinfo=UTC), end)
        config = schedule.ScheduleConfig()
        segments = schedule.build_segments(
            window(datetime(2026, 11, 10, 0, 0, tzinfo=UTC), end),
            UTC,
            config.workdays,
            config.hours,
        )
        self.assertEqual(placements[0].epoch, segments[-1].end - 1)
        local = placements[0].instant
        self.assertEqual(local.weekday(), 1)
        self.assertEqual(local.time(), time(11, 59, 59))

    def test_any_hours_spans_the_whole_window(self) -> None:
        placements = schedule_commits(
            10, self.start, self.end, workdays=schedule.ALL_WORKDAYS, hours=None
        )
        instants = [placement.instant for placement in placements]
        self.assertLess(instants[0] - self.start, timedelta(minutes=30))
        self.assertLess(self.end - instants[-1], timedelta(minutes=30))
        self.assertTrue(
            any(instant.hour < 9 or instant.hour >= 18 for instant in instants),
            "any-hours should allow instants outside 09:30-18:30",
        )

    def test_insufficient_capacity_names_needed_and_available(self) -> None:
        start = datetime(2026, 11, 9, 10, 0, tzinfo=UTC)  # Monday 10:00
        end = datetime(2026, 11, 9, 11, 0, tzinfo=UTC)  # one hour of room
        with self.assertRaises(schedule.ScheduleError) as caught:
            schedule_commits(100, start, end, min_gap=240, jitter=0)
        message = str(caught.exception)
        self.assertIn("insufficient working time", message)
        self.assertIn("need 396m", message)  # 99 gaps x 4 minutes
        self.assertIn("only 60m", message)
        self.assertIn("--min-gap", message)

    def test_closed_day_with_no_open_hours_is_reported(self) -> None:
        saturday = datetime(2026, 11, 14, 0, 0, tzinfo=UTC)
        sunday = datetime(2026, 11, 15, 0, 0, tzinfo=UTC)
        with self.assertRaises(schedule.ScheduleError):
            schedule_commits(3, saturday, sunday)


class JitterAndModes(unittest.TestCase):
    def setUp(self) -> None:
        self.start = datetime(2026, 11, 9, 0, 0, tzinfo=UTC)
        self.end = datetime(2026, 11, 16, 0, 0, tzinfo=UTC)

    def test_same_seed_gives_identical_dates(self) -> None:
        first = schedule_commits(12, self.start, self.end, seed=7)
        second = schedule_commits(12, self.start, self.end, seed=7)
        self.assertEqual([p.epoch for p in first], [p.epoch for p in second])

    def test_different_seed_changes_the_dates(self) -> None:
        first = schedule_commits(12, self.start, self.end, seed=7)
        second = schedule_commits(12, self.start, self.end, seed=8)
        self.assertNotEqual([p.epoch for p in first], [p.epoch for p in second])

    def test_jitter_stays_inside_the_segments_and_strictly_increasing(self) -> None:
        placements = schedule_commits(25, self.start, self.end, jitter=1800, min_gap=300)
        epochs = [p.epoch for p in placements]
        self.assertEqual(epochs, sorted(epochs))
        self.assertEqual(len(set(epochs)), len(epochs))
        config = schedule.ScheduleConfig(jitter=1800, min_gap=300)
        segments = schedule.build_segments(window(self.start, self.end), UTC, config.workdays, config.hours)
        for epoch in epochs:
            self.assertTrue(schedule.in_business_time(epoch, segments), epoch)

    def test_proportional_keeps_the_original_relative_spacing(self) -> None:
        base = 1_600_000_000
        gaps = [3600, 7200, 10800, 21600, 3600]
        originals = [base]
        for gap in gaps:
            originals.append(originals[-1] + gap)
        config = schedule.ScheduleConfig(mode="proportional", jitter=0, min_gap=60)
        placements = schedule.plan_schedule(
            originals,
            window(self.start, self.end),
            UTC,
            config,
        )
        new_epochs = [placement.epoch for placement in placements]
        self.assertEqual(new_epochs, sorted(new_epochs))

        # Compare positions on the business time line, not on the wall clock:
        # nights and weekends are compressed away by design.
        segments = schedule.build_segments(
            window(self.start, self.end), UTC, config.workdays, config.hours
        )

        def business_position(epoch: int) -> int:
            offset = 0
            for segment in segments:
                if segment.start <= epoch < segment.end:
                    return offset + (epoch - segment.start)
                offset += segment.length
            raise AssertionError(f"{epoch} is outside every segment")

        new_positions = [business_position(epoch) for epoch in new_epochs]
        original_span = originals[-1] - originals[0]
        new_span = new_positions[-1] - new_positions[0]
        for index, gap in enumerate(gaps):
            original_ratio = gap / original_span
            new_ratio = (new_positions[index + 1] - new_positions[index]) / new_span
            self.assertAlmostEqual(original_ratio, new_ratio, places=3)

    def test_proportional_falls_back_to_even_when_every_original_is_the_same(self) -> None:
        same = [1_600_000_000] * 5
        config = schedule.ScheduleConfig(mode="proportional", jitter=0)
        placements = schedule.plan_schedule(same, window(self.start, self.end), UTC, config)
        epochs = [placement.epoch for placement in placements]
        self.assertEqual(len(set(epochs)), 5)

    def test_unknown_mode_is_rejected(self) -> None:
        with self.assertRaises(schedule.ScheduleError):
            schedule_commits(3, self.start, self.end, mode="random")


class DaylightSaving(unittest.TestCase):
    """Europe/Berlin springs forward on Sunday 2026-03-29 at 02:00 local."""

    def setUp(self) -> None:
        self.start = datetime(2026, 3, 27, 0, 0, tzinfo=BERLIN)  # Friday, still CET (+01:00)
        self.end = datetime(2026, 3, 31, 0, 0, tzinfo=BERLIN)  # Tuesday, already CEST (+02:00)

    def test_any_hours_across_the_transition_is_strictly_increasing(self) -> None:
        placements = schedule_commits(
            24,
            self.start,
            self.end,
            tz=BERLIN,
            workdays=schedule.ALL_WORKDAYS,
            hours=None,
            jitter=0,
            min_gap=60,
        )
        epochs = [placement.epoch for placement in placements]
        self.assertEqual(epochs, sorted(epochs))
        self.assertEqual(len(set(epochs)), 24)
        offsets = {placement.instant.utcoffset() for placement in placements}
        self.assertEqual(offsets, {timedelta(hours=1), timedelta(hours=2)})

    def test_per_instant_offset_is_the_one_that_instant_really_has(self) -> None:
        placements = schedule_commits(
            24,
            self.start,
            self.end,
            tz=BERLIN,
            workdays=schedule.ALL_WORKDAYS,
            hours=None,
            jitter=0,
            min_gap=60,
        )
        transition = datetime(2026, 3, 29, 1, 0, tzinfo=UTC)  # 02:00 CET -> 03:00 CEST
        for placement in placements:
            expected = timedelta(hours=2) if placement.epoch >= int(transition.timestamp()) else timedelta(hours=1)
            with self.subTest(epoch=placement.epoch):
                self.assertEqual(placement.instant.utcoffset(), expected)
                self.assertEqual(
                    datetime.fromtimestamp(placement.epoch, UTC).astimezone(BERLIN),
                    placement.instant,
                )

    def test_business_hours_survive_the_transition(self) -> None:
        placements = schedule_commits(40, self.start, self.end, tz=BERLIN)
        moments = [placement.instant.astimezone(BERLIN) for placement in placements]
        for moment in moments:
            with self.subTest(instant=moment.isoformat()):
                self.assertLess(moment.weekday(), 5)
                self.assertGreaterEqual(moment.time(), time(9, 30))
                self.assertLess(moment.time(), time(18, 30))


if __name__ == "__main__":
    unittest.main()
