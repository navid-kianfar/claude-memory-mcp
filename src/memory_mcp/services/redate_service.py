"""`memory_redate`: re-date a project's unpushed commits and its tasks together.

The git half is the vendored redate engine, driven exactly as its CLI drives
it - same request parsing (`cli._request_from_args`), same JSON payload
(`cli._payload`), same refusals - but with the repo path passed in, never the
process cwd (this runs inside the daemon). The task half is
`services.task_redate`. Every answer carries `rendered`, markdown the harness
shows to the user as it is, beside the structured payload.

`plan` writes nothing: no git object, no ref, no journal, no database row.
"""

from __future__ import annotations

import argparse
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone

from memory_mcp.redate import __version__, cli, engine, forget, git, journal, schedule
from memory_mcp.services.task_redate import TaskRedateService, forget_undo_files

TOOL = "redate"
ACTIONS: frozenset[str] = frozenset({"plan", "apply", "undo", "verify", "forget"})
REWRITE_ACTIONS: frozenset[str] = frozenset({"plan", "apply"})
#: Past this many rows a table keeps its head and tail and elides the middle;
#: the payload always has every row.
TABLE_ROW_LIMIT = 40
TABLE_EDGE_ROWS = 20
DATE_FORMAT = cli.DATE_FORMAT
ASOODE_NOTE = (
    "Task dates were changed locally only. The bound asoode board keeps its own "
    "created and comment dates: asoode cannot take historical dates, and nothing "
    "was queued for it."
)


@dataclass(frozen=True)
class RedateOptions:
    """Every redate knob, named as the tool exposes it."""

    ref: str = cli.DEFAULT_REF
    days: int = engine.DEFAULT_DAYS
    start: str | None = None
    end: str | None = None
    from_value: str | None = None
    to_value: str | None = None
    range_spec: str | None = None
    last: int | None = None
    skip: int | None = None
    mode: str = "even"
    workdays: str = cli.DEFAULT_WORKDAYS
    hours: str = cli.DEFAULT_HOURS
    any_hours: bool = False
    min_gap: str = cli.DEFAULT_MIN_GAP
    jitter: str = cli.DEFAULT_JITTER
    seed: int = 0
    tz: str | None = None
    keep_committer: bool = False
    force: bool = False
    allow_dirty: bool = False
    all_branches: bool = False
    dry_run: bool = False
    quiet: bool = False


@dataclass(frozen=True)
class RedateContext:
    """Who the run is for: the project, its repo, and whether tasks move."""

    slug: str
    repo: str
    include_tasks: bool
    asoode_bound: bool


