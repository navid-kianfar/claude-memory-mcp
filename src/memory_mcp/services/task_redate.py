"""Move a project's task history with its re-dated commits.

`memory_redate` re-dates a run of unpushed commits; this module moves the tasks
created in the same period by the same old -> new mapping, so the board and the
git log tell one story.

The mapping is monotonic and built from the (old author date, new date) pairs
of the re-dated commits. Between two anchors a time is interpolated on the
*business time line* of the plan's window (the working-hours segments redate
schedules on), so a moved timestamp lands in working hours exactly like the
commits do. Before the first and after the last anchor it is shifted by that
edge anchor's offset. Nothing ever lands in the future.

Local only: nothing here enqueues an outbox row, because asoode cannot take a
historical created time or comment date. Undo is a before-image of every row
written, kept next to the redate journal under `.git/redate/` and keyed to the
backup ref of the apply it belongs to.
"""

from __future__ import annotations

import bisect
import json
import os
import urllib.parse
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from memory_mcp.db.connection import transaction
from memory_mcp.redate import engine, schedule
from memory_mcp.repositories.task_date_repository import (
    TASK_DATE_FIELDS, AttachmentDateRow, CommentDateRow, TaskDateImage,
    TaskDateRepository, TaskDateRow, TimeEntryDateRow,
)

UNDO_FILE_VERSION = 1
UNDO_PREFIX = "tasks-"
UNDONE_PREFIX = "tasks-undone-"
#: One second past the newest commit, so a task created in the same second as
#: the newest re-dated commit (but a few microseconds later) still counts.
PERIOD_END_SLACK = timedelta(seconds=1)


# --------------------------------------------------------------------------
# The mapping.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Anchor:
    """One re-dated commit: its old author instant and its new one (epochs)."""

    old: float
    new: float


class TimeMapping:
    """Monotonic old-instant -> new-instant function, in epoch seconds."""

    def __init__(
        self,
        anchors: Sequence[Anchor],
        segments: Sequence[schedule.Segment],
        ceiling: float | None = None,
    ) -> None:
        kept = _monotonic_anchors(anchors)
        if not kept:
            raise ValueError("a time mapping needs at least one anchor")
        if not segments:
            raise ValueError("a time mapping needs the plan's business-time segments")
        self._anchors = kept
        self._olds = tuple(anchor.old for anchor in kept)
        self._segments = tuple(segments)
        self._ceiling = ceiling

    @property
    def anchors(self) -> tuple[Anchor, ...]:
        return self._anchors

    def map(self, epoch: float) -> float:
        mapped = self._unclamped(epoch)
        if self._ceiling is not None and mapped > self._ceiling:
            return self._ceiling
        return mapped

    def _unclamped(self, epoch: float) -> float:
        first = self._anchors[0]
        last = self._anchors[-1]
        if epoch <= first.old:
            return epoch + (first.new - first.old)
        if epoch >= last.old:
            return epoch + (last.new - last.old)
        upper = bisect.bisect_right(self._olds, epoch)
        left = self._anchors[upper - 1]
        right = self._anchors[upper]
        fraction = (epoch - left.old) / (right.old - left.old)
        left_position = business_position(self._segments, left.new)
        right_position = business_position(self._segments, right.new)
        position = left_position + fraction * (right_position - left_position)
        return business_instant(self._segments, position)


def _monotonic_anchors(anchors: Sequence[Anchor]) -> tuple[Anchor, ...]:
    """Anchors sorted by old instant, keeping only a strictly increasing chain.

    The re-dated commits are scheduled in topological order, but their OLD
    author dates need not be (a rebase or a cherry-pick keeps the original
    author date). An anchor whose new date does not move forward with its old
    date would make the function go backwards, so it is dropped: the result
    is the deterministic greedy chain, oldest first.
    """
    ordered = sorted(anchors, key=lambda anchor: (anchor.old, anchor.new))
    kept: list[Anchor] = []
    for anchor in ordered:
        if kept and (anchor.old <= kept[-1].old or anchor.new <= kept[-1].new):
            continue
        kept.append(anchor)
    return tuple(kept)


def business_position(segments: Sequence[schedule.Segment], epoch: float) -> float:
    """How much working time lies before `epoch`; a closed instant counts as
    the start of the next open segment."""
    position = 0.0
    for segment in segments:
        if epoch >= segment.end:
            position += segment.length
            continue
        if epoch >= segment.start:
            return position + (epoch - segment.start)
        return position
    return position


