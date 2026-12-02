"""CLI tests: the real entry point, driven exactly as a user would."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from tests.redate.redate_test_support import (
    DEFAULT_DATE,
    TempRepo,
    run_cli,
)

FIXED_START = "2026-11-10T00:00:00+00:00"
FIXED_END = "2026-11-17T00:00:00+00:00"


class CliTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempRepo()
        self.addCleanup(self.repo.cleanup)

    def make_commits(self, count: int) -> list[str]:
        return [
            self.repo.commit(
                f"commit {index + 1} ✨ ünïcode", when=f"2021-03-{index + 1:02d}T10:00:00+0000"
            )
            for index in range(count)
        ]

    def run_redate(self, *args: str, timeout: float = 180.0):
        return run_cli(self.repo, *args, timeout=timeout)


class PlanCommand(CliTestCase):
    def test_plan_json_reports_the_right_count_and_writes_nothing(self) -> None:
        self.make_commits(6)
        head_before = self.repo.rev("HEAD")
        refs_before = self.repo.refs()

        completed = self.run_redate(
            "plan", "--json", "--start", FIXED_START, "--end", FIXED_END, "--tz", "UTC"
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["tool"], "redate")
        self.assertEqual(payload["count"], 6)
        self.assertFalse(payload["applied"])
        self.assertEqual(len(payload["commits"]), 6)
        self.assertEqual(payload["old_tip"], head_before)

        self.assertEqual(self.repo.rev("HEAD"), head_before)
        self.assertEqual(self.repo.refs(), refs_before)
        self.assertFalse(Path(self.repo.path, ".git", "redate").exists())
        for commit in payload["commits"]:
            exists = self.repo.git("cat-file", "-t", commit["new_sha"], check=False)
            self.assertNotEqual(exists.returncode, 0, "plan wrote an object into the repository")

    def test_plan_table_lists_old_and_new_shas(self) -> None:
        self.make_commits(3)
        completed = self.run_redate("plan", "--start", FIXED_START, "--end", FIXED_END, "--tz", "UTC")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("old sha", completed.stdout)
        self.assertIn("new sha", completed.stdout)
        self.assertIn("nothing was written", completed.stdout)
        for sha in self.repo.log():
            self.assertIn(sha[:12], completed.stdout)

    def test_plan_and_apply_predict_the_same_object_ids(self) -> None:
        original = self.make_commits(4)
        planned = self.run_redate(
            "plan", "--json", "--start", FIXED_START, "--end", FIXED_END, "--tz", "UTC", "--seed", "5"
        )
        self.assertEqual(planned.returncode, 0, planned.stderr)
        payload = json.loads(planned.stdout)

        applied = self.run_redate(
            "apply", "--quiet", "--start", FIXED_START, "--end", FIXED_END, "--tz", "UTC", "--seed", "5"
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(self.repo.rev("HEAD"), payload["new_tip"])
        for commit, old_sha in zip(payload["commits"], original, strict=True):
            self.assertEqual(commit["old_sha"], old_sha)
            object_type = self.repo.git("cat-file", "-t", commit["new_sha"]).stdout.decode().strip()
            self.assertEqual(object_type, "commit")
            self.assertEqual(
                self.repo.commit_metadata(commit["old_sha"])["tree"],
                self.repo.commit_metadata(commit["new_sha"])["tree"],
            )


    def test_the_old_date_column_is_the_author_date(self) -> None:
        self.repo.write("split.txt", "split\n", )
        self.repo.git("add", "--", "split.txt")
        env = {
            "GIT_AUTHOR_DATE": "2021-03-01T10:00:00+0000",
            "GIT_COMMITTER_DATE": "2021-03-05T10:00:00+0000",
        }
        self.repo.git("commit", "-q", "-m", "split dates", env=env)

        for extra in ((), ("--keep-committer",)):
            completed = self.run_redate(
                "plan",
                *extra,
                "--start",
                FIXED_START,
                "--end",
                FIXED_END,
                "--tz",
                "UTC",
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("old author date", completed.stdout)
            self.assertIn("2021-03-01 10:00:00+0000", completed.stdout)
            self.assertNotIn(
                "2021-03-05 10:00:00+0000",
                completed.stdout,
                "--keep-committer must show the author date being rewritten, not the committer date",
            )

    def test_quiet_suppresses_the_table(self) -> None:
        self.make_commits(3)
        completed = self.run_redate(
            "plan", "--quiet", "--start", FIXED_START, "--end", FIXED_END, "--tz", "UTC"
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("old sha", completed.stdout)
        self.assertIn("plan:", completed.stdout)


class ApplyAndUndo(CliTestCase):
    def test_apply_quiet_then_undo_round_trips(self) -> None:
        original = self.make_commits(5)
        original_tip = original[-1]

        applied = self.run_redate(
            "apply", "--quiet", "--start", FIXED_START, "--end", FIXED_END, "--tz", "UTC"
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertEqual(applied.stderr, "")
        self.assertNotIn("old sha", applied.stdout)
        self.assertIn("applied: 5 commit(s)", applied.stdout)
        self.assertIn("backup:", applied.stdout)
        self.assertIn("next:", applied.stdout)
        rewritten_tip = self.repo.rev("HEAD")
        self.assertNotEqual(rewritten_tip, original_tip)
        self.assertIn("refs/redate/backups", self.repo.refs("refs/redate/backups")[0])

        undone = self.run_redate("undo")
        self.assertEqual(undone.returncode, 0, undone.stderr)
        self.assertIn("restored", undone.stdout)
        self.assertEqual(self.repo.rev("HEAD"), original_tip)
        self.assertEqual(list(reversed(self.repo.log())), original)

    def test_apply_then_push_needs_a_force_push_when_forced(self) -> None:
        self.repo.add_bare_remote()
        pushed = self.repo.commit("already pushed", when=DEFAULT_DATE)
        self.repo.git("push", "-q", "-u", "origin", "main")
        self.repo.commit("still local", when=DEFAULT_DATE)

        refused = self.run_redate("plan", "--from", pushed, "--tz", "UTC")
        self.assertEqual(refused.returncode, 2, refused.stderr)
        self.assertIn("already on a remote", refused.stderr)

        applied = self.run_redate(
            "apply", "--from", pushed, "--force", "--tz", "UTC", "--quiet"
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn("--force-with-lease", applied.stdout)


class VerifyCommand(CliTestCase):
    def test_verify_passes_after_apply(self) -> None:
        self.make_commits(4)
        applied = self.run_redate(
            "apply", "--quiet", "--start", FIXED_START, "--end", FIXED_END, "--tz", "UTC"
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)

        verified = self.run_redate("verify")
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertIn("verify: OK", verified.stdout)

        as_json = self.run_redate("verify", "--json")
        self.assertEqual(as_json.returncode, 0, as_json.stderr)
        payload = json.loads(as_json.stdout)
        self.assertTrue(payload["verified"])
        self.assertEqual(payload["issues"], [])

    def test_verify_fails_when_the_mapping_is_tampered_with(self) -> None:
        self.make_commits(3)
        applied = self.run_redate(
            "apply", "--quiet", "--start", FIXED_START, "--end", FIXED_END, "--tz", "UTC"
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)

        record_path = self.repo.journal_files("applied-")[-1]
        journal = json.loads(record_path.read_text(encoding="utf-8"))
        journal["rewritten"][1]["new_sha"] = journal["rewritten"][1]["old_sha"]
        record_path.write_text(json.dumps(journal), encoding="utf-8")

        verified = self.run_redate("verify")
        self.assertEqual(verified.returncode, 1, verified.stdout)
        self.assertIn("MISMATCH", verified.stdout)

    def test_verify_without_a_journal_fails_clearly(self) -> None:
        self.make_commits(2)
        completed = self.run_redate("verify")
        self.assertEqual(completed.returncode, 1)
        self.assertIn("nothing to verify", completed.stderr)

    def test_undo_without_a_journal_says_nothing_to_undo(self) -> None:
        self.make_commits(2)
        completed = self.run_redate("undo")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("nothing to undo", completed.stdout)


class RefusalExitCodes(CliTestCase):
    def test_empty_repository_exits_2(self) -> None:
        completed = self.run_redate("plan", "--tz", "UTC")
        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        self.assertIn("no commits", completed.stderr)

    def test_dirty_tree_exits_2(self) -> None:
        self.make_commits(2)
        self.repo.write("file-1.txt", "dirty\n")
        completed = self.run_redate("apply", "--tz", "UTC")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("--allow-dirty", completed.stderr)

    def test_detached_head_exits_2(self) -> None:
        self.make_commits(2)
        self.repo.git("checkout", "-q", "--detach", "HEAD")
        completed = self.run_redate("apply", "--tz", "UTC")
        self.assertEqual(completed.returncode, 2)
        self.assertIn("detached", completed.stderr)

    def test_bad_timezone_is_an_error_not_a_crash(self) -> None:
        self.make_commits(1)
        completed = self.run_redate("plan", "--tz", "Mars/Olympus")
        self.assertEqual(completed.returncode, 1)
        self.assertIn("unknown timezone", completed.stderr)

    def test_capacity_error_exits_1_and_never_moves_the_branch(self) -> None:
        self.make_commits(20)
        head_before = self.repo.rev("HEAD")
        completed = self.run_redate(
            "apply",
            "--start",
            "2026-11-16T10:00:00+00:00",
            "--end",
            "2026-11-16T11:00:00+00:00",
            "--tz",
            "UTC",
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("insufficient working time", completed.stderr)
        self.assertEqual(self.repo.rev("HEAD"), head_before)


class HelpAndUsage(CliTestCase):
    def test_help_lists_every_subcommand(self) -> None:
        completed = self.run_redate("--help")
        self.assertEqual(completed.returncode, 0)
        for command in ("plan", "apply", "undo", "verify", "forget"):
            self.assertIn(command, completed.stdout)
        self.assertIn("{plan,apply,undo,verify,forget}", completed.stdout)

    def test_subcommand_help_mentions_the_safety_flags(self) -> None:
        completed = self.run_redate("apply", "--help")
        self.assertEqual(completed.returncode, 0)
        for flag in ("--force", "--allow-dirty", "--keep-committer", "--any-hours", "--json"):
            self.assertIn(flag, completed.stdout)

    def test_unknown_subcommand_exits_2(self) -> None:
        completed = self.run_redate("frobnicate")
        self.assertEqual(completed.returncode, 2)

    def test_no_subcommand_exits_2(self) -> None:
        completed = self.run_redate()
        self.assertEqual(completed.returncode, 2)

    def test_version_exits_0(self) -> None:
        completed = self.run_redate("--version")
        self.assertEqual(completed.returncode, 0)
        self.assertIn("redate", completed.stdout)


class ChunkSelection(CliTestCase):
    def test_plan_json_separates_rewritten_and_recreated(self) -> None:
        self.make_commits(8)
        completed = self.run_redate(
            "plan",
            "--json",
            "--from",
            "HEAD~5",
            "--to",
            "HEAD~3",
            "--start",
            FIXED_START,
            "--end",
            FIXED_END,
            "--tz",
            "UTC",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["count"], 3)
        self.assertEqual(payload["recreated_count"], 3)
        self.assertEqual(len(payload["rewritten"]), 3)
        self.assertEqual(len(payload["recreated"]), 3)
        self.assertIn("HEAD~5..HEAD~3 (revs)", payload["selection"])
        kinds = {record["kind"] for record in payload["commits"]}
        self.assertEqual(kinds, {"rewritten", "recreated"})

    def test_the_table_marks_recreated_commits(self) -> None:
        self.make_commits(8)
        completed = self.run_redate(
            "plan",
            "--from",
            "HEAD~5",
            "--to",
            "HEAD~3",
            "--start",
            FIXED_START,
            "--end",
            FIXED_END,
            "--tz",
            "UTC",
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("re-dated (3)", completed.stdout)
        self.assertIn("re-created unchanged (3; new ids because a parent changed)", completed.stdout)
        self.assertIn("selection: HEAD~5..HEAD~3 (revs)", completed.stdout)

    def test_chunk_by_date_and_skip_last(self) -> None:
        for index in range(10):
            self.repo.commit(f"day {index + 1}", when=f"2021-03-{index + 1:02d}T10:00:00+0000")
        by_date = self.run_redate(
            "plan",
            "--json",
            "--from",
            "2021-03-03",
            "--to",
            "2021-03-05",
            "--start",
            FIXED_START,
            "--end",
            FIXED_END,
            "--tz",
            "UTC",
        )
        self.assertEqual(by_date.returncode, 0, by_date.stderr)
        self.assertEqual(json.loads(by_date.stdout)["count"], 3)

        positional = self.run_redate(
            "plan",
            "--json",
            "--skip",
            "6",
            "--last",
            "2",
            "--start",
            FIXED_START,
            "--end",
            FIXED_END,
            "--tz",
            "UTC",
        )
        self.assertEqual(positional.returncode, 0, positional.stderr)
        payload = json.loads(positional.stdout)
        self.assertEqual(payload["count"], 2)
        self.assertIn("--skip 6 --last 2", payload["selection"])

    def test_a_second_apply_of_the_same_command_is_a_noop(self) -> None:
        self.make_commits(4)
        options = ["--start", FIXED_START, "--end", FIXED_END, "--tz", "UTC", "--quiet"]
        first = self.run_redate("apply", *options)
        self.assertEqual(first.returncode, 0, first.stderr)
        tip = self.repo.rev("HEAD")
        second = self.run_redate("apply", *options)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("nothing to do", second.stdout)
        self.assertEqual(self.repo.rev("HEAD"), tip)


if __name__ == "__main__":
    unittest.main()
