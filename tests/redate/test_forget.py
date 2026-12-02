"""``redate forget``: remove the local traces, and refuse to destroy the only copy."""

from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

from memory_mcp.redate import engine, forget
from tests.redate.redate_test_support import DEFAULT_DATE, TempRepo, run_cli

UTC = timezone.utc
FIXED_NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
WINDOW_START = datetime(2026, 11, 10, 0, 0, tzinfo=UTC)
WINDOW_END = datetime(2026, 11, 17, 0, 0, tzinfo=UTC)


class ForgetTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempRepo()
        self.addCleanup(self.repo.cleanup)

    def make_commits(self, count: int) -> list[str]:
        return [
            self.repo.commit(f"commit {index + 1}", when=DEFAULT_DATE)
            for index in range(count)
        ]

    def apply(self, **overrides: object) -> engine.Plan:
        options: dict[str, object] = {
            "tz": UTC,
            "now": FIXED_NOW,
            "start": WINDOW_START,
            "end": WINDOW_END,
        }
        options.update(overrides)
        plan = engine.build_plan(self.repo.path, engine.RewriteRequest(**options))  # type: ignore[arg-type]
        engine.apply_plan(plan)
        return plan

    def backup_refs(self) -> list[str]:
        return self.repo.refs("refs/redate/backups")

    def journal_files(self) -> list[str]:
        return [str(path) for path in self.repo.journal_files("")]


class Removing(ForgetTestCase):
    def test_forget_removes_the_backups_and_the_journals(self) -> None:
        self.make_commits(3)
        self.apply()
        self.assertTrue(self.backup_refs())
        self.assertTrue(self.journal_files())

        plan = forget.plan_forget(self.repo.path, force=True)
        result = forget.forget(plan)

        self.assertEqual(self.backup_refs(), [])
        self.assertEqual(self.journal_files(), [])
        self.assertEqual(result.remaining_backup_refs, ())
        self.assertEqual(len(result.deleted_backup_refs), 1)
        self.assertTrue(engine.undo(self.repo.path).nothing_to_undo)

    def test_nothing_to_forget_is_not_an_error(self) -> None:
        self.make_commits(2)
        plan = forget.plan_forget(self.repo.path)
        self.assertTrue(plan.nothing_to_do)

    def test_branch_mode_leaves_the_other_branches_alone(self) -> None:
        self.make_commits(3)
        self.apply()
        self.repo.git("checkout", "-q", "-b", "side")
        self.repo.commit("side work", when=DEFAULT_DATE)
        self.apply()
        self.repo.git("checkout", "-q", "main")
        self.assertEqual(len(self.backup_refs()), 2)

        plan = forget.plan_forget(self.repo.path, force=True)
        self.assertEqual(len(plan.backup_refs), 1)
        self.assertEqual(len(plan.journal_paths), 1)
        result = forget.forget(plan)

        self.assertEqual(len(self.backup_refs()), 1)
        self.assertEqual(len(self.journal_files()), 1)
        self.assertEqual(len(result.remaining_backup_refs), 1)

    def test_all_removes_every_branch(self) -> None:
        self.make_commits(3)
        self.apply()
        self.repo.git("checkout", "-q", "-b", "side")
        self.repo.commit("side work", when=DEFAULT_DATE)
        self.apply()
        self.repo.git("checkout", "-q", "main")

        plan = forget.plan_forget(self.repo.path, all_branches=True, force=True)
        self.assertEqual(len(plan.backup_refs), 2)
        self.assertEqual(len(plan.journal_paths), 2)
        forget.forget(plan)

        self.assertEqual(self.backup_refs(), [])
        self.assertEqual(self.journal_files(), [])

    def test_all_sweeps_only_the_pushed_branches(self) -> None:
        self.repo.add_bare_remote()
        self.repo.commit("base", when=DEFAULT_DATE)
        self.repo.git("push", "-q", "-u", "origin", "main")
        self.make_commits(2)
        self.apply()

        self.repo.git("checkout", "-q", "-b", "side")
        self.repo.commit("side work", when=DEFAULT_DATE)
        self.apply()
        self.repo.git("checkout", "-q", "main")
        self.repo.git("push", "-q", "origin", "main")

        self.assertEqual(len(self.backup_refs()), 2)
        plan = forget.plan_forget(self.repo.path, all_branches=True)
        self.assertEqual(len(plan.backup_refs), 1)
        self.assertEqual(len(plan.skipped_backup_refs), 1)
        self.assertEqual(len(plan.skipped_journal_paths), 1)
        forget.forget(plan)

        self.assertEqual(len(self.backup_refs()), 1)
        self.assertEqual(len(self.journal_files()), 1)