def business_instant(segments: Sequence[schedule.Segment], position: float) -> float:
    """The instant `position` seconds into the business time line (the float
    twin of redate's `schedule._instant_for`)."""
    remaining = position
    for segment in segments:
        if remaining < segment.length:
            instant = segment.start + remaining
            # Float rounding can put a position a hair under the segment's end
            # exactly ON the closed edge; that instant belongs to the next one.
            if instant < segment.end:
                return instant
            remaining = 0.0
            continue
        remaining -= segment.length
    return float(segments[-1].end)


def mapping_for_plan(plan: engine.Plan, now: datetime) -> TimeMapping | None:
    """The mapping a plan implies, or None when it re-dates nothing."""
    if not plan.rewritten:
        return None
    anchors = tuple(
        Anchor(old=float(entry.commit.author.epoch), new=float(entry.new_epoch))
        for entry in plan.rewritten
    )
    segments = schedule.build_segments(
        plan.window, plan.timezone, plan.request.workdays, plan.request.hours,
    )
    return TimeMapping(anchors, segments, ceiling=now.timestamp())


# --------------------------------------------------------------------------
# What a rewrite did (or would do) to the tasks.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ShiftedTask:
    id: str
    title: str
    old_created_at: str | None
    new_created_at: str | None
    comments: int
    attachments: int
    time_entries: int

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "title": self.title,
            "old_created_at": self.old_created_at,
            "new_created_at": self.new_created_at,
            "comments": self.comments,
            "attachments": self.attachments,
            "time_entries": self.time_entries,
        }


@dataclass(frozen=True)
class TaskShift:
    """The task half of a plan or an apply."""

    period_start: str | None
    period_end: str | None
    db_timezone: str
    tasks: tuple[ShiftedTask, ...]
    before: TaskDateImage
    after: TaskDateImage
    running_entries_skipped: int = 0
    undo_file: str | None = None

    @property
    def counts(self) -> dict[str, int]:
        return {
            "tasks": len(self.tasks),
            "task_rows": len(self.after.tasks),
            "comments": len(self.after.comments),
            "attachments": len(self.after.attachments),
            "time_entries": len(self.after.time_entries),
            "running_time_entries_skipped": self.running_entries_skipped,
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "period": {"start": self.period_start, "end": self.period_end},
            "db_timezone": self.db_timezone,
            "counts": self.counts,
            "tasks": [task.to_dict() for task in self.tasks],
            "undo_file": self.undo_file,
        }


@dataclass(frozen=True)
class TaskRestore:
    """What undo did to the task dates."""

    undo_file: str | None
    restored: int = 0
    already_original: int = 0
    changed_since: tuple[str, ...] = ()
    note: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "undo_file": self.undo_file,
            "restored_rows": self.restored,
            "already_original_rows": self.already_original,
            "changed_since": list(self.changed_since),
            "note": self.note,
        }


# --------------------------------------------------------------------------
# The service.
# --------------------------------------------------------------------------


