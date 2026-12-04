"""Engine tests: real repositories, real rewrites, no mocks."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

from memory_mcp.redate import engine, schedule
from tests.redate.redate_test_support import (
    DEFAULT_DATE,
    FIXED_EMAIL,
    FIXED_NAME,
    UTF8_MESSAGE,
    TempRepo,
)

UTC = timezone.utc
FIXED_NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
WINDOW_START = datetime(2026, 11, 10, 0, 0, tzinfo=UTC)
WINDOW_END = datetime(2026, 11, 17, 0, 0, tzinfo=UTC)


def journal_files(repo: TempRepo, prefix: str = "") -> list[Path]:
    directory = Path(repo.path) / ".git" / "redate"
    if not directory.is_dir():
        return []
    return sorted(directory.glob(f"{prefix}*.json"))


def journal_exists(repo: TempRepo) -> bool:
    return bool(journal_files(repo))


def archive_paths(repo: TempRepo) -> list[str]:
    return [str(path) for path in journal_files(repo, "undone-")]


class EngineTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempRepo()
        self.addCleanup(self.repo.cleanup)

    def build_plan(self, **overrides: object) -> engine.Plan:
        options: dict[str, object] = {"tz": UTC, "now": FIXED_NOW}
        options.update(overrides)
        request = engine.RewriteRequest(**options)  # type: ignore[arg-type]
        return engine.build_plan(self.repo.path, request)

    def apply(self, **overrides: object) -> tuple[engine.Plan, engine.ApplyResult]:
        plan = self.build_plan(**overrides)
        result = engine.apply_plan(plan)
        issues = engine.verify_plan(plan)
        self.assertEqual(issues, (), f"self-verify failed: {issues}")
        return plan, result

    def make_commits(self, count: int) -> list[str]:
        shas = []
        for index in range(count):
            when = f"2021-03-{index + 1:02d}T10:{index:02d}:00+0000"
            message = f"commit {index + 1} {UTF8_MESSAGE}"
            shas.append(self.repo.commit(message, when=when))
        return shas

    def parents_of(self, sha: str) -> list[str]:
        output = self.repo.git("log", "-n1", "--format=%P", sha).stdout.decode()
        return output.split()

    def assert_business_hours(self, instant: datetime, tz: tzinfo = UTC) -> None:
        local = instant.astimezone(tz)
        self.assertLess(local.weekday(), 5, f"{local.isoformat()} is a weekend")
        self.assertGreaterEqual(local.time(), time(9, 30), local.isoformat())
        self.assertLess(local.time(), time(18, 30), local.isoformat())


class TenCommits(EngineTestCase):
    def test_rewrite_preserves_everything_except_the_dates(self) -> None:
        original = self.make_commits(10)
        original_tip = original[-1]
        plan, result = self.apply()

        self.assertEqual(plan.count, 10)
        self.assertEqual(plan.old_tip, original_tip)
        self.assertEqual(result.new_tip, self.repo.rev("HEAD"))
        self.assertEqual([entry.old_sha for entry in plan.entries], original)

        # git log is newest-first; the plan is oldest-first.
        self.assertEqual(
            [entry.new_sha for entry in plan.entries], list(reversed(self.repo.log()))
        )

        old_shas = set(original)
        new_shas = {entry.new_sha for entry in plan.entries}
        self.assertEqual(len(new_shas), 10, "the rewrite produced duplicate objects")
        self.assertEqual(old_shas & new_shas, set(), "an old commit id survived the rewrite")

        epochs: list[int] = []
        for entry in plan.entries:
            self.assertEqual(
                self.repo.commit_metadata(entry.old_sha)["tree"],
                self.repo.commit_metadata(entry.new_sha)["tree"],
                f"tree changed for {entry.old_sha[:12]}",
            )
            self.assertEqual(
                self.repo.message_bytes(entry.old_sha),
                self.repo.message_bytes(entry.new_sha),
                f"message bytes changed for {entry.old_sha[:12]}",
            )
            self.assertEqual(
                self.repo.identity(entry.old_sha, "author"),
                self.repo.identity(entry.new_sha, "author"),
                "author identity changed",
            )
            self.assertEqual(
                self.repo.identity(entry.old_sha, "committer"),
                self.repo.identity(entry.new_sha, "committer"),
                "committer identity changed",
            )
            new_metadata = self.repo.commit_metadata(entry.new_sha)
            self.assertEqual(
                new_metadata["author"],
                new_metadata["committer"],
                "by default author and committer share the scheduled instant",
            )
            moment = datetime.fromtimestamp(entry.new_epoch, UTC)
            epochs.append(entry.new_epoch)
            self.assertGreaterEqual(moment, plan.window.start)
            self.assertLessEqual(moment, plan.window.end)
            self.assert_business_hours(moment)

        self.assertEqual(epochs, sorted(epochs), "dates are not in commit order")
        self.assertEqual(len(set(epochs)), 10, "two commits share a timestamp")
        self.assertLessEqual(epochs[-1], int(FIXED_NOW.timestamp()), "a date is in the future")

    def test_the_rewrite_is_recorded_in_a_journal_and_a_backup_ref(self) -> None:
        self.make_commits(3)
        plan, result = self.apply()
        journal = self.repo.journal()
        self.assertEqual(journal["state"], "applied")
        self.assertEqual(journal["old_tip"], plan.old_tip)
        self.assertEqual(journal["new_tip"], plan.new_tip)
        self.assertEqual(len(journal["rewritten"]), 3)  # type: ignore[arg-type]
        self.assertEqual(journal["recreated"], [])
        self.assertEqual(len(journal["mapping"]), 3)  # type: ignore[arg-type]
        self.assertEqual(result.backup_ref, plan.backup_ref)
        self.assertTrue(plan.backup_ref.startswith(engine.BACKUP_REF_PREFIX))
        backup_refs = self.repo.refs("refs/redate/backups")
        self.assertEqual(len(backup_refs), 1)
        self.assertEqual(self.repo.rev(plan.backup_ref), plan.old_tip)

    def test_undo_restores_exactly_the_original_history(self) -> None:
        original = self.make_commits(5)
        original_tip = original[-1]
        _, result = self.apply()

        undo_result = engine.undo(self.repo.path)
        self.assertFalse(undo_result.already_undone)
        self.assertEqual(undo_result.restored_tip, original_tip)
        self.assertEqual(self.repo.rev("HEAD"), original_tip)
        self.assertEqual(list(reversed(self.repo.log())), original)
        self.assertEqual(self.repo.status(), "")

        reflog = self.repo.git("reflog", "show", "--format=%H", "HEAD").stdout.decode()
        self.assertIn(result.new_tip, reflog, "the rewrite is not in the reflog")
        self.assertIn(original_tip, reflog, "the restored tip is not in the reflog")
        self.assertTrue(archive_paths(self.repo), "the journal was not archived")

    def test_a_second_undo_with_an_empty_stack_says_nothing_to_undo(self) -> None:
        self.make_commits(2)
        self.apply()
        engine.undo(self.repo.path)
        second = engine.undo(self.repo.path)
        self.assertTrue(second.nothing_to_undo)
        self.assertTrue(second.already_undone)
        self.assertEqual(second.restored_tip, self.repo.rev("HEAD"))

    def test_undo_refuses_after_more_commits(self) -> None:
        self.make_commits(3)
        self.apply()
        self.repo.commit("a commit made after the rewrite")
        with self.assertRaises(engine.SafetyError) as caught:
            engine.undo(self.repo.path)
        self.assertIn("neither", str(caught.exception))
        self.assertIn("git update-ref", str(caught.exception))


class MergeCommits(EngineTestCase):
    def test_merge_keeps_both_parents_and_maps_them(self) -> None:
        self.repo.commit("base")
        self.repo.git("checkout", "-q", "-b", "feature")
        self.repo.commit("feature work")
        self.repo.git("checkout", "-q", "main")
        self.repo.commit("main work")
        self.repo.git("merge", "-q", "--no-ff", "feature", "-m", "merge feature into main")
        merge_sha = self.repo.rev("HEAD")

        plan, _ = self.apply()
        mapping = {entry.old_sha: entry.new_sha for entry in plan.entries}
        merge_entry = next(entry for entry in plan.entries if entry.old_sha == merge_sha)

        old_parents = self.parents_of(merge_sha)
        self.assertEqual(len(old_parents), 2)
        new_parents = self.parents_of(merge_entry.new_sha)
        self.assertEqual(len(new_parents), 2)
        self.assertEqual(new_parents, [mapping[parent] for parent in old_parents])

        # The topology survived: four commits, one of them a merge.
        self.assertEqual(len(self.repo.log()), 4)
        graph = self.repo.git("log", "--graph", "--oneline").stdout.decode()
        self.assertGreaterEqual(graph.count("|\\"), 1, graph)


class HundredCommits(EngineTestCase):
    def test_hundred_commits_over_seven_days(self) -> None:
        for index in range(100):
            # All "made in one sitting": the very same clock time on every commit.
            self.repo.commit(f"feature {index + 1}", when=DEFAULT_DATE)

        plan, _ = self.apply(tz=ZoneInfo("Europe/Istanbul"), days=7)
        self.assertEqual(plan.count, 100)
        epochs = [entry.new_epoch for entry in plan.entries]
        self.assertEqual(epochs, sorted(epochs))
        self.assertEqual(len(set(epochs)), 100)
        self.assertLessEqual(epochs[-1], int(FIXED_NOW.timestamp()), "a date is in the future")
        for entry in plan.entries:
            self.assert_business_hours(entry.new_date, ZoneInfo("Europe/Istanbul"))
            self.assertGreaterEqual(entry.new_date, plan.window.start)
            self.assertLessEqual(entry.new_date, plan.window.end)


class Refusals(EngineTestCase):
    def test_dirty_tree_is_refused(self) -> None:
        self.make_commits(2)
        self.repo.write("file-1.txt", "uncommitted change\n")
        with self.assertRaises(engine.SafetyError) as caught:
            self.build_plan()
        self.assertIn("--allow-dirty", str(caught.exception))
        self.assertEqual(caught.exception.exit_code, 2)

    def test_allow_dirty_lets_it_through(self) -> None:
        self.make_commits(2)
        self.repo.write("file-1.txt", "uncommitted change\n")
        plan = self.build_plan(allow_dirty=True)
        self.assertEqual(plan.count, 2)

    def test_detached_head_is_refused(self) -> None:
        self.make_commits(2)
        self.repo.git("checkout", "-q", "--detach", "HEAD")
        with self.assertRaises(engine.SafetyError) as caught:
            self.build_plan()
        self.assertIn("detached", str(caught.exception))

    def test_empty_repository_is_refused(self) -> None:
        with self.assertRaises(engine.SafetyError) as caught:
            self.build_plan()
        self.assertIn("no commits", str(caught.exception))

    def test_non_repository_is_refused(self) -> None:
        nowhere = tempfile.mkdtemp(prefix="redate-nowhere-")
        self.addCleanup(shutil.rmtree, nowhere, True)
        with self.assertRaises(engine.SafetyError):
            engine.build_plan(nowhere, engine.RewriteRequest(tz=UTC, now=FIXED_NOW))

    def test_shallow_clone_is_refused(self) -> None:
        origin = TempRepo()
        self.addCleanup(origin.cleanup)
        origin.commit("base")
        origin.commit("tip")
        bare = origin.add_bare_remote()
        origin.git("push", "-q", "-u", "origin", "main")
        clone_dir = tempfile.mkdtemp(prefix="redate-shallow-")
        self.addCleanup(shutil.rmtree, clone_dir, True)
        subprocess.run(
            # `-b main`: the bare remote's HEAD names `master` when the machine
            # has no init.defaultBranch, and the clone would check out nothing
            # (fails the same way upstream at 52dae01).
            ["git", "clone", "-q", "--depth", "1", "-b", "main", f"file://{bare}", clone_dir],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        with self.assertRaises(engine.SafetyError) as caught:
            engine.build_plan(clone_dir, engine.RewriteRequest(tz=UTC, now=FIXED_NOW))
        self.assertIn("shallow", str(caught.exception))

    def test_a_pushed_commit_named_as_a_bound_is_refused(self) -> None:
        self.repo.add_bare_remote()
        pushed = self.repo.commit("already pushed")
        self.repo.git("push", "-q", "-u", "origin", "main")
        self.repo.commit("still local")

        with self.assertRaises(engine.SafetyError) as caught:
            self.build_plan(from_value=pushed)
        message = str(caught.exception)
        self.assertIn("already on a remote", message)
        self.assertIn("origin/main", message)
        self.assertIn("--force", message)
        self.assertEqual(caught.exception.exit_code, 2)

    def test_the_default_selection_skips_pushed_commits_without_refusing(self) -> None:
        self.repo.add_bare_remote()
        self.repo.commit("already pushed")
        self.repo.git("push", "-q", "-u", "origin", "main")
        local = self.repo.commit("still local")

        plan = self.build_plan()
        self.assertEqual([entry.old_sha for entry in plan.entries], [local])

    def test_force_lets_a_pushed_bound_through_and_asks_for_a_force_push(self) -> None:
        self.repo.add_bare_remote()
        pushed = self.repo.commit("already pushed")
        self.repo.git("push", "-q", "-u", "origin", "main")
        self.repo.commit("still local")

        plan = self.build_plan(from_value=pushed, force=True)
        self.assertTrue(plan.force_push_required)
        self.assertEqual(plan.count, 2)
        self.assertTrue(any("force-push" in warning for warning in plan.warnings), plan.warnings)
        self.assertIn("included by --force", plan.selection.description)
        result = engine.apply_plan(plan)
        self.assertEqual(engine.verify_plan(plan), ())
        self.assertIn("--force-with-lease", engine.next_push_command(plan))
        self.assertEqual(result.new_tip, self.repo.rev("HEAD"))

    def test_a_forced_bound_is_ambiguous_with_skip_and_last(self) -> None:
        self.repo.add_bare_remote()
        pushed = self.repo.commit("already pushed")
        self.repo.git("push", "-q", "-u", "origin", "main")
        self.repo.commit("still local")

        with self.assertRaises(engine.RedateError) as caught:
            self.build_plan(from_value=pushed, last=1, force=True)
        self.assertIn("ambiguous", str(caught.exception))

    def test_the_compare_and_swap_keeps_a_concurrent_commit(self) -> None:
        self.make_commits(3)
        plan = self.build_plan()
        concurrent = self.repo.commit("committed while redate was running")
        with self.assertRaises(engine.SafetyError) as caught:
            engine.apply_plan(plan)
        self.assertIn("moved", str(caught.exception))
        self.assertEqual(
            self.repo.rev("HEAD"), concurrent, "the concurrent commit was overwritten"
        )
        # The pending journal records the attempt, so the state is inspectable afterwards.
        self.assertTrue(journal_files(self.repo, "pending-"), "no pending record was written")
        self.assertFalse(journal_files(self.repo, "applied-"), "a failed apply was promoted")


class PlanWritesNothing(EngineTestCase):
    def test_plan_leaves_the_repository_untouched(self) -> None:
        self.make_commits(4)
        refs_before = self.repo.refs()
        head_before = self.repo.rev("HEAD")
        status_before = self.repo.status()

        plan = self.build_plan()
        self.assertEqual(plan.count, 4)

        self.assertEqual(self.repo.refs(), refs_before)
        self.assertEqual(self.repo.rev("HEAD"), head_before)
        self.assertEqual(self.repo.status(), status_before)
        self.assertFalse(journal_exists(self.repo), "plan wrote a journal")
        for entry in plan.entries:
            exists = self.repo.git("cat-file", "-t", entry.new_sha, check=False)
            self.assertNotEqual(exists.returncode, 0, f"plan wrote object {entry.new_sha}")


class KeepCommitter(EngineTestCase):
    def test_keep_committer_leaves_the_committer_date_alone(self) -> None:
        self.make_commits(3)
        original = {
            entry_sha: self.repo.commit_metadata(entry_sha)["committer"]
            for entry_sha in self.repo.log()
        }
        plan, _ = self.apply(keep_committer=True)
        for entry in plan.entries:
            new_metadata = self.repo.commit_metadata(entry.new_sha)
            self.assertEqual(new_metadata["author"].rsplit(" ", 2)[1], str(entry.new_epoch))
            self.assertEqual(
                new_metadata["committer"],
                original[entry.old_sha],
                "the committer date should have been left alone",
            )
        self.assertEqual(engine.verify_journal(self.repo.path), ())


class SignatureAndEncoding(EngineTestCase):
    def test_signature_is_dropped_with_a_warning_and_encoding_is_kept(self) -> None:
        self.repo.commit("base")
        raw = self.repo.raw_commit("HEAD")
        block, message = raw.split(b"\n\n", 1)
        lines = block.split(b"\n")
        headers = [
            lines[0],
            lines[1],
            lines[2],
            b"encoding ISO-8859-1",
            b"gpgsig -----BEGIN PGP SIGNATURE-----",
            b" ",
            b" iQIzBAABCgAdFiEEfake",
            b" -----END PGP SIGNATURE-----",
        ]
        crafted_message = message + b"caf\xe9 non-utf8 tail\n"
        crafted = self.repo.store_commit(b"\n".join(headers) + b"\n\n" + crafted_message)
        self.repo.write_ref("refs/heads/main", crafted)

        plan = self.build_plan(last=1)
        self.assertEqual(plan.count, 1)
        self.assertTrue(plan.signature_commits)
        self.assertTrue(
            any("GPG signature" in warning for warning in plan.warnings), plan.warnings
        )
        self.assertIn(crafted[:12], " ".join(plan.warnings))

        engine.apply_plan(plan)
        self.assertEqual(engine.verify_plan(plan), ())
        new_raw = self.repo.raw_commit("HEAD")
        self.assertNotIn(b"gpgsig", new_raw)
        self.assertIn(b"encoding ISO-8859-1", new_raw)
        self.assertEqual(new_raw.split(b"\n\n", 1)[1], crafted_message)
        self.assertEqual(
            self.repo.commit_metadata(self.repo.rev("HEAD"))["encoding"], "ISO-8859-1"
        )

    def test_author_and_committer_keep_their_identities(self) -> None:
        env = {
            "GIT_AUTHOR_NAME": "Grace Hopper",
            "GIT_AUTHOR_EMAIL": "grace@example.com",
            "GIT_COMMITTER_NAME": "Ada Lovelace",
            "GIT_COMMITTER_EMAIL": FIXED_EMAIL,
            "GIT_AUTHOR_DATE": DEFAULT_DATE,
            "GIT_COMMITTER_DATE": DEFAULT_DATE,
        }
        self.repo.write("grace.txt", "grace\n")
        self.repo.git("add", "--", "grace.txt")
        self.repo.git("commit", "-q", "-m", "by grace, committed by ada", env=env)

        plan, _ = self.apply()
        entry = plan.entries[0]
        self.assertEqual(
            self.repo.identity(entry.new_sha, "author"),
            "Grace Hopper <grace@example.com>",
        )
        self.assertEqual(
            self.repo.identity(entry.new_sha, "committer"),
            f"{FIXED_NAME} <{FIXED_EMAIL}>",
        )


class Sha256Repositories(EngineTestCase):
    def test_a_sha256_repository_is_planned_and_rewritten(self) -> None:
        sha256_repo = TempRepo(object_format="sha256")
        self.addCleanup(sha256_repo.cleanup)
        original = [
            sha256_repo.commit(f"commit {index}", when=f"2021-03-{index + 1:02d}T10:00:00+0000")
            for index in range(3)
        ]
        request = engine.RewriteRequest(tz=UTC, now=FIXED_NOW)
        plan = engine.build_plan(sha256_repo.path, request)
        self.assertEqual([entry.old_sha for entry in plan.entries], original)
        self.assertTrue(all(len(entry.new_sha) == 64 for entry in plan.entries))

        result = engine.apply_plan(plan)
        self.assertEqual(engine.verify_plan(plan), ())
        self.assertEqual(sha256_repo.rev("HEAD"), result.new_tip)
        self.assertEqual(engine.undo(sha256_repo.path).restored_tip, original[-1])


class RequestValidation(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = TempRepo()
        self.addCleanup(self.repo.cleanup)

    def test_window_must_end_after_it_starts(self) -> None:
        self.repo.commit("one")
        request = engine.RewriteRequest(
            tz=UTC,
            now=FIXED_NOW,
            start=datetime(2026, 11, 18, 12, 0, tzinfo=UTC),
            end=datetime(2026, 11, 18, 11, 0, tzinfo=UTC),
        )
        with self.assertRaises(engine.RedateError):
            engine.build_plan(self.repo.path, request)

    def test_window_without_room_raises_the_capacity_error(self) -> None:
        for index in range(20):
            self.repo.commit(f"commit {index}")
        request = engine.RewriteRequest(
            tz=UTC,
            now=FIXED_NOW,
            start=datetime(2026, 11, 16, 10, 0, tzinfo=UTC),  # Monday
            end=datetime(2026, 11, 16, 11, 0, tzinfo=UTC),
            min_gap=240,
        )
        with self.assertRaises(schedule.ScheduleError) as caught:
            engine.build_plan(self.repo.path, request)
        self.assertIn("insufficient working time", str(caught.exception))


class MiddleChunk(EngineTestCase):
    """A chunk in the middle: only it is re-dated; descendants are re-created."""

    def ten_commits(self, distinct_dates: bool = False) -> list[str]:
        shas = []
        for index in range(10):
            when = (
                f"2026-03-{index + 1:02d}T10:00:00+0000"
                if distinct_dates
                else DEFAULT_DATE
            )
            shas.append(self.repo.commit(f"commit {index + 1} {UTF8_MESSAGE}", when=when))
        return shas

    def test_only_the_chunk_is_re_dated_and_descendants_keep_their_dates(self) -> None:
        original = self.ten_commits()
        plan, _ = self.apply(range_spec="HEAD~6..HEAD~3", start=WINDOW_START, end=WINDOW_END)

        self.assertEqual([entry.old_sha for entry in plan.rewritten], original[3:7])
        self.assertEqual([entry.old_sha for entry in plan.recreated], original[7:10])
        self.assertEqual(plan.recreated_count, 3)

        for entry in plan.recreated:
            old_metadata = self.repo.commit_metadata(entry.old_sha)
            new_metadata = self.repo.commit_metadata(entry.new_sha)
            self.assertEqual(new_metadata["author"], old_metadata["author"])
            self.assertEqual(new_metadata["committer"], old_metadata["committer"])
            self.assertEqual(new_metadata["tree"], old_metadata["tree"])
            self.assertEqual(
                self.repo.message_bytes(entry.old_sha),
                self.repo.message_bytes(entry.new_sha),
            )
            self.assertNotEqual(entry.new_sha, entry.old_sha)

        # The commits before the chunk are untouched, ids included.
        new_history = list(reversed(self.repo.log()))
        self.assertEqual(new_history[:3], original[:3])

        for entry in plan.rewritten:
            self.assert_business_hours(entry.new_date)
            self.assertGreaterEqual(entry.new_date, WINDOW_START)
            self.assertLessEqual(entry.new_date, WINDOW_END)

        self.assertEqual(engine.verify_plan(plan), ())
        diff = self.repo.git("diff", "--quiet", plan.old_tip, plan.new_tip, check=False)
        self.assertEqual(diff.returncode, 0, "the tree content changed")

    def test_a_chunk_by_revision(self) -> None:
        original = self.ten_commits()
        plan = self.build_plan(
            from_value="HEAD~5", to_value="HEAD~2", start=WINDOW_START, end=WINDOW_END
        )
        self.assertEqual([entry.old_sha for entry in plan.rewritten], original[4:8])
        self.assertEqual(len(plan.recreated), 2)

    def test_a_chunk_by_date(self) -> None:
        original = self.ten_commits(distinct_dates=True)
        plan = self.build_plan(
            from_value="2026-03-04", to_value="2026-03-06", start=WINDOW_START, end=WINDOW_END
        )
        self.assertEqual([entry.old_sha for entry in plan.rewritten], original[3:6])
        self.assertEqual(len(plan.recreated), 4)

    def test_skip_and_last_pick_the_slice_under_the_newest(self) -> None:
        original = self.ten_commits()
        plan = self.build_plan(skip=6, last=2, start=WINDOW_START, end=WINDOW_END)
        self.assertEqual([entry.old_sha for entry in plan.rewritten], original[2:4])
        self.assertEqual(len(plan.recreated), 6)
        self.assertIn("--skip 6 --last 2", plan.selection.description)

    def merge_repo(self) -> tuple[str, str, str, str]:
        base = self.repo.commit("base")
        self.repo.git("checkout", "-q", "-b", "feature")
        feature = self.repo.commit("feature work")
        self.repo.git("checkout", "-q", "main")
        mainwork = self.repo.commit("main work")
        self.repo.git("merge", "-q", "--no-ff", "feature", "-m", "merge feature")
        merge = self.repo.rev("HEAD")
        return base, feature, mainwork, merge

    def test_a_merge_inside_the_chunk_keeps_both_parents(self) -> None:
        _, _, _, merge = self.merge_repo()
        plan, _ = self.apply(last=1, start=WINDOW_START, end=WINDOW_END)
        self.assertEqual([entry.old_sha for entry in plan.rewritten], [merge])
        self.assertEqual(plan.recreated, ())
        self.assertEqual(self.parents_of(plan.rewritten[0].new_sha), self.parents_of(merge))

    def test_a_merge_after_the_chunk_is_re_created_with_both_parents(self) -> None:
        base, feature, _, merge = self.merge_repo()
        plan, _ = self.apply(
            from_value=base, to_value=feature, start=WINDOW_START, end=WINDOW_END
        )
        mapping = {entry.old_sha: entry.new_sha for entry in plan.changed}
        merge_entry = next(entry for entry in plan.recreated if entry.old_sha == merge)
        self.assertEqual(len(self.parents_of(merge_entry.new_sha)), 2)
        self.assertEqual(
            self.parents_of(merge_entry.new_sha),
            [mapping[parent] for parent in self.parents_of(merge)],
        )


class ParentDateSafety(EngineTestCase):
    """A re-dated commit must never be dated before a parent left untouched."""

    def test_the_window_start_shifts_past_the_untouched_parent(self) -> None:
        parent_when = "2026-11-12T12:00:00+0000"  # six days before FIXED_NOW
        parent = self.repo.commit("already pushed", when=parent_when)
        for index in range(4):
            self.repo.commit(f"local {index}", when=f"2026-11-17T09:0{index}:00+0000")

        plan = self.build_plan(last=4)
        parent_epoch = int(datetime.fromisoformat(parent_when).timestamp())
        self.assertEqual(int(plan.window.start.timestamp()), parent_epoch + engine.PARENT_GAP)
        self.assertGreater(plan.entries[0].new_epoch, parent_epoch)
        self.assertTrue(
            any("window start shifted" in warning for warning in plan.warnings), plan.warnings
        )
        self.assertIn(parent[:12], " ".join(plan.warnings))

        engine.apply_plan(plan)
        self.assertEqual(engine.verify_plan(plan), ())

    def test_the_shift_reports_numbers_when_nothing_is_left(self) -> None:
        parent_when = (FIXED_NOW - timedelta(minutes=20)).isoformat()
        self.repo.commit("very recent parent", when=parent_when)
        for index in range(20):
            self.repo.commit(f"local {index}", when=DEFAULT_DATE)

        with self.assertRaises(schedule.ScheduleError) as caught:
            self.build_plan(last=20, min_gap=240)
        message = str(caught.exception)
        self.assertIn("untouched parent", message)
        self.assertIn("20 commit(s) need 76m", message)
        self.assertIn("earliest end that fits: --end 2026-11-18T13:27", message)
        # --days cannot help: it only moves the start earlier.
        self.assertNotIn("--days", message)

    def test_no_open_slot_after_the_parent_names_the_earliest_end(self) -> None:
        # The previous week's work was already pushed and its last commit is
        # 18:27; with the default end at 04:41 every remaining instant is
        # closed, so no date can be placed without a later --end.
        self.repo.commit("already pushed", when="2026-11-17T18:27:00+0000")
        for index in range(3):
            self.repo.commit(f"local {index}", when="2026-11-17T19:00:00+0000")
        now = datetime(2026, 11, 18, 4, 41, tzinfo=UTC)

        with self.assertRaises(schedule.ScheduleError) as caught:
            self.build_plan(last=3, now=now)
        message = str(caught.exception)
        self.assertIn("untouched parent", message)
        self.assertIn("18:27", message)
        self.assertIn("earliest end that fits: --end 2026-11-18T09:39", message)
        self.assertIn("3 commit(s) need 8m", message)
        self.assertNotIn("--days", message)
        self.assertNotIn("--min-gap", message)

    def test_short_capacity_after_the_shift_names_the_earliest_end(self) -> None:
        self.repo.commit("already pushed", when="2026-11-17T18:27:00+0000")
        for index in range(25):
            self.repo.commit(f"local {index}", when="2026-11-17T19:00:00+0000")
        now = datetime(2026, 11, 18, 10, 0, tzinfo=UTC)  # 29 minutes left open

        with self.assertRaises(schedule.ScheduleError) as caught:
            self.build_plan(last=25, now=now)
        message = str(caught.exception)
        self.assertIn("not enough working time after the untouched parent", message)
        self.assertIn("need 96m", message)
        self.assertIn("only 29m", message)
        self.assertIn("earliest end that fits: --end 2026-11-18T11:07", message)
        # Here --min-gap can genuinely help, so it stays in the advice.
        self.assertIn("--min-gap", message)


class HeaderVerification(EngineTestCase):
    """The verifier must see a header that went missing, not just the dates."""

    def test_a_lost_encoding_header_is_reported(self) -> None:
        self.repo.commit("base")
        raw = self.repo.raw_commit("HEAD")
        block, message = raw.split(b"\n\n", 1)
        lines = block.split(b"\n")
        headers = [lines[0], lines[1], lines[2], b"encoding ISO-8859-1"]
        crafted = self.repo.store_commit(b"\n".join(headers) + b"\n\n" + message)
        self.repo.write_ref("refs/heads/main", crafted)

        plan, _ = self.apply()
        self.assertEqual(plan.count, 1)
        new_raw = self.repo.raw_commit(plan.rewritten[0].new_sha)
        new_block, new_message = new_raw.split(b"\n\n", 1)
        without_encoding = [
            line for line in new_block.split(b"\n") if not line.startswith(b"encoding ")
        ]
        tampered = self.repo.store_commit(b"\n".join(without_encoding) + b"\n\n" + new_message)

        record_path = self.repo.journal_files("applied-")[-1]
        payload = json.loads(record_path.read_text(encoding="utf-8"))
        payload["rewritten"][0]["new_sha"] = tampered
        record_path.write_text(json.dumps(payload), encoding="utf-8")

        issues = engine.verify_journal(self.repo.path)
        self.assertTrue(
            any("header bytes changed" in issue.problem for issue in issues), issues
        )


class PushCommand(EngineTestCase):
    def test_the_command_names_the_branch_rewritten_by_ref(self) -> None:
        self.repo.add_bare_remote()
        self.repo.commit("base")
        self.repo.git("push", "-q", "-u", "origin", "main")
        self.repo.git("checkout", "-q", "-b", "feature")
        self.repo.commit("feature work")
        self.repo.git("checkout", "-q", "main")

        plan = self.build_plan(ref="feature")
        command = engine.next_push_command(plan)
        self.assertIn("feature", command)
        self.assertIn("--set-upstream", command)
        self.assertNotIn("main", command)


if __name__ == "__main__":
    unittest.main()