class Refusal(ForgetTestCase):
    def pushed_base(self) -> str:
        self.repo.add_bare_remote()
        base = self.repo.commit("base", when=DEFAULT_DATE)
        self.repo.git("push", "-q", "-u", "origin", "main")
        return base

    def test_forget_refuses_before_the_push(self) -> None:
        self.pushed_base()
        self.make_commits(2)
        self.apply()

        with self.assertRaises(engine.SafetyError) as caught:
            forget.plan_forget(self.repo.path)
        message = str(caught.exception)
        self.assertIn("not on the remote yet", message)
        self.assertIn("only record", message)
        self.assertIn("--force", message)
        self.assertEqual(caught.exception.exit_code, 2)
        # Nothing was removed by the refused plan.
        self.assertTrue(self.backup_refs())
        self.assertTrue(self.journal_files())

    def test_dry_run_previews_an_unsafe_backup_without_refusing(self) -> None:
        self.pushed_base()
        self.make_commits(2)
        self.apply()

        preview = forget.plan_forget(self.repo.path, preview=True)
        self.assertEqual(len(preview.backup_refs), 1)
        self.assertEqual(len(preview.unsafe_backup_refs), 1)
        # The real plan still refuses, and nothing was deleted by the preview.
        with self.assertRaises(engine.SafetyError):
            forget.plan_forget(self.repo.path)
        self.assertTrue(self.backup_refs())
        self.assertTrue(self.journal_files())

    def test_forget_works_after_the_push(self) -> None:
        self.pushed_base()
        self.make_commits(3)
        rewritten = self.apply()
        self.repo.git("push", "-q", "origin", "main")

        plan = forget.plan_forget(self.repo.path)
        self.assertEqual(plan.skipped_backup_refs, ())
        self.assertEqual(len(plan.backup_refs), 1)
        self.assertEqual(len(plan.journal_paths), 1)
        forget.forget(plan)

        self.assertEqual(self.backup_refs(), [])
        self.assertEqual(self.journal_files(), [])
        self.assertTrue(engine.undo(self.repo.path).nothing_to_undo)
        self.assertEqual(self.repo.rev("HEAD"), rewritten.new_tip)

    def test_force_overrides_the_refusal(self) -> None:
        self.pushed_base()
        self.make_commits(2)
        self.apply()
        plan = forget.plan_forget(self.repo.path, force=True)
        self.assertEqual(len(plan.unsafe_backup_refs), 1)
        forget.forget(plan)
        self.assertEqual(self.backup_refs(), [])

    def test_a_pushed_original_history_is_safe_to_forget(self) -> None:
        self.pushed_base()
        tip = self.repo.rev("HEAD")
        # Rewriting the already-pushed tip needs --force; the backup then points
        # at a commit the remote already has, which is the second safe case.
        plan = self.apply(force=True, from_value=tip)
        self.assertEqual(plan.old_tip, tip)

        safe = forget.plan_forget(self.repo.path)
        self.assertEqual(safe.unsafe_backup_refs, ())
        forget.forget(safe)
        self.assertEqual(self.backup_refs(), [])

class UndonePasses(ForgetTestCase):
    def test_branch_mode_sweeps_backups_left_by_undone_passes(self) -> None:
        original = self.make_commits(6)
        self.apply()
        self.apply(last=4)
        self.apply(last=2)
        for _ in range(3):
            engine.undo(self.repo.path)
        self.assertEqual(self.repo.rev("HEAD"), original[-1])
        # The journals are consumed, but the backup refs are still there.
        self.assertEqual(self.repo.journal_files("applied-"), [])
        self.assertEqual(self.repo.journal_files("pending-"), [])
        self.assertEqual(len(self.backup_refs()), 3)
        self.assertTrue(self.repo.journal_files("undone-"))

        # Their protected rewritten tips are not on a remote, so it refuses.
        with self.assertRaises(engine.SafetyError) as caught:
            forget.plan_forget(self.repo.path)
        self.assertIn("not on the remote yet", str(caught.exception))

        plan = forget.plan_forget(self.repo.path, force=True)
        self.assertEqual(len(plan.backup_refs), 3)
        self.assertTrue(plan.journal_paths)
        forget.forget(plan)
        self.assertEqual(self.backup_refs(), [])
        self.assertEqual(self.journal_files(), [])

    def test_branch_mode_force_sweeps_refs_with_no_record_at_all(self) -> None:
        self.make_commits(2)
        self.apply()
        for path in self.repo.journal_files(""):
            path.unlink()
        self.assertEqual(len(self.backup_refs()), 1)

        with self.assertRaises(engine.SafetyError):
            forget.plan_forget(self.repo.path)

        plan = forget.plan_forget(self.repo.path, force=True)
        self.assertEqual(len(plan.backup_refs), 1)
        self.assertEqual(len(plan.unattributed_backup_refs), 1)
        forget.forget(plan)
        self.assertEqual(self.backup_refs(), [])