class TaskRedateService:
    def __init__(self, repo: TaskDateRepository | None = None) -> None:
        self._repo = repo or TaskDateRepository()

    def preview(self, slug: str, plan: engine.Plan, now: datetime) -> TaskShift:
        """What apply would do. Reads only."""
        return self._compute(slug, plan, now)

    def apply(self, slug: str, plan: engine.Plan, now: datetime) -> TaskShift:
        """Rewrite the dates, after saving the before-image for undo.

        Read, compute and write share one transaction, so the before-image is
        exactly what was overwritten. The undo file is written first: if the
        commit then fails, undo finds the rows already original and says so.
        """
        with transaction(slug):
            shift = self._compute(slug, plan, now)
            if shift.after.is_empty:
                return shift
            path = _undo_path(plan.journal_directory, plan.backup_ref)
            _write_json(path, _undo_payload(slug, plan, shift))
            try:
                self._repo.write_image(slug, shift.after)
            except BaseException:
                # Nothing was written, so there is nothing to undo either.
                _remove_quietly(path)
                raise
        return replace(shift, undo_file=path)

    def undo(self, slug: str, journal_directory: str, backup_ref: str | None) -> TaskRestore:
        """Restore the dates an apply changed, row by row.

        A row restores only while it still holds exactly what the apply wrote;
        one edited since (a new comment bumps its task's updated_at) is left as
        it is and reported, never overwritten with old data.
        """
        if not backup_ref:
            return TaskRestore(undo_file=None, note="no task dates were recorded for this pass")
        path = _undo_path(journal_directory, backup_ref)
        payload = _read_json(path)
        if payload is None:
            return TaskRestore(undo_file=None, note="no task dates were recorded for this pass")
        if payload.get("project") != slug:
            return TaskRestore(
                undo_file=path,
                note=(
                    f"the task dates of this pass belong to project "
                    f"{payload.get('project')!r}, not {slug!r}; they were left alone"
                ),
            )
        before = _image_from_json(payload["before"])
        after = _image_from_json(payload["after"])
        with transaction(slug):
            current = self._repo.read_image(slug, _task_ids_of(after))
            restore, already, changed = _rows_to_restore(before, after, current)
            if not restore.is_empty:
                self._repo.write_image(slug, restore)
        archived = _archive_undo_file(path)
        return TaskRestore(
            undo_file=archived,
            restored=_row_count(restore),
            already_original=already,
            changed_since=changed,
        )

    def _compute(self, slug: str, plan: engine.Plan, now: datetime) -> TaskShift:
        zone_name = self._repo.timezone_name(slug)
        zone = _zone(zone_name)
        mapping = mapping_for_plan(plan, now)
        if mapping is None:
            empty = TaskDateImage()
            return TaskShift(None, None, zone_name, (), empty, empty)
        author_epochs = tuple(entry.commit.author.epoch for entry in plan.rewritten)
        start = _naive(datetime.fromtimestamp(min(author_epochs), zone))
        end = _naive(datetime.fromtimestamp(max(author_epochs), zone))
        task_ids = self._repo.task_ids_created_between(slug, start, end + PERIOD_END_SLACK)
        before = self._repo.read_image(slug, task_ids)
        shift_value = _shifter(mapping, zone)
        after, running = _mapped_image(before, shift_value)
        changed_before = _restrict(before, after)
        tasks = _summaries(changed_before, after, before, zone)
        return TaskShift(
            period_start=_aware_iso(start, zone),
            period_end=_aware_iso(end, zone),
            db_timezone=zone_name,
            tasks=tasks,
            before=changed_before,
            after=after,
            running_entries_skipped=running,
        )


def forget_undo_files(
    journal_directory: str, backup_refs: Sequence[str], dry_run: bool,
) -> tuple[str, ...]:
    """The task undo files tied to these backup refs; removed unless dry_run.

    `redate forget` drops the backup refs and journals; the task before-images
    are the same kind of trace and go with them.
    """
    found: list[str] = []
    for backup_ref in backup_refs:
        for path in (_undo_path(journal_directory, backup_ref),
                     _undo_path(journal_directory, backup_ref, undone=True)):
            if not os.path.exists(path):
                continue
            found.append(path)
            if not dry_run:
                os.unlink(path)
    return tuple(found)


# --------------------------------------------------------------------------
# Mapping rows.
# --------------------------------------------------------------------------


Shifter = Callable[[datetime], datetime]


def _shifter(mapping: TimeMapping, zone: tzinfo) -> Shifter:
    def shift(value: datetime) -> datetime:
        epoch = value.replace(tzinfo=zone).timestamp()
        moved = mapping.map(epoch)
        return _naive(datetime.fromtimestamp(moved, zone))
    return shift


def _maybe(shift: Shifter, value: datetime | None) -> datetime | None:
    return None if value is None else shift(value)


def _mapped_image(
    image: TaskDateImage, shift: Shifter,
) -> tuple[TaskDateImage, int]:
    """The rows whose dates change, with their new dates; and how many running
    clocks were left alone (moving a running clock's start would add or take
    away tracked time, since its end is "now")."""
    tasks = tuple(
        moved for row in image.tasks
        if (moved := TaskDateRow(
            row.id, row.title,
            *(_maybe(shift, getattr(row, field)) for field in TASK_DATE_FIELDS),
        )) != row
    )
    comments = tuple(
        moved for row in image.comments
        if (moved := CommentDateRow(row.id, row.task_id, _maybe(shift, row.created_at))) != row
    )
    attachments = tuple(
        moved for row in image.attachments
        if (moved := AttachmentDateRow(row.id, row.task_id, _maybe(shift, row.created_at)))
        != row
    )
    entries: list[TimeEntryDateRow] = []
    running = 0
    for row in image.time_entries:
        if row.end_at is None:
            running += 1
            continue
        new_begin = shift(row.begin_at)
        # The naive difference is what the app counts as tracked time, so
        # keeping it keeps the minutes exactly.
        duration = row.end_at - row.begin_at
        moved = TimeEntryDateRow(row.id, row.task_id, new_begin, new_begin + duration)
        if moved != row:
            entries.append(moved)
    return TaskDateImage(tasks, comments, attachments, tuple(entries)), running


