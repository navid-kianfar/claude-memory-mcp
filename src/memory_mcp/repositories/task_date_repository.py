"""Task date rewrite - the SQL behind `memory_redate`'s task half.

Reads and writes ONLY the history timestamps of tasks, their comments,
attachments and time entries. Two things it deliberately never does, unlike
every write in TaskRepository:

- it never sets `updated_at = current_timestamp`: the dates it writes ARE the
  history, so stamping "now" would undo the rewrite it is making;
- it never appends a task_outbox row: asoode cannot take a historical created
  time or comment date, so the rewrite is local-only by design.

The planning dates on `tasks` (due_at, begin_at, end_at) are never read here.

Naive TIMESTAMPs in these tables are wall-clock time in the connection's
`TimeZone` setting (`current_timestamp` and tz-aware parameters are both cast
through it), which `timezone_name` reports so the caller can convert exactly.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from memory_mcp.db.connection import connect, transaction

#: More tasks than this in one redate period is refused rather than silently
#: truncated: a partial rewrite would leave the board telling two stories.
MAX_TASKS = 5000
#: Rows per UPDATE ... FROM (VALUES ...) statement, to keep the parameter list
#: of one statement bounded.
WRITE_CHUNK = 500

TASK_DATE_FIELDS: tuple[str, ...] = (
    "created_at", "updated_at", "done_at", "claimed_at", "archived_at",
)


class TooManyTasksError(ValueError):
    """The period holds more tasks than one rewrite will take."""


@dataclass(frozen=True)
class TaskDateRow:
    id: str
    title: str
    created_at: datetime | None
    updated_at: datetime | None
    done_at: datetime | None
    claimed_at: datetime | None
    archived_at: datetime | None


@dataclass(frozen=True)
class CommentDateRow:
    id: str
    task_id: str
    created_at: datetime | None


@dataclass(frozen=True)
class AttachmentDateRow:
    # An attachment row is unique per (id, task_id): the content-addressed id
    # can repeat across tasks.
    id: str
    task_id: str
    created_at: datetime | None


@dataclass(frozen=True)
class TimeEntryDateRow:
    id: str
    task_id: str
    begin_at: datetime
    end_at: datetime | None


@dataclass(frozen=True)
class TaskDateImage:
    """Every date a rewrite touches, for one set of tasks."""

    tasks: tuple[TaskDateRow, ...] = ()
    comments: tuple[CommentDateRow, ...] = ()
    attachments: tuple[AttachmentDateRow, ...] = ()
    time_entries: tuple[TimeEntryDateRow, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (self.tasks or self.comments or self.attachments or self.time_entries)


class TaskDateRepository:
    """Stateless; every method opens (or joins) the project's connection."""

    def timezone_name(self, project: str) -> str:
        with connect(project) as conn:
            row = conn.execute("SELECT current_setting('TimeZone')").fetchone()
        return str(row[0])

    def task_ids_created_between(
        self, project: str, start: datetime, end_exclusive: datetime,
    ) -> tuple[str, ...]:
        """Ids of the tasks created in [start, end_exclusive), oldest first.

        Archived and finished tasks count: they were created in the period too.
        """
        with connect(project) as conn:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE created_at >= ? AND created_at < ? "
                "ORDER BY created_at ASC, id ASC LIMIT ?",
                [start, end_exclusive, MAX_TASKS + 1],
            ).fetchall()
        if len(rows) > MAX_TASKS:
            raise TooManyTasksError(
                f"more than {MAX_TASKS} tasks were created in this period; narrow the "
                "commit selection or pass include_tasks=false"
            )
        return tuple(row[0] for row in rows)

    def read_image(self, project: str, task_ids: Sequence[str]) -> TaskDateImage:
        """The dates of these tasks and of everything hanging off them."""
        if not task_ids:
            return TaskDateImage()
        ids = list(task_ids)
        marks = ", ".join("?" for _ in ids)
        with connect(project) as conn:
            task_rows = conn.execute(
                f"SELECT id, title, {', '.join(TASK_DATE_FIELDS)} FROM tasks "
                f"WHERE id IN ({marks}) ORDER BY created_at ASC, id ASC",
                ids,
            ).fetchall()
            comment_rows = conn.execute(
                f"SELECT id, task_id, created_at FROM task_comments "
                f"WHERE task_id IN ({marks}) ORDER BY created_at ASC, id ASC",
                ids,
            ).fetchall()
            attachment_rows = conn.execute(
                f"SELECT id, task_id, created_at FROM task_attachments "
                f"WHERE task_id IN ({marks}) ORDER BY created_at ASC, id ASC",
                ids,
            ).fetchall()
            entry_rows = conn.execute(
                f"SELECT id, task_id, begin_at, end_at FROM task_time_entries "
                f"WHERE task_id IN ({marks}) ORDER BY begin_at ASC, id ASC",
                ids,
            ).fetchall()
        return TaskDateImage(
            tasks=tuple(TaskDateRow(*row) for row in task_rows),
            comments=tuple(CommentDateRow(*row) for row in comment_rows),
            attachments=tuple(AttachmentDateRow(*row) for row in attachment_rows),
            time_entries=tuple(TimeEntryDateRow(*row) for row in entry_rows),
        )

    def write_image(self, project: str, image: TaskDateImage) -> None:
        """Set every row named in `image` to exactly the dates it carries.

        One transaction, set-based per table (UPDATE ... FROM VALUES). A row
        that no longer exists simply matches nothing.
        """
        with transaction(project) as conn:
            for chunk in _chunks(image.tasks):
                _update_tasks(conn, chunk)
            for chunk in _chunks(image.comments):
                _update_keyed(conn, "task_comments", ("id",), ("created_at",), chunk)
            for chunk in _chunks(image.attachments):
                _update_keyed(
                    conn, "task_attachments", ("id", "task_id"), ("created_at",), chunk,
                )
            for chunk in _chunks(image.time_entries):
                _update_keyed(
                    conn, "task_time_entries", ("id",), ("begin_at", "end_at"), chunk,
                )


def _chunks(rows: Sequence) -> tuple[Sequence, ...]:
    return tuple(rows[i:i + WRITE_CHUNK] for i in range(0, len(rows), WRITE_CHUNK))


def _update_tasks(conn, rows: Sequence[TaskDateRow]) -> None:
    _update_keyed(conn, "tasks", ("id",), TASK_DATE_FIELDS, rows)


def _update_keyed(
    conn, table: str, keys: tuple[str, ...], fields: tuple[str, ...], rows: Sequence,
) -> None:
    # Table and column names come from the constants above, never from input;
    # every value is a bound parameter. The CASTs give the VALUES list a type
    # even when the first row's value is NULL.
    if not rows:
        return
    placeholders = ", ".join(
        ["?"] * len(keys) + ["CAST(? AS TIMESTAMP)"] * len(fields)
    )
    values_sql = ", ".join(f"({placeholders})" for _ in rows)
    columns = (*keys, *fields)
    assignments = ", ".join(f"{field} = v.{field}" for field in fields)
    match = " AND ".join(f"{table}.{key} = v.{key}" for key in keys)
    params: list = []
    for row in rows:
        params.extend(getattr(row, column) for column in columns)
    conn.execute(
        f"UPDATE {table} SET {assignments} "
        f"FROM (VALUES {values_sql}) AS v({', '.join(columns)}) WHERE {match}",
        params,
    )