class Cli(ForgetTestCase):
    def test_forget_refuses_then_removes_with_force_then_undo_is_empty(self) -> None:
        self.make_commits(3)
        applied = run_cli(
            self.repo,
            "apply",
            "--quiet",
            "--start",
            WINDOW_START.isoformat(),
            "--end",
            WINDOW_END.isoformat(),
            "--tz",
            "UTC",
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)

        refused = run_cli(self.repo, "forget")
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("not on the remote yet", refused.stderr)
        self.assertTrue(self.backup_refs())

        removed = run_cli(self.repo, "forget", "--force")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertIn("removed 1 backup ref(s)", removed.stdout)
        self.assertIn("undo is no longer possible", removed.stdout)
        self.assertEqual(self.backup_refs(), [])

        undone = run_cli(self.repo, "undo")
        self.assertEqual(undone.returncode, 0, undone.stderr)
        self.assertIn("nothing to undo", undone.stdout)

    def test_dry_run_keeps_everything(self) -> None:
        self.make_commits(2)
        self.apply()
        before = (self.backup_refs(), self.journal_files())
        dry = run_cli(self.repo, "forget", "--force", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("dry run", dry.stdout)
        self.assertIn("nothing was deleted", dry.stdout)
        self.assertEqual((self.backup_refs(), self.journal_files()), before)

    def test_json_reports_what_was_removed(self) -> None:
        self.make_commits(2)
        self.apply()
        completed = run_cli(self.repo, "forget", "--force", "--json")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["tool"], "redate")
        self.assertFalse(payload["dry_run"])
        self.assertEqual(len(payload["deleted_backup_refs"]), 1)
        self.assertEqual(len(payload["deleted_journal_files"]), 1)


    def test_forget_after_the_push_needs_no_force(self) -> None:
        self.repo.add_bare_remote()
        self.repo.commit("base", when=DEFAULT_DATE)
        self.repo.git("push", "-q", "-u", "origin", "main")
        self.make_commits(2)
        applied = run_cli(
            self.repo,
            "apply",
            "--quiet",
            "--start",
            WINDOW_START.isoformat(),
            "--end",
            WINDOW_END.isoformat(),
            "--tz",
            "UTC",
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.repo.git("push", "-q", "origin", "main")

        removed = run_cli(self.repo, "forget")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertIn("removed 1 backup ref(s)", removed.stdout)
        self.assertEqual(self.backup_refs(), [])


    def test_forget_force_cleans_up_after_three_undone_passes(self) -> None:
        self.make_commits(4)
        for options in ((), ("--last", "3"), ("--last", "2")):
            applied = run_cli(
                self.repo,
                "apply",
                "--quiet",
                "--start",
                WINDOW_START.isoformat(),
                "--end",
                WINDOW_END.isoformat(),
                "--tz",
                "UTC",
                *options,
            )
            self.assertEqual(applied.returncode, 0, applied.stderr)
        for _ in range(3):
            self.assertEqual(run_cli(self.repo, "undo").returncode, 0)
        self.assertEqual(len(self.backup_refs()), 3)

        refused = run_cli(self.repo, "forget")
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("not on the remote yet", refused.stderr)

        removed = run_cli(self.repo, "forget", "--force")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertIn("removed 3 backup ref(s)", removed.stdout)
        self.assertEqual(self.backup_refs(), [])


    def test_dry_run_reports_an_unsafe_backup_and_exits_zero(self) -> None:
        self.make_commits(3)
        self.apply()

        dry = run_cli(self.repo, "forget", "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("would remove 1 backup ref(s)", dry.stdout)
        self.assertIn("unsafe without --force", dry.stdout)
        self.assertIn("not on the remote yet", dry.stdout)
        self.assertTrue(self.backup_refs())

        real = run_cli(self.repo, "forget")
        self.assertEqual(real.returncode, 2, real.stderr)

    def test_forget_help_lists_its_flags(self) -> None:
        completed = run_cli(self.repo, "forget", "--help")
        self.assertEqual(completed.returncode, 0)
        for flag in ("--ref", "--all", "--force", "--dry-run", "--json"):
            self.assertIn(flag, completed.stdout)
        flattened = " ".join(completed.stdout.split())
        self.assertIn("rewritten commits are not on a remote yet", flattened)

    def test_a_mirror_remote_warns_on_plan_without_blocking(self) -> None:
        self.make_commits(2)
        self.repo.add_bare_remote()
        self.repo.git("config", "remote.origin.mirror", "true")
        completed = run_cli(self.repo, "plan", "--tz", "UTC", "--quiet")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("push --mirror", completed.stderr)
        self.assertIn("refs/redate/*", completed.stderr)
        self.assertIn("redate forget", completed.stderr)

    def test_no_mirror_config_means_no_warning(self) -> None:
        self.make_commits(2)
        self.repo.add_bare_remote()
        completed = run_cli(self.repo, "plan", "--tz", "UTC", "--quiet")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("push --mirror", completed.stderr)


if __name__ == "__main__":
    unittest.main()
