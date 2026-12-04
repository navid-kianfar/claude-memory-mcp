"""Chunk-selection tests: bounds by revision and by date, and position."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from memory_mcp.redate import engine
from tests.redate.redate_test_support import DEFAULT_DATE, UTF8_MESSAGE, TempRepo

UTC = timezone.utc
FIXED_NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
WINDOW_START = datetime(2026, 11, 10, 0, 0, tzinfo=UTC)
WINDOW_END = datetime(2026, 11, 17, 0, 0, tzinfo=UTC)


class SelectionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempRepo()
        self.addCleanup(self.repo.cleanup)

    def make_commits(self, count: int = 10, distinct_dates: bool = False) -> list[str]:
        shas = []
        for index in range(count):
            if distinct_dates:
                when = f"2026-03-{index + 1:02d}T10:00:00+0000"
            else:
                when = DEFAULT_DATE
            shas.append(self.repo.commit(f"commit {index + 1} {UTF8_MESSAGE}", when=when))
        return shas

    def build_plan(self, **overrides: object) -> engine.Plan:
        options: dict[str, object] = {
            "tz": UTC,
            "now": FIXED_NOW,
            "start": WINDOW_START,
            "end": WINDOW_END,
        }
        options.update(overrides)
        request = engine.RewriteRequest(**options)  # type: ignore[arg-type]
        return engine.build_plan(self.repo.path, request)


class Bounds(SelectionTestCase):
    def test_the_default_selection_is_every_unpushed_commit(self) -> None:
        original = self.make_commits(10)
        plan = self.build_plan()
        self.assertEqual([entry.old_sha for entry in plan.entries], original)
        self.assertEqual(plan.selection.description, "all 10 unpushed commits")
        self.assertEqual(plan.recreated_count, 0)

    def test_revision_bounds_are_inclusive_at_both_ends(self) -> None:
        original = self.make_commits(10)
        plan = self.build_plan(from_value="HEAD~5", to_value="HEAD~2")
        self.assertEqual([entry.old_sha for entry in plan.entries], original[4:8])
        self.assertIn("HEAD~5..HEAD~2 (revs)", plan.selection.description)

    def test_date_bounds_are_inclusive_and_use_the_author_date(self) -> None:
        original = self.make_commits(10, distinct_dates=True)
        plan = self.build_plan(from_value="2026-03-03", to_value="2026-03-05")
        self.assertEqual([entry.old_sha for entry in plan.entries], original[2:5])
        self.assertIn("(dates)", plan.selection.description)
        self.assertIn("3 of 10 unpushed commits", plan.selection.description)

    def test_a_bare_date_as_the_upper_bound_covers_that_whole_day(self) -> None:
        self.make_commits(10, distinct_dates=True)
        inclusive = self.build_plan(from_value="2026-03-02", to_value="2026-03-02")
        self.assertEqual(inclusive.count, 1)
        # An explicit time is exact: 09:00 excludes the commit made at 10:00.
        with self.assertRaises(engine.SafetyError) as caught:
            self.build_plan(from_value="2026-03-02", to_value="2026-03-02T09:00:00")
        self.assertIn("empty selection", str(caught.exception))

    def test_bounds_filter_on_the_author_date_not_the_committer_date(self) -> None:
        env = {
            "GIT_AUTHOR_DATE": "2026-04-01T09:00:00+0000",
            "GIT_COMMITTER_DATE": "2026-04-05T09:00:00+0000",
        }
        self.repo.write("split.txt", "split\n")
        self.repo.git("add", "--", "split.txt")
        self.repo.git("commit", "-q", "-m", "split dates", env=env)
        commit = self.repo.rev("HEAD")

        by_author = self.build_plan(from_value="2026-04-01", to_value="2026-04-01")
        self.assertEqual([entry.old_sha for entry in by_author.entries], [commit])
        with self.assertRaises(engine.SafetyError) as caught:
            self.build_plan(from_value="2026-04-05", to_value="2026-04-05")
        self.assertIn("empty selection", str(caught.exception))

    def test_a_range_is_sugar_for_both_bounds(self) -> None:
        original = self.make_commits(10)
        plan = self.build_plan(range_spec="HEAD~7..HEAD~5")
        self.assertEqual([entry.old_sha for entry in plan.entries], original[2:5])
        self.assertIn("HEAD~7..HEAD~5 (revs)", plan.selection.description)


class Positions(SelectionTestCase):
    def test_skip_drops_the_newest_before_last_selects(self) -> None:
        original = self.make_commits(10)
        plan = self.build_plan(skip=6, last=2)
        self.assertEqual([entry.old_sha for entry in plan.entries], original[2:4])
        self.assertEqual(plan.recreated_count, 6)
        self.assertIn("--skip 6 --last 2", plan.selection.description)

    def test_skip_alone(self) -> None:
        original = self.make_commits(5)
        plan = self.build_plan(skip=2)
        self.assertEqual([entry.old_sha for entry in plan.entries], original[:3])

    def test_last_larger_than_the_base_selects_everything(self) -> None:
        original = self.make_commits(4)
        plan = self.build_plan(last=99)
        self.assertEqual([entry.old_sha for entry in plan.entries], original)

    def test_skip_everything_is_refused(self) -> None:
        self.make_commits(3)
        with self.assertRaises(engine.SafetyError) as caught:
            self.build_plan(skip=3)
        self.assertIn("skip all 3", str(caught.exception))


class Refusals(SelectionTestCase):
    def test_an_empty_date_window_names_the_resolved_range(self) -> None:
        self.make_commits(3, distinct_dates=True)
        with self.assertRaises(engine.SafetyError) as caught:
            self.build_plan(from_value="2026-02-01", to_value="2026-02-02")
        message = str(caught.exception)
        self.assertIn("empty selection", message)
        self.assertIn("2026-02-01..2026-02-02 (dates)", message)

    def test_from_after_to_by_date_is_an_error(self) -> None:
        self.make_commits(3, distinct_dates=True)
        with self.assertRaises(engine.RedateError) as caught:
            self.build_plan(from_value="2026-03-05", to_value="2026-03-01")
        self.assertIn("later than", str(caught.exception))

    def test_from_after_to_by_revision_is_an_error(self) -> None:
        self.make_commits(5)
        with self.assertRaises(engine.RedateError) as caught:
            self.build_plan(range_spec="HEAD~1..HEAD~4")
        self.assertIn("newer than", str(caught.exception))

    def test_a_bound_outside_the_branch_history_is_refused(self) -> None:
        self.make_commits(3)
        self.repo.git("checkout", "-q", "-b", "other")
        self.repo.commit("only on other")
        other = self.repo.rev("HEAD")
        self.repo.git("checkout", "-q", "main")
        with self.assertRaises(engine.SafetyError) as caught:
            self.build_plan(from_value=other)
        self.assertIn("not in the history of this branch", str(caught.exception))

    def test_a_bound_starting_with_a_dash_is_rejected(self) -> None:
        self.make_commits(3)
        with self.assertRaises(engine.RedateError) as caught:
            self.build_plan(from_value="--all")
        self.assertIn("starts with '-'", str(caught.exception))

    def test_range_and_from_cannot_be_combined(self) -> None:
        self.make_commits(3)
        with self.assertRaises(engine.RedateError) as caught:
            self.build_plan(range_spec="HEAD~2..HEAD", from_value="HEAD~3")
        self.assertIn("do not combine", str(caught.exception))

    def test_a_malformed_range_is_rejected(self) -> None:
        self.make_commits(3)
        with self.assertRaises(engine.RedateError) as caught:
            self.build_plan(range_spec="HEAD~2")
        self.assertIn("A..B", str(caught.exception))

    def test_an_unresolvable_bound_names_both_interpretations(self) -> None:
        self.make_commits(1)
        with self.assertRaises(engine.RedateError) as caught:
            self.build_plan(from_value="not-a-commit-or-a-date")
        message = str(caught.exception)
        self.assertIn("rev-parse", message)
        self.assertIn("ISO-8601", message)

    def test_everything_pushed_means_nothing_to_select(self) -> None:
        self.repo.add_bare_remote()
        self.repo.commit("pushed")
        self.repo.git("push", "-q", "-u", "origin", "main")
        with self.assertRaises(engine.SafetyError) as caught:
            self.build_plan()
        self.assertIn("no unpushed commits", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
