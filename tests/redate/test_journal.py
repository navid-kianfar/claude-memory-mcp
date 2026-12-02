"""The undo stack: durability across failed runs, crashes and worktrees."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from memory_mcp.redate import engine
from tests.redate.redate_test_support import DEFAULT_DATE, TempRepo

UTC = timezone.utc
FIXED_NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
WINDOW_START = datetime(2026, 11, 10, 0, 0, tzinfo=UTC)
WINDOW_END = datetime(2026, 11, 17, 0, 0, tzinfo=UTC)


class JournalTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempRepo()
        self.addCleanup(self.repo.cleanup)

    def make_commits(self, count: int) -> list[str]:
        dates = [f"2021-03-{index + 1:02d}T10:00:00+0000" for index in range(count)]
        return [
            self.repo.commit(f"commit {index + 1}", when=dates[index])
            for index in range(count)
        ]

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

    def apply(self, **overrides: object) -> engine.Plan:
        plan = self.build_plan(**overrides)
        engine.apply_plan(plan)
        self.assertEqual(engine.verify_plan(plan), ())
        return plan


class UndoStack(JournalTestCase):
    def test_two_passes_and_two_undos_walk_back_to_the_beginning(self) -> None:
        original = self.make_commits(6)
        first = self.apply()
        after_first = self.repo.rev("HEAD")
        second = self.apply(range_spec="HEAD~3..HEAD~1")
        after_second = self.repo.rev("HEAD")
        self.assertNotEqual(after_first, after_second)
        self.assertNotEqual(first.new_tip, second.new_tip)

        first_undo = engine.undo(self.repo.path)
        self.assertFalse(first_undo.nothing_to_undo)
        self.assertEqual(first_undo.restored_tip, after_first)
        self.assertEqual(self.repo.rev("HEAD"), after_first)

        second_undo = engine.undo(self.repo.path)
        self.assertEqual(second_undo.restored_tip, original[-1])
        self.assertEqual(self.repo.rev("HEAD"), original[-1])

        third_undo = engine.undo(self.repo.path)
        self.assertTrue(third_undo.nothing_to_undo)
        self.assertEqual(self.repo.rev("HEAD"), original[-1])

    def test_every_pass_keeps_its_own_backup_ref(self) -> None:
        self.make_commits(5)
        first = self.apply()
        second = self.apply(range_spec="HEAD~2..HEAD~1")
        backups = self.repo.refs("refs/redate/backups")
        self.assertEqual(len(backups), 2)
        tips = [line.split()[1] for line in backups]
        self.assertIn(first.old_tip, tips)
        self.assertIn(second.old_tip, tips)
        engine.undo(self.repo.path)
        self.assertEqual(self.repo.rev(second.backup_ref), second.old_tip)


class Durability(JournalTestCase):
    def test_a_failed_second_apply_keeps_the_first_undo_record(self) -> None:
        original = self.make_commits(4)
        first = self.apply()
        after_first = self.repo.rev("HEAD")

        plan = self.build_plan(range_spec="HEAD~2..HEAD~1")
        with mock.patch(
            "memory_mcp.redate.engine.git.hash_object_commit", return_value="0" * 40
        ):
            with self.assertRaises(engine.RedateError) as caught:
                engine.apply_plan(plan)
        self.assertIn("aborting before the branch moves", str(caught.exception))
        self.assertEqual(self.repo.rev("HEAD"), after_first)

        self.assertEqual(len(self.repo.journal_files("applied-")), 1)
        self.assertTrue(self.repo.journal_files("pending-"))

        undo = engine.undo(self.repo.path)
        self.assertFalse(undo.nothing_to_undo)
        self.assertEqual(self.repo.rev("HEAD"), original[-1])
        self.assertEqual(undo.backup_ref, first.backup_ref)
        self.assertEqual(self.repo.journal_files("pending-"), [])

    def test_the_undo_record_is_written_before_the_branch_moves(self) -> None:
        self.make_commits(3)
        plan = self.build_plan()
        moved = {"value": False}

        def observe_update_ref(*args: object, **kwargs: object) -> None:
            moved["value"] = True
            # While the CAS is running the pending record must already exist,
            # and no applied record may describe this pass yet.
            self.assertTrue(self.repo.journal_files("pending-"))
            self.assertEqual(self.repo.journal_files("applied-"), [])

        with mock.patch(
            "memory_mcp.redate.engine.git.update_ref", side_effect=observe_update_ref
        ):
            engine.apply_plan(plan)
        self.assertTrue(moved["value"])

    def test_a_crash_between_the_move_and_the_promotion_is_undoable(self) -> None:
        original = self.make_commits(3)
        plan = self.build_plan()
        with mock.patch(
            "memory_mcp.redate.engine.journal.promote", side_effect=RuntimeError("killed")
        ):
            with self.assertRaises(RuntimeError):
                engine.apply_plan(plan)

        self.assertEqual(self.repo.rev("HEAD"), plan.new_tip)
        self.assertEqual(self.repo.journal_files("applied-"), [])
        self.assertTrue(self.repo.journal_files("pending-"))

        undo = engine.undo(self.repo.path)
        self.assertFalse(undo.nothing_to_undo)
        self.assertEqual(self.repo.rev("HEAD"), original[-1])

    def test_a_cas_failure_leaves_a_pending_record_and_undo_cleans_it(self) -> None:
        original = self.make_commits(3)
        first = self.apply()
        plan = self.build_plan(range_spec="HEAD~2..HEAD~1")
        concurrent = self.repo.commit("committed while redate was running")

        with self.assertRaises(engine.SafetyError):
            engine.apply_plan(plan)
        self.assertEqual(self.repo.rev("HEAD"), concurrent)
        self.assertEqual(self.repo.rev(first.backup_ref), first.old_tip)

        # The branch moved on, so undo refuses rather than dropping the commit.
        with self.assertRaises(engine.SafetyError) as caught:
            engine.undo(self.repo.path)
        self.assertIn("neither", str(caught.exception))
        self.assertTrue(self.repo.journal_files("applied-"))


class Worktrees(JournalTestCase):
    def test_a_rewrite_in_a_linked_worktree_is_undone_from_the_main_checkout(self) -> None:
        self.make_commits(2)
        worktree_root = tempfile.mkdtemp(prefix="redate-worktree-")
        self.addCleanup(shutil.rmtree, worktree_root, True)
        worktree = os.path.join(worktree_root, "tree")
        self.repo.git("worktree", "add", "-q", "-b", "side", worktree)

        Path(worktree, "side.txt").write_text("side\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "side.txt"], cwd=worktree, check=True, capture_output=True
        )
        environment = dict(os.environ)
        environment.update(
            {"GIT_AUTHOR_DATE": DEFAULT_DATE, "GIT_COMMITTER_DATE": DEFAULT_DATE}
        )
        subprocess.run(
            ["git", "commit", "-q", "-m", "side work"],
            cwd=worktree,
            check=True,
            capture_output=True,
            env=environment,
        )
        self.assertTrue((Path(worktree) / ".git").is_file(), "not a linked worktree")

        request = engine.RewriteRequest(tz=UTC, now=FIXED_NOW)
        plan = engine.build_plan(worktree, request)
        engine.apply_plan(plan)
        self.assertEqual(engine.verify_plan(plan), ())

        self.assertTrue(
            (Path(self.repo.path) / ".git" / "redate").is_dir(),
            "the journal is not in the common git dir",
        )
        result = engine.undo(self.repo.path, ref="side")
        self.assertFalse(result.nothing_to_undo)
        self.assertEqual(self.repo.rev("refs/heads/side"), plan.old_tip)


if __name__ == "__main__":
    unittest.main()
