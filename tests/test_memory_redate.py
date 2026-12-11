"""memory_redate end to end: a real git repo, a real project database.

Driven through the MCP tool function, as a harness calls it. What is asserted
is what the user can observe: the branch tip, the task rows, the files under
.git/redate, the outbox, and the rendered answer.
"""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from memory_mcp import server
from memory_mcp.container import container
from memory_mcp.db.connection import connect
from memory_mcp.models import CreateTaskRequest
from memory_mcp.services import redate_service
from tests.redate.redate_test_support import TempRepo

SLUG = "t-redate"
UTC = timezone.utc
# Five commits, one a day at 10:00 UTC, in 2021.
COMMIT_DATES = tuple(f"2021-03-0{day}T10:00:00+0000" for day in range(1, 6))
WINDOW = {"start": "2026-11-09T00:00:00+00:00", "end": "2026-11-14T00:00:00+00:00", "tz": "UTC"}


@pytest.fixture
def project():
    container.project_service.init_project(SLUG, "Redate")
    return SLUG


@pytest.fixture
def repo():
    temp = TempRepo()
    for index, when in enumerate(COMMIT_DATES):
        temp.commit(f"commit {index + 1}", when=when)
    yield temp
    temp.cleanup()


def _zone(slug: str) -> ZoneInfo:
    with connect(slug) as conn:
        return ZoneInfo(conn.execute("SELECT current_setting('TimeZone')").fetchone()[0])


def _local(slug: str, instant: datetime) -> datetime:
    """An absolute instant as the naive wall-clock value the DB stores."""
    return instant.astimezone(_zone(slug)).replace(tzinfo=None)


def _instant(slug: str, stored: datetime) -> datetime:
    return stored.replace(tzinfo=_zone(slug)).astimezone(UTC)


def _commit_instant(day: int, hour: int = 10, minute: int = 0) -> datetime:
    return datetime(2021, 3, day, hour, minute, tzinfo=UTC)


def _task(slug: str, title: str, created: datetime, **dates: datetime) -> str:
    task = container.task_service.create(CreateTaskRequest(project=slug, title=title))
    values = {"created_at": created, "updated_at": created, **dates}
    assignments = ", ".join(f"{name} = ?" for name in values)
    with connect(slug) as conn:
        conn.execute(
            f"UPDATE tasks SET {assignments} WHERE id = ?",
            [*(_local(slug, value) for value in values.values()), task.id],
        )
    return task.id


def _comment(slug: str, task_id: str, created: datetime) -> str:
    comment = container.task_service.comment(slug, task_id, "a note", "note", None)
    with connect(slug) as conn:
        conn.execute(
            "UPDATE task_comments SET created_at = ? WHERE id = ?",
            [_local(slug, created), comment.id],
        )
    return comment.id


def _time_entry(slug: str, task_id: str, begin: datetime, end: datetime | None) -> str:
    entry_id = f"te-{begin.timestamp():.0f}-{task_id[:6]}"
    with connect(slug) as conn:
        conn.execute(
            "INSERT INTO task_time_entries (id, task_id, begin_at, end_at) VALUES (?, ?, ?, ?)",
            [entry_id, task_id, _local(slug, begin), _local(slug, end) if end else None],
        )
    return entry_id


def _attachment(slug: str, task_id: str, created: datetime) -> None:
    with connect(slug) as conn:
        conn.execute(
            "INSERT INTO task_attachments (id, task_id, filename, sha256, path, created_at) "
            "VALUES ('att-1', ?, 'shot.png', 'abc', '/nowhere/shot.png', ?)",
            [task_id, _local(slug, created)],
        )


def _dates(slug: str) -> dict:
    """Every history date in the project, keyed by row."""
    with connect(slug) as conn:
        tasks = conn.execute(
            "SELECT id, created_at, updated_at, done_at, claimed_at, archived_at, "
            "due_at, begin_at, end_at FROM tasks ORDER BY id"
        ).fetchall()
        comments = conn.execute("SELECT id, created_at FROM task_comments ORDER BY id").fetchall()
        attachments = conn.execute(
            "SELECT id, task_id, created_at FROM task_attachments ORDER BY id"
        ).fetchall()
        entries = conn.execute(
            "SELECT id, begin_at, end_at FROM task_time_entries ORDER BY id"
        ).fetchall()
    return {"tasks": tasks, "comments": comments, "attachments": attachments, "entries": entries}


def _outbox_rows(slug: str) -> int:
    with connect(slug) as conn:
        return conn.execute("SELECT count(*) FROM task_outbox").fetchone()[0]


def _redate(action: str, repo: TempRepo, **options):
    return server.memory_redate(action, project=SLUG, repo=repo.path, **{**WINDOW, **options})