def _restrict(image: TaskDateImage, to: TaskDateImage) -> TaskDateImage:
    """`image` limited to the rows that appear in `to`."""
    task_keys = {row.id for row in to.tasks}
    comment_keys = {row.id for row in to.comments}
    attachment_keys = {(row.id, row.task_id) for row in to.attachments}
    entry_keys = {row.id for row in to.time_entries}
    return TaskDateImage(
        tasks=tuple(row for row in image.tasks if row.id in task_keys),
        comments=tuple(row for row in image.comments if row.id in comment_keys),
        attachments=tuple(
            row for row in image.attachments if (row.id, row.task_id) in attachment_keys
        ),
        time_entries=tuple(row for row in image.time_entries if row.id in entry_keys),
    )


def _summaries(
    before: TaskDateImage, after: TaskDateImage, selected: TaskDateImage, zone: tzinfo,
) -> tuple[ShiftedTask, ...]:
    comments = Counter(row.task_id for row in after.comments)
    attachments = Counter(row.task_id for row in after.attachments)
    entries = Counter(row.task_id for row in after.time_entries)
    new_created = {row.id: row.created_at for row in after.tasks}
    old_created = {row.id: row.created_at for row in before.tasks}
    touched = set(new_created) | set(comments) | set(attachments) | set(entries)
    summaries: list[ShiftedTask] = []
    for row in selected.tasks:
        if row.id not in touched:
            continue
        old = old_created.get(row.id, row.created_at)
        new = new_created.get(row.id, row.created_at)
        summaries.append(ShiftedTask(
            id=row.id,
            title=row.title,
            old_created_at=_aware_iso(old, zone),
            new_created_at=_aware_iso(new, zone),
            comments=comments[row.id],
            attachments=attachments[row.id],
            time_entries=entries[row.id],
        ))
    return tuple(summaries)


def _task_ids_of(image: TaskDateImage) -> tuple[str, ...]:
    """Every task a row of `image` belongs to."""
    ids = {row.id for row in image.tasks}
    ids |= {row.task_id for row in image.comments}
    ids |= {row.task_id for row in image.attachments}
    ids |= {row.task_id for row in image.time_entries}
    return tuple(sorted(ids))


def _rows_to_restore(
    before: TaskDateImage, after: TaskDateImage, current: TaskDateImage,
) -> tuple[TaskDateImage, int, tuple[str, ...]]:
    """Which before-image rows may be written back, how many are already back,
    and the ids of the rows changed since the apply (left alone)."""
    already = 0
    changed: list[str] = []

    def pick(rows_before, rows_after, rows_current, key):
        nonlocal already
        now_by_key = {key(row): row for row in rows_current}
        after_by_key = {key(row): row for row in rows_after}
        chosen = []
        for row in rows_before:
            current_row = now_by_key.get(key(row))
            if current_row is None:
                continue
            if current_row == row:
                already += 1
            elif current_row == after_by_key.get(key(row)):
                chosen.append(row)
            else:
                changed.append(_describe_key(key(row)))
        return tuple(chosen)

    def by_id(row):
        return row.id

    def by_attachment(row):
        return (row.id, row.task_id)

    restore = TaskDateImage(
        tasks=pick(before.tasks, after.tasks, current.tasks, by_id),
        comments=pick(before.comments, after.comments, current.comments, by_id),
        attachments=pick(
            before.attachments, after.attachments, current.attachments, by_attachment,
        ),
        time_entries=pick(
            before.time_entries, after.time_entries, current.time_entries, by_id,
        ),
    )
    return restore, already, tuple(changed)


def _describe_key(key: object) -> str:
    if isinstance(key, tuple):
        return "/".join(str(part) for part in key)
    return str(key)


def _row_count(image: TaskDateImage) -> int:
    return (len(image.tasks) + len(image.comments) + len(image.attachments)
            + len(image.time_entries))