class RedateService:
    def __init__(
        self,
        tasks: TaskRedateService | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._tasks = tasks or TaskRedateService()
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def run(self, action: str, context: RedateContext, options: RedateOptions) -> dict:
        """Dispatch one action. redate's refusals and failures come back as
        answers with redate's own message, never as exceptions."""
        if action not in ACTIONS:
            raise ValueError(
                f"unknown action {action!r}: use one of {', '.join(sorted(ACTIONS))}"
            )
        try:
            return self._dispatch(action, context, options)
        except engine.SafetyError as error:
            return _failure("refused", "SafetyError", str(error))
        except engine.RedateError as error:
            return _failure("error", "RedateError", str(error))
        except (git.GitError, schedule.ScheduleError) as error:
            return _failure("error", type(error).__name__, str(error))

    def _dispatch(self, action: str, context: RedateContext, options: RedateOptions) -> dict:
        match action:
            case "plan" | "apply":
                return self._rewrite(action, context, options)
            case "undo":
                return self._undo(context, options)
            case "verify":
                return self._verify(context, options)
            case "forget":
                return self._forget(context, options)
            case _:
                raise ValueError(f"unknown action {action!r}")

    # -- plan / apply ------------------------------------------------------

    def _rewrite(self, action: str, context: RedateContext, options: RedateOptions) -> dict:
        request = cli._request_from_args(_namespace(options))
        plan = engine.build_plan(context.repo, request)
        if plan.is_noop:
            payload = cli._payload(plan, applied=False, issues=(), journal_path=None)
            payload["nothing_to_do"] = True
            payload["tasks"] = None
            payload["status"] = "ok"
            payload["rendered"] = render_rewrite(payload, options.quiet, nothing_to_do=True)
            return payload
        if action == "plan":
            return self._plan(plan, context, options)
        return self._apply(plan, context, options)

    def _plan(self, plan: engine.Plan, context: RedateContext, options: RedateOptions) -> dict:
        payload = cli._payload(plan, applied=False, issues=(), journal_path=None)
        tasks = None
        if context.include_tasks:
            tasks = self._tasks.preview(context.slug, plan, self._clock()).to_dict()
        payload["tasks"] = tasks
        payload["asoode_note"] = _asoode_note(context, tasks)
        payload["status"] = "ok"
        payload["rendered"] = render_rewrite(payload, options.quiet)
        return payload

    def _apply(self, plan: engine.Plan, context: RedateContext, options: RedateOptions) -> dict:
        result = engine.apply_plan(plan)
        issues = engine.verify_plan(plan)
        payload = cli._payload(
            plan, applied=True, issues=issues, journal_path=result.journal_path,
        )
        payload["status"] = "ok" if not issues else "error"
        tasks: dict | None = None
        if issues:
            # The branch moved but did not verify: the user is told to undo,
            # and the tasks must not move on top of a result nobody trusts.
            tasks = {"skipped": "the commit rewrite did not verify; task dates were not touched"}
        elif context.include_tasks:
            tasks = self._apply_tasks(plan, context)
        payload["tasks"] = tasks
        payload["asoode_note"] = _asoode_note(context, tasks)
        payload["rendered"] = render_rewrite(payload, options.quiet)
        return payload

    def _apply_tasks(self, plan: engine.Plan, context: RedateContext) -> dict:
        # The branch has already moved. A failure here must not hide that: it
        # is reported in the answer, next to the applied commits, with the way
        # back.
        try:
            return self._tasks.apply(context.slug, plan, self._clock()).to_dict()
        except Exception as error:  # noqa: BLE001 - reported, see above
            return {
                "error": (
                    f"the commits were re-dated, but the task dates could not be: {error}. "
                    "No task row was changed. Run action='undo' to put the commits back "
                    "too, or leave the tasks as they are."
                ),
            }

    # -- undo / verify / forget -------------------------------------------

    def _undo(self, context: RedateContext, options: RedateOptions) -> dict:
        result = engine.undo(context.repo, ref=options.ref)
        payload: dict = {
            "tool": TOOL,
            "version": __version__,
            "branch": result.branch,
            "ref": result.ref,
            "restored_tip": result.restored_tip,
            "previous_tip": result.previous_tip,
            "already_undone": result.already_undone,
            "nothing_to_undo": result.nothing_to_undo,
            "journal_archive": result.journal_archive,
            "backup_ref": result.backup_ref,
        }
        tasks = None
        if context.include_tasks and not result.nothing_to_undo:
            directory = journal.directory(engine.require_repository(context.repo))
            tasks = self._tasks.undo(context.slug, directory, result.backup_ref).to_dict()
        payload["tasks"] = tasks
        payload["status"] = "ok"
        payload["rendered"] = render_undo(payload)
        return payload

    def _verify(self, context: RedateContext, options: RedateOptions) -> dict:
        issues = engine.verify_journal(context.repo, ref=options.ref)
        payload: dict = {
            "tool": TOOL,
            "version": __version__,
            "verified": not issues,
            "issues": [{"sha": issue.sha, "problem": issue.problem} for issue in issues],
        }
        payload["status"] = "ok" if not issues else "error"
        payload["rendered"] = render_verify(payload)
        return payload

    def _forget(self, context: RedateContext, options: RedateOptions) -> dict:
        plan = forget.plan_forget(
            context.repo,
            ref=options.ref,
            all_branches=options.all_branches,
            force=options.force,
            preview=options.dry_run,
        )
        result = None if options.dry_run else forget.forget(plan)
        deleted_refs = result.deleted_backup_refs if result else ()
        deleted_journals = result.deleted_journal_paths if result else ()
        remaining = result.remaining_backup_refs if result else ()
        refs_for_tasks = (
            tuple(name for name, _sha in plan.backup_refs) if options.dry_run else deleted_refs
        )
        task_files = forget_undo_files(
            journal.directory(plan.repo), refs_for_tasks, dry_run=options.dry_run,
        )
        payload: dict = {
            "tool": TOOL,
            "version": __version__,
            "branch": plan.branch,
            "all": plan.all_branches,
            "dry_run": options.dry_run,
            "force": options.force,
            "backup_refs": [{"ref": name, "sha": sha} for name, sha in plan.backup_refs],
            "journal_files": list(plan.journal_paths),
            "unsafe_backup_refs": [
                {"ref": name, "sha": sha} for name, sha in plan.unsafe_backup_refs
            ],
            "skipped_backup_refs": [
                {"ref": name, "sha": sha} for name, sha in plan.skipped_backup_refs
            ],
            "skipped_journal_files": list(plan.skipped_journal_paths),
            "unattributed_backup_refs": list(plan.unattributed_backup_refs),
            "would_refuse_without_force": bool(plan.unsafe_backup_refs),
            "deleted_backup_refs": list(deleted_refs),
            "deleted_journal_files": list(deleted_journals),
            "remaining_backup_refs": list(remaining),
            "undo_possible": bool(plan.journal_paths) and bool(options.dry_run),
            "task_undo_files": list(task_files),
            "label": plan.label,
            "nothing_to_do": plan.nothing_to_do,
        }
        payload["status"] = "ok"
        payload["rendered"] = render_forget(payload)
        return payload


def _namespace(options: RedateOptions) -> argparse.Namespace:
    """The argparse namespace upstream's CLI would have built, so the request
    is parsed and validated by exactly the same code."""
    return argparse.Namespace(
        ref=options.ref,
        days=options.days,
        start=options.start,
        end=options.end,
        from_value=options.from_value,
        to_value=options.to_value,
        range_spec=options.range_spec,
        last=options.last,
        skip=options.skip,
        mode=_checked_mode(options.mode),
        workdays=options.workdays,
        hours=options.hours,
        any_hours=options.any_hours,
        min_gap=options.min_gap,
        jitter=options.jitter,
        seed=options.seed,
        tz=options.tz,
        keep_committer=options.keep_committer,
        force=options.force,
        allow_dirty=options.allow_dirty,
    )


def _checked_mode(mode: str) -> str:
    # argparse's `choices` did this check on the command line.
    if mode not in schedule.MODES:
        raise engine.RedateError(
            f"unknown mode {mode!r}: use one of {', '.join(schedule.MODES)}"
        )
    return mode


def _asoode_note(context: RedateContext, tasks: dict | None) -> str | None:
    if not context.asoode_bound or not tasks or not tasks.get("tasks"):
        return None
    return ASOODE_NOTE


# redate's messages name its command-line flags. Through the tool those are
# parameters, so the message is translated to what the caller can actually pass.
# Only redate's own flags: git's (--force-with-lease, --unshallow, --mirror) stay.
_FLAG_TO_PARAM = {
    "--allow-dirty": "allow_dirty=true",
    "--any-hours": "any_hours=true",
    "--keep-committer": "keep_committer=true",
    "--dry-run": "dry_run=true",
    "--min-gap": "min_gap",
    "--workdays": "workdays",
    "--hours": "hours",
    "--days": "days",
    "--start": "start",
    "--end": "end",
    "--from": "from_value",
    "--to": "to_value",
    "--range": "range_spec",
    "--last": "last",
    "--skip": "skip",
    "--tz": "tz",
    "--ref": "ref",
    "--all": "all_branches=true",
    "--force": "force=true",
}
_FLAG_PATTERN = re.compile(
    r"(?<![\w-])("
    + "|".join(re.escape(flag) for flag in sorted(_FLAG_TO_PARAM, key=len, reverse=True))
    + r")(?![\w-])"
)
_COMMAND_PATTERN = re.compile(r"`?redate (plan|apply|undo|verify|forget)`?")


def tool_wording(message: str) -> str:
    """Rewrite redate's CLI vocabulary into memory_redate's parameters."""
    message = _COMMAND_PATTERN.sub(lambda m: f"`action='{m.group(1)}'`", message)
    return _FLAG_PATTERN.sub(lambda m: f"`{_FLAG_TO_PARAM[m.group(1)]}`", message)


def _failure(status: str, kind: str, message: str) -> dict:
    message = tool_wording(message)
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    rendered = f"**{status}:** {lines[0] if lines else ''}"
    if len(lines) > 1:
        rendered += "\n\n" + "\n".join(f"- {line.lstrip('- ')}" for line in lines[1:])
    return {"status": status, "error": message, "type": kind, "rendered": rendered + "\n"}


# --------------------------------------------------------------------------
# Rendering. Plain markdown: the harness shows it verbatim.
# --------------------------------------------------------------------------


def render_rewrite(payload: dict, quiet: bool, *, nothing_to_do: bool = False) -> str:
    applied = bool(payload.get("applied"))
    lines = [f"**selection:** {_cell(str(payload.get('selection', '')))}", ""]
    if not quiet:
        lines.extend(_commit_tables(payload))
        lines.extend(_task_section(payload.get("tasks")))
    lines.append(_summary_line(payload, applied, nothing_to_do))
    if applied and not payload.get("issues"):
        lines.append(f"**backup:** `{payload.get('backup_ref')}` (restore with action='undo')")
        lines.append(f"**journal:** `{payload.get('journal')}`")
    for issue in payload.get("issues") or ():
        lines.append(f"- self-check failed for `{issue['sha'][:12]}`: {_cell(issue['problem'])}")
    next_line = _next_line(payload, applied, nothing_to_do)
    if next_line:
        lines.append(next_line)
    if quiet:
        lines.extend(_task_counts_line(payload.get("tasks")))
    lines.extend(f"- warning: {_cell(tool_wording(warning))}" for warning in payload.get("warnings") or ())
    if payload.get("asoode_note"):
        lines.append(f"**asoode:** {payload['asoode_note']}")
    return "\n".join(lines).rstrip() + "\n"


def _commit_tables(payload: dict) -> list[str]:
    rewritten = payload.get("rewritten") or []
    lines = [f"**re-dated ({len(rewritten)})**", ""]
    lines.extend(_table(
        ("#", "old sha", "old author date", "new sha", "new date"),
        [
            (str(row["index"]), f"`{row['old_sha'][:12]}`", _date(row["old_author_date"]),
             f"`{row['new_sha'][:12]}`", _date(row["new_date"]))
            for row in rewritten
        ],
    ))
    recreated = payload.get("recreated") or []
    if recreated:
        lines.append(
            f"**re-created unchanged ({len(recreated)}; new ids because a parent changed)**"
        )
        lines.append("")
        lines.extend(_table(
            ("#", "old sha", "author date", "new sha", "author date"),
            [
                (str(row["index"]), f"`{row['old_sha'][:12]}`", _date(row["author_date"]),
                 f"`{row['new_sha'][:12]}`", _date(row["author_date"]))
                for row in recreated
            ],
        ))
    return lines


def _task_section(tasks: dict | None) -> list[str]:
    if tasks is None:
        return []
    if "error" in tasks:
        return [f"**tasks:** {_cell(tasks['error'])}", ""]
    if "skipped" in tasks:
        return [f"**tasks:** {_cell(tasks['skipped'])}", ""]
    rows = tasks.get("tasks") or []
    counts = tasks.get("counts") or {}
    lines = [f"**tasks shifted ({len(rows)})**", ""]
    if not rows:
        return [*lines, "No task was created in this period.", ""]
    lines.extend(_table(
        ("id", "title", "old created", "new created", "comments", "attachments",
         "time entries"),
        [
            (f"`{row['id'][:8]}`", _cell(row["title"]), _date(row["old_created_at"]),
             _date(row["new_created_at"]), str(row["comments"]), str(row["attachments"]),
             str(row["time_entries"]))
            for row in rows
        ],
    ))
    skipped = counts.get("running_time_entries_skipped", 0)
    if skipped:
        lines.append(f"{skipped} running clock(s) were left alone: moving a running "
                     "clock's start would change its tracked time.")
        lines.append("")
    return lines


def _task_counts_line(tasks: dict | None) -> list[str]:
    if not tasks or "counts" not in tasks:
        return []
    counts = tasks["counts"]
    return [
        f"**tasks:** {counts['tasks']} shifted; {counts['comments']} comment(s), "
        f"{counts['attachments']} attachment(s), {counts['time_entries']} time entr(y/ies) moved"
    ]


def _summary_line(payload: dict, applied: bool, nothing_to_do: bool) -> str:
    if nothing_to_do:
        return ("**nothing to do:** the selected commits are already dated exactly as "
                "requested; nothing was written.")
    counts = _counts(payload)
    if applied:
        if payload.get("issues"):
            return ("**the branch was moved but the result did not verify.** Run "
                    "action='undo' to restore the original tip before doing anything else.")
        return (f"**applied:** {counts} on {payload.get('branch')}, rewritten and verified "
                "(trees, messages, headers, identities, parents and dates).")
    window = payload.get("window") or {}
    return (f"**plan:** {counts} on {payload.get('branch')}, {_date(window.get('start'))} .. "
            f"{_date(window.get('end'))} ({payload.get('timezone')}); nothing was written.")


def _next_line(payload: dict, applied: bool, nothing_to_do: bool) -> str:
    if nothing_to_do:
        return ""
    if applied:
        if payload.get("issues"):
            return ""
        return f"**next:** `{payload.get('next_command')}` (redate never pushes)"
    return "**next:** run action='apply' with the same options to rewrite these dates."


def _counts(payload: dict) -> str:
    count = payload.get("count", 0)
    recreated = payload.get("recreated_count", 0)
    if recreated:
        return (f"{count} re-dated + {recreated} re-created unchanged "
                "(same content and dates, new ids because a parent changed)")
    return f"{count} commit(s)"


def render_undo(payload: dict) -> str:
    branch = payload.get("branch")
    if payload.get("nothing_to_undo"):
        lines = [f"**undo:** nothing to undo for {branch}; the journal stack is empty."]
    elif payload.get("already_undone"):
        lines = [f"**undo:** {branch} was already at `{str(payload.get('restored_tip'))[:12]}`; "
                 "the interrupted record was cleaned up."]
    else:
        lines = [f"**undo:** {branch} restored to `{str(payload.get('restored_tip'))[:12]}` "
                 f"(was `{str(payload.get('previous_tip'))[:12]}`)."]
        if payload.get("journal_archive"):
            lines.append(f"journal archived to `{payload['journal_archive']}`")
        if payload.get("backup_ref"):
            lines.append(f"backup ref `{payload['backup_ref']}` still points at the previous tip")
    tasks = payload.get("tasks")
    if tasks:
        lines.extend(_restore_lines(tasks))
    return "\n".join(lines) + "\n"


def _restore_lines(tasks: dict) -> list[str]:
    if tasks.get("note"):
        return [f"**tasks:** {_cell(tasks['note'])}"]
    lines = [
        f"**tasks:** restored {tasks['restored_rows']} row(s); "
        f"{tasks['already_original_rows']} already had their original dates."
    ]
    changed = tasks.get("changed_since") or []
    if changed:
        lines.append(f"{len(changed)} row(s) changed after the redate and were left as they are:")
        lines.append("")
        lines.extend(_table(("row id",), [(f"`{key}`",) for key in changed]))
    return lines


def render_verify(payload: dict) -> str:
    if payload.get("verified"):
        return ("**verify: OK** - every rewritten commit matches its original in tree, parents, "
                "headers, identities and message bytes, and has the recorded date.\n")
    issues = payload.get("issues") or []
    lines = [f"**verify: {len(issues)} mismatch(es)**", ""]
    lines.extend(_table(
        ("sha", "problem"),
        [(f"`{issue['sha'][:12]}`", _cell(issue["problem"])) for issue in issues],
    ))
    return "\n".join(lines).rstrip() + "\n"


def render_forget(payload: dict) -> str:
    label = payload.get("label")
    if payload.get("nothing_to_do"):
        return f"**forget:** nothing to forget for {label}.\n"
    task_files = payload.get("task_undo_files") or []
    if payload.get("dry_run"):
        refs = payload.get("backup_refs") or []
        lines = [
            f"**forget (dry run):** would remove {len(refs)} backup ref(s), "
            f"{len(payload.get('journal_files') or [])} journal file(s) and "
            f"{len(task_files)} task undo file(s) for {label}; nothing was deleted.",
            "",
        ]
        lines.extend(_ref_table(refs))
        unsafe = payload.get("unsafe_backup_refs") or []
        if unsafe and not payload.get("force"):
            lines.append(
                f"**unsafe without force:** {len(unsafe)} backup ref(s) whose rewritten commits "
                "are not on the remote yet, so they are the only record of the original "
                "history. A real run without force refuses; push first, or pass force=true "
                "to accept the loss."
            )
        return "\n".join(lines).rstrip() + "\n"
    deleted = payload.get("deleted_backup_refs") or []
    lines = [
        f"**forget:** removed {len(deleted)} backup ref(s), "
        f"{len(payload.get('deleted_journal_files') or [])} journal file(s) and "
        f"{len(task_files)} task undo file(s) for {label}.",
        "undo is no longer possible for those commits: the pre-rewrite history is not kept "
        "by redate any more.",
    ]
    skipped = payload.get("skipped_backup_refs") or []
    if skipped:
        lines.append(
            f"left {len(skipped)} backup ref(s) in place because their rewritten commits are "
            "not on a remote yet. Push those branches, or pass force=true to remove them anyway."
        )
        lines.append("")
        lines.extend(_ref_table(skipped))
    elif payload.get("remaining_backup_refs"):
        lines.append(
            f"note: {len(payload['remaining_backup_refs'])} backup ref(s) still belong to other "
            "branches; pass all_branches=true to remove them too."
        )
    if payload.get("force") and payload.get("unsafe_backup_refs"):
        lines.append(
            f"- warning: force was used while {len(payload['unsafe_backup_refs'])} backup "
            "ref(s) protected history that is not on any remote"
        )
    return "\n".join(lines).rstrip() + "\n"


def _ref_table(refs: Sequence[dict]) -> list[str]:
    if not refs:
        return []
    return _table(
        ("backup ref", "sha"),
        [(f"`{ref['ref']}`", f"`{ref['sha'][:12]}`") for ref in refs],
    )


def _table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    """A markdown table; past TABLE_ROW_LIMIT rows the middle becomes `...`."""
    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join("---" for _ in header) + "|",
    ]
    shown: Sequence[Sequence[str]] = rows
    elided = 0
    if len(rows) > TABLE_ROW_LIMIT:
        elided = len(rows) - 2 * TABLE_EDGE_ROWS
        shown = (*rows[:TABLE_EDGE_ROWS], ("...",) * len(header), *rows[-TABLE_EDGE_ROWS:])
    lines.extend("| " + " | ".join(row) + " |" for row in shown)
    if elided:
        lines.append("")
        lines.append(f"({elided} rows elided; the payload lists every one.)")
    lines.append("")
    return lines


def _date(value: str | None) -> str:
    if not value:
        return ""
    return datetime.fromisoformat(value).strftime(DATE_FORMAT)


def _cell(text: str) -> str:
    """Text safe inside a markdown table cell or a single line."""
    return " ".join(str(text).split()).replace("|", "\\|")