@pytest.fixture
def history(project, repo):
    """Tasks in and out of the commit period, with comments, a file and clocks."""
    inside = _task(
        project, "Inside the period", _commit_instant(2, 12),
        done_at=_commit_instant(4, 9), due_at=datetime(2030, 1, 1, tzinfo=UTC),
    )
    on_commit = _task(project, "Created with commit 3", _commit_instant(3))
    outside = _task(project, "Before the period", _commit_instant(1) - timedelta(days=3))
    comment = _comment(project, inside, _commit_instant(3, 15))
    _attachment(project, inside, _commit_instant(3, 16))
    closed = _time_entry(project, inside, _commit_instant(2, 13), _commit_instant(2, 14, 25))
    running = _time_entry(project, on_commit, _commit_instant(3, 11), None)
    return {
        "inside": inside, "on_commit": on_commit, "outside": outside,
        "comment": comment, "closed_entry": closed, "running_entry": running,
    }


class TestPlan:
    def test_plan_writes_nothing_anywhere(self, history, repo):
        tip = repo.rev()
        refs = repo.refs()
        before = _dates(SLUG)
        outbox = _outbox_rows(SLUG)

        answer = _redate("plan", repo)

        assert answer["status"] == "ok", answer
        assert answer["applied"] is False
        assert repo.rev() == tip
        assert repo.refs() == refs
        assert not repo.journal_directory().exists()
        assert _dates(SLUG) == before
        assert _outbox_rows(SLUG) == outbox

    def test_plan_lists_the_tasks_of_the_period_only(self, history, repo):
        answer = _redate("plan", repo)
        ids = {task["id"] for task in answer["tasks"]["tasks"]}
        assert ids == {history["inside"], history["on_commit"]}

    def test_plan_renders_the_tables(self, history, repo):
        rendered = _redate("plan", repo)["rendered"]
        assert rendered.startswith("**selection:**")
        assert "| # | old sha | old author date | new sha | new date |" in rendered
        assert "| id | title | old created | new created | comments | attachments | time entries |" in rendered
        assert "Inside the period" in rendered
        assert "nothing was written" in rendered
        assert "action='apply'" in rendered

    def test_quiet_leaves_the_tables_out(self, history, repo):
        rendered = _redate("plan", repo, quiet=True)["rendered"]
        assert "| # |" not in rendered
        assert "**tasks:** 2 shifted" in rendered