# --------------------------------------------------------------------------
# Time zones.
# --------------------------------------------------------------------------


def _zone(name: str) -> tzinfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError(
            f"the project database reports TimeZone={name!r}, which is not an IANA zone; "
            "task dates cannot be converted safely"
        ) from error


def _naive(moment: datetime) -> datetime:
    return moment.replace(tzinfo=None)


def _aware_iso(value: datetime | None, zone: tzinfo) -> str | None:
    return None if value is None else value.replace(tzinfo=zone).isoformat()


# --------------------------------------------------------------------------
# The undo file.
# --------------------------------------------------------------------------


def _undo_path(journal_directory: str, backup_ref: str, *, undone: bool = False) -> str:
    stamp = backup_ref[len(engine.BACKUP_REF_PREFIX):] if backup_ref.startswith(
        engine.BACKUP_REF_PREFIX) else backup_ref
    prefix = UNDONE_PREFIX if undone else UNDO_PREFIX
    return os.path.join(journal_directory, f"{prefix}{urllib.parse.quote(stamp, safe='')}.json")


def _archive_undo_file(path: str) -> str:
    """Keep the record as an audit trail under a name undo never reads again."""
    directory, name = os.path.split(path)
    archived = os.path.join(directory, UNDONE_PREFIX + name[len(UNDO_PREFIX):])
    os.replace(path, archived)
    return archived


def _undo_payload(slug: str, plan: engine.Plan, shift: TaskShift) -> dict[str, object]:
    return {
        "version": UNDO_FILE_VERSION,
        "tool": "memory_redate",
        "project": slug,
        "branch": plan.branch,
        "backup_ref": plan.backup_ref,
        "old_tip": plan.old_tip,
        "new_tip": plan.new_tip,
        "db_timezone": shift.db_timezone,
        "before": _image_to_json(shift.before),
        "after": _image_to_json(shift.after),
    }


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _from_iso(value: object) -> datetime | None:
    return None if value is None else datetime.fromisoformat(str(value))


def _image_to_json(image: TaskDateImage) -> dict[str, object]:
    return {
        "tasks": [
            {"id": row.id, "title": row.title,
             **{field: _iso(getattr(row, field)) for field in TASK_DATE_FIELDS}}
            for row in image.tasks
        ],
        "comments": [
            {"id": row.id, "task_id": row.task_id, "created_at": _iso(row.created_at)}
            for row in image.comments
        ],
        "attachments": [
            {"id": row.id, "task_id": row.task_id, "created_at": _iso(row.created_at)}
            for row in image.attachments
        ],
        "time_entries": [
            {"id": row.id, "task_id": row.task_id,
             "begin_at": _iso(row.begin_at), "end_at": _iso(row.end_at)}
            for row in image.time_entries
        ],
    }


def _image_from_json(data: dict) -> TaskDateImage:
    return TaskDateImage(
        tasks=tuple(
            TaskDateRow(row["id"], row["title"],
                        *(_from_iso(row[field]) for field in TASK_DATE_FIELDS))
            for row in data.get("tasks", ())
        ),
        comments=tuple(
            CommentDateRow(row["id"], row["task_id"], _from_iso(row["created_at"]))
            for row in data.get("comments", ())
        ),
        attachments=tuple(
            AttachmentDateRow(row["id"], row["task_id"], _from_iso(row["created_at"]))
            for row in data.get("attachments", ())
        ),
        time_entries=tuple(
            TimeEntryDateRow(row["id"], row["task_id"], _from_iso(row["begin_at"]),
                             _from_iso(row["end_at"]))
            for row in data.get("time_entries", ())
        ),
    )


def _write_json(path: str, payload: dict[str, object]) -> None:
    # Same durability as redate's own journal: temp file, fsync, atomic rename.
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = f"{path}.tmp-{os.getpid()}"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _remove_quietly(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        return


def _read_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"cannot read the task undo record at {path}: {error}") from error
    if not isinstance(payload, dict) or "before" not in payload or "after" not in payload:
        raise ValueError(f"the task undo record at {path} is malformed")
    return payload


__all__ = [
    "Anchor",
    "ShiftedTask",
    "TaskRedateService",
    "TaskRestore",
    "TaskShift",
    "TimeMapping",
    "business_instant",
    "business_position",
    "forget_undo_files",
    "mapping_for_plan",
]