class TestApply:
    def test_commits_and_tasks_move_by_one_mapping(self, history, repo):
        answer = _redate("apply", repo)
        assert answer["status"] == "ok", answer
        assert answer["verified"] is True
        new_dates = {row["old_sha"]: row["new_date"] for row in answer["rewritten"]}
        third = repo.log("%H", answer["old_tip"])[::-1][2]
        with connect(SLUG) as conn:
            created = conn.execute(
                "SELECT created_at FROM tasks WHERE id = ?", [history["on_commit"]]
            ).fetchone()[0]
        # A task created at the very instant of commit 3 lands exactly on
        # commit 3's new date: the timezone round trip is exact, not 3h off.
        assert _instant(SLUG, created) == datetime.fromisoformat(new_dates[third])

    def test_moved_task_times_land_in_working_hours(self, history, repo):
        _redate("apply", repo)
        with connect(SLUG) as conn:
            row = conn.execute(
                "SELECT created_at, done_at FROM tasks WHERE id = ?", [history["inside"]]
            ).fetchone()
        for stored in row:
            moment = _instant(SLUG, stored)
            assert moment.weekday() < 5
            assert (9, 30) <= (moment.hour, moment.minute) < (18, 30)

    def test_order_and_durations_are_kept(self, history, repo):
        before = _dates(SLUG)
        _redate("apply", repo)
        after = _dates(SLUG)
        entry_before = next(e for e in before["entries"] if e[0] == history["closed_entry"])
        entry_after = next(e for e in after["entries"] if e[0] == history["closed_entry"])
        assert entry_after[1] != entry_before[1]
        assert entry_after[2] - entry_after[1] == entry_before[2] - entry_before[1]
        task = next(t for t in after["tasks"] if t[0] == history["inside"])
        comment = next(c for c in after["comments"] if c[0] == history["comment"])
        assert task[1] <= comment[1] <= task[3]

    def test_planning_dates_running_clocks_and_other_tasks_stay(self, history, repo):
        before = _dates(SLUG)
        answer = _redate("apply", repo)
        after = _dates(SLUG)
        planning = {t[0]: t[6:] for t in before["tasks"]}
        assert {t[0]: t[6:] for t in after["tasks"]} == planning
        outside = history["outside"]
        assert next(t for t in after["tasks"] if t[0] == outside) == next(
            t for t in before["tasks"] if t[0] == outside)
        running = history["running_entry"]
        assert next(e for e in after["entries"] if e[0] == running) == next(
            e for e in before["entries"] if e[0] == running)
        assert answer["tasks"]["counts"]["running_time_entries_skipped"] == 1

    def test_no_outbox_rows_and_no_now_stamp(self, history, repo):
        outbox = _outbox_rows(SLUG)
        started = datetime.now(UTC)
        _redate("apply", repo)
        assert _outbox_rows(SLUG) == outbox
        with connect(SLUG) as conn:
            stamps = conn.execute("SELECT updated_at FROM tasks WHERE id IN (?, ?)",
                                  [history["inside"], history["on_commit"]]).fetchall()
        assert all(_instant(SLUG, row[0]) < started - timedelta(days=1) for row in stamps)

    def test_counts_are_reported_per_task(self, history, repo):
        answer = _redate("apply", repo)
        inside = next(t for t in answer["tasks"]["tasks"] if t["id"] == history["inside"])
        assert (inside["comments"], inside["attachments"], inside["time_entries"]) == (1, 1, 1)
        # Resolve both sides: on macOS the temp dir under /var is a symlink to /private/var,
        # and the undo path comes back resolved while journal_directory() does not.
        undo_file = Path(answer["tasks"]["undo_file"]).resolve()
        assert undo_file.is_relative_to(repo.journal_directory().resolve())

    def test_bound_project_gets_the_asoode_note(self, history, repo, monkeypatch):
        import memory_mcp.db.registry as registry
        monkeypatch.setattr(registry, "get_project_links", lambda slug, **_: [{"id": 1}])
        answer = _redate("apply", repo)
        assert answer["asoode_note"] == redate_service.ASOODE_NOTE
        assert "**asoode:**" in answer["rendered"]

    def test_a_failed_task_write_is_reported_beside_the_applied_commits(
        self, history, repo, monkeypatch,
    ):
        from memory_mcp.repositories.task_date_repository import TaskDateRepository

        def broken(self, project, image):
            raise RuntimeError("disk full")

        monkeypatch.setattr(TaskDateRepository, "write_image", broken)
        before = _dates(SLUG)
        answer = _redate("apply", repo)
        assert answer["applied"] is True
        assert "disk full" in answer["tasks"]["error"]
        assert "action='undo'" in answer["rendered"]
        assert _dates(SLUG) == before
        assert not list(repo.journal_directory().glob("tasks-*.json"))

    def test_include_tasks_false_moves_commits_only(self, history, repo):
        before = _dates(SLUG)
        answer = _redate("apply", repo, include_tasks=False)
        assert answer["applied"] is True
        assert answer["tasks"] is None
        assert _dates(SLUG) == before


class TestUndo:
    def test_undo_restores_the_branch_and_the_task_dates(self, history, repo):
        tip = repo.rev()
        before = _dates(SLUG)
        _redate("apply", repo)

        answer = server.memory_redate("undo", project=SLUG, repo=repo.path)

        assert answer["status"] == "ok", answer
        assert repo.rev() == tip
        assert _dates(SLUG) == before
        assert answer["tasks"]["restored_rows"] > 0
        assert answer["tasks"]["changed_since"] == []
        assert os.path.basename(answer["tasks"]["undo_file"]).startswith("tasks-undone-")
        assert "**undo:**" in answer["rendered"] and "restored" in answer["rendered"]

    def test_a_row_edited_after_the_apply_is_left_alone(self, history, repo):
        _redate("apply", repo)
        edited = datetime(2026, 11, 20, 12, 0)
        with connect(SLUG) as conn:
            conn.execute("UPDATE task_comments SET created_at = ? WHERE id = ?",
                         [edited, history["comment"]])

        answer = server.memory_redate("undo", project=SLUG, repo=repo.path)

        assert history["comment"] in answer["tasks"]["changed_since"]
        with connect(SLUG) as conn:
            kept = conn.execute("SELECT created_at FROM task_comments WHERE id = ?",
                                [history["comment"]]).fetchone()[0]
        assert kept == edited
        assert "| row id |" in answer["rendered"]

    def test_undo_with_nothing_recorded(self, project, repo):
        answer = server.memory_redate("undo", project=SLUG, repo=repo.path)
        assert answer["nothing_to_undo"] is True
        assert "nothing to undo" in answer["rendered"]


class TestVerifyAndForget:
    def test_verify_after_apply(self, history, repo):
        _redate("apply", repo)
        answer = server.memory_redate("verify", project=SLUG, repo=repo.path)
        assert answer["verified"] is True
        assert answer["rendered"].startswith("**verify: OK**")

    def test_forget_needs_force_before_the_push_and_takes_the_task_record(self, history, repo):
        applied = _redate("apply", repo)
        undo_file = applied["tasks"]["undo_file"]

        refused = server.memory_redate("forget", project=SLUG, repo=repo.path)
        assert refused["status"] == "refused"
        assert refused["rendered"].startswith("**refused:**")

        dry = server.memory_redate("forget", project=SLUG, repo=repo.path, force=True,
                                   dry_run=True)
        assert dry["task_undo_files"] == [undo_file]
        assert os.path.exists(undo_file)
        assert "| backup ref | sha |" in dry["rendered"]

        gone = server.memory_redate("forget", project=SLUG, repo=repo.path, force=True)
        assert gone["status"] == "ok", gone
        assert not os.path.exists(undo_file)
        assert gone["deleted_backup_refs"]
        assert "task undo file(s)" in gone["rendered"]


class TestTheEdges:
    def test_dirty_tree_is_a_refusal_with_redates_message(self, project, repo):
        repo.write("loose.txt", "uncommitted")
        repo.git("add", "loose.txt")
        answer = _redate("plan", repo)
        assert answer["status"] == "refused"
        assert answer["type"] == "SafetyError"
        assert "uncommitted changes" in answer["error"]

    def test_unknown_action_is_an_error(self, project, repo):
        answer = server.memory_redate("rebase", project=SLUG, repo=repo.path)
        assert "unknown action" in answer["error"]

    def test_project_is_required(self, repo):
        answer = server.memory_redate("plan", repo=repo.path)
        assert "No project specified" in answer["error"]

    def test_repo_defaults_to_the_projects_folder(self, project, repo):
        container.project_repo.update_project_path(SLUG, repo.path)
        answer = server.memory_redate("plan", project=SLUG, **WINDOW)
        assert answer["status"] == "ok", answer
        assert answer["count"] == len(COMMIT_DATES)

    def test_relative_repo_is_rejected(self, project):
        answer = server.memory_redate("plan", project=SLUG, repo="some/where")
        assert "absolute" in answer["error"]

    def test_bad_option_is_an_error_not_a_crash(self, project, repo):
        answer = _redate("plan", repo, mode="sideways")
        assert answer["status"] == "error"
        assert "unknown mode" in answer["error"]


class TestRendering:
    def test_long_tables_elide_the_middle(self):
        rows = [(str(index),) for index in range(1, 101)]
        lines = redate_service._table(("#",), rows)
        body = [line for line in lines if line.startswith("| ") and line != "| # |"]
        assert len(body) == 2 * redate_service.TABLE_EDGE_ROWS + 1
        assert "| ... |" in body
        assert body[0] == "| 1 |" and body[-1] == "| 100 |"
        assert any("60 rows elided" in line for line in lines)

    def test_short_tables_are_whole(self):
        rows = [(str(index),) for index in range(1, 41)]
        lines = redate_service._table(("#",), rows)
        assert "| ... |" not in lines

    def test_a_pipe_in_a_title_cannot_break_the_table(self):
        assert redate_service._cell("a | b\nc") == "a \\| b c"

    def test_the_payload_keeps_every_row(self, project):
        repo = TempRepo()
        try:
            for index in range(45):
                repo.commit(f"c{index}", when=f"2021-03-01T10:{index:02d}:00+0000")
            answer = _redate("plan", repo)
            assert len(answer["rewritten"]) == 45
            assert "| ... |" in answer["rendered"]
        finally:
            repo.cleanup()

    def test_the_answer_is_json_serialisable(self, history, repo):
        json.dumps(_redate("plan", repo))


def test_refusal_names_tool_parameters_not_cli_flags():
    from memory_mcp.services.redate_service import _failure, tool_wording

    text = tool_wording(
        "pass --allow-dirty or --force; git push --force-with-lease; run `redate undo`"
    )
    assert "`allow_dirty=true`" in text
    assert "`force=true`" in text
    assert "--force-with-lease" in text  # git's flag is left alone
    assert "`action='undo'`" in text

    rendered = _failure("refused", "SafetyError", "refused:\n  refs/a\n  refs/b")["rendered"]
    assert "- refs/a\n- refs/b" in rendered


def test_a_run_leaves_no_memory_or_task_behind(history, repo, project):
    tables = ("memories", "tasks", "task_comments", "sessions", "provenance")

    def counts():
        with connect(project) as conn:
            return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables}

    before = counts()
    for action in ("plan", "apply", "verify", "undo"):
        assert _redate(action, repo)["status"] == "ok"
    assert counts() == before
