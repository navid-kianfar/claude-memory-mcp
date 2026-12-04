"""Command line interface for ``redate``.

Exit codes are stable so the tool can be scripted:

* ``0`` - success
* ``1`` - a failure: bad arguments, an impossible schedule, a self-check that did not pass
* ``2`` - refused on purpose by a safety check (dirty tree, detached HEAD, shallow clone,
  a bound outside the unpushed commits, a branch that moved under us)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from datetime import datetime, tzinfo
from zoneinfo import ZoneInfo

from . import __version__, engine, forget, git, schedule

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_REFUSED = 2
TOOL = "redate"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S%z"
DEFAULT_REF = "HEAD"
DEFAULT_WORKDAYS = "mon,tue,wed,thu,fri"
DEFAULT_HOURS = "09:30-18:30"
DEFAULT_MIN_GAP = "4m"
DEFAULT_JITTER = "7m"


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the console script and ``python -m redate``."""

    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except engine.SafetyError as error:
        _report(f"refused: {error}")
        return EXIT_REFUSED
    except engine.RedateError as error:
        _report(f"error: {error}")
        return EXIT_ERROR
    except (git.GitError, schedule.ScheduleError) as error:
        _report(f"error: {error}")
        return EXIT_ERROR


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=TOOL,
        description=(
            "Rewrite only the author and committer dates of local commits, spreading them "
            "across a business-hours window. Trees, messages, identities and topology are "
            "left byte-identical."
        ),
        epilog=(
            "Typical use: `redate plan --days 7` to look at the table, `redate apply --days 7` "
            "to rewrite and self-verify, then `git push` (redate never pushes). To re-date "
            "only a chunk: `redate apply --from HEAD~120 --to HEAD~70`."
        ),
    )
    parser.add_argument("--version", action="version", version=f"{TOOL} {__version__}")

    subparsers = parser.add_subparsers(
        dest="command", required=True, metavar="{plan,apply,undo,verify,forget}"
    )

    plan = subparsers.add_parser(
        "plan",
        help="show the rewrite that would happen; writes nothing",
        description="Show the scheduled dates for the selected commits. Nothing is written.",
    )
    _add_rewrite_options(plan)

    apply_parser = subparsers.add_parser(
        "apply",
        help="rewrite the dates, then verify the result",
        description="Rewrite the selected commits, back up the old tip, write the journal and "
        "re-read every commit to check it.",
    )
    _add_rewrite_options(apply_parser)

    undo = subparsers.add_parser(
        "undo",
        help="pop the newest recorded rewrite and restore its tip",
        description="Restore the branch tip saved by the newest apply. Repeat to walk back "
        "through earlier passes.",
    )
    undo.add_argument(
        "--ref",
        default=DEFAULT_REF,
        metavar="BRANCH",
        help="branch to restore (default: the current branch)",
    )
    _add_output_options(undo)

    forget_parser = subparsers.add_parser(
        "forget",
        help="delete the local backups and journals after the push",
        description="Remove refs/redate/backups/* and the journal files so a clone or a "
        "`git push --mirror` no longer carries the pre-rewrite commits. Undo stops working.",
    )
    forget_parser.add_argument(
        "--ref",
        default=DEFAULT_REF,
        metavar="BRANCH",
        help="branch whose traces should be removed (default: the current branch)",
    )
    forget_parser.add_argument(
        "--all",
        action="store_true",
        help="remove the traces of every branch, not just the current one",
    )
    forget_parser.add_argument(
        "--force",
        action="store_true",
        help="delete even when a backup's rewritten commits are not on a remote yet "
        "(the backup is then the only record of the original history)",
    )
    forget_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be removed without deleting anything",
    )
    forget_parser.add_argument(
        "--json",
        action="store_true",
        help="print machine-readable JSON instead of the summary",
    )

    verify = subparsers.add_parser(
        "verify",
        help="re-check a recorded rewrite from the journal",
        description="Compare every old/new commit pair in the newest journal record: tree, "
        "parents, headers, identities, message bytes and dates. Exits 1 on any mismatch.",
    )
    verify.add_argument(
        "--ref",
        default=DEFAULT_REF,
        metavar="BRANCH",
        help="branch whose record should be checked (default: the current branch)",
    )
    _add_output_options(verify)
    return parser


def _add_rewrite_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--days",
        type=int,
        default=engine.DEFAULT_DAYS,
        metavar="N",
        help="window length in days, ending at --end (default: %(default)s)",
    )
    parser.add_argument(
        "--start",
        metavar="ISO",
        help="window start as ISO-8601 (default: end minus --days)",
    )
    parser.add_argument(
        "--end",
        metavar="ISO",
        help="window end as ISO-8601 (default: now minus one minute, never in the future)",
    )
    parser.add_argument(
        "--from",
        dest="from_value",
        metavar="VALUE",
        help="first commit to re-date, inclusive: a revision or an ISO-8601 date",
    )
    parser.add_argument(
        "--to",
        dest="to_value",
        metavar="VALUE",
        help="last commit to re-date, inclusive: a revision or an ISO-8601 date",
    )
    parser.add_argument(
        "--range",
        dest="range_spec",
        metavar="A..B",
        help="both bounds at once, either side may be omitted (e.g. HEAD~120..HEAD~70)",
    )
    parser.add_argument(
        "--last",
        type=int,
        metavar="N",
        help="keep only the newest N commits of the unpushed selection",
    )
    parser.add_argument(
        "--skip",
        type=int,
        metavar="N",
        help="drop the newest N unpushed commits before selecting (with --last, "
        "the N under the newest ones)",
    )
    parser.add_argument(
        "--ref",
        default=DEFAULT_REF,
        metavar="BRANCH",
        help="branch to rewrite (default: the current branch)",
    )
    parser.add_argument(
        "--mode",
        choices=schedule.MODES,
        default="even",
        help="even spacing, or proportional to the original spacing (default: %(default)s)",
    )
    parser.add_argument(
        "--workdays",
        default=DEFAULT_WORKDAYS,
        metavar="DAYS",
        help="working days as mon,tue,... or all (default: %(default)s)",
    )
    parser.add_argument(
        "--hours",
        default=DEFAULT_HOURS,
        metavar="HH:MM-HH:MM",
        help="daily working hours (default: %(default)s)",
    )
    parser.add_argument(
        "--any-hours",
        action="store_true",
        help="drop both the working-day and the working-hour constraint",
    )
    parser.add_argument(
        "--min-gap",
        default=DEFAULT_MIN_GAP,
        metavar="DURATION",
        help="minimum gap between two commits, e.g. 4m (default: %(default)s)",
    )
    parser.add_argument(
        "--jitter",
        default=DEFAULT_JITTER,
        metavar="DURATION",
        help="deterministic jitter added to each slot, e.g. 7m (default: %(default)s)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=0,
        metavar="N",
        help="seed for the jitter; the same seed always gives the same dates (default: %(default)s)",
    )
    parser.add_argument(
        "--tz",
        metavar="ZONE",
        help="IANA timezone for the dates (default: the system's local zone)",
    )
    parser.add_argument(
        "--keep-committer",
        action="store_true",
        help="leave committer dates untouched and rewrite only author dates",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="allow a bound naming a commit that is already on a remote "
        "(the branch then needs a force-push)",
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="run even though the working tree has uncommitted changes",
    )
    _add_output_options(parser)


def _add_output_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        help="print machine-readable JSON instead of the table",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="suppress the per-commit table",
    )


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "undo":
        return _run_undo(args, ref=args.ref)
    if args.command == "verify":
        return _run_verify(args, ref=args.ref)
    if args.command == "forget":
        return _run_forget(args)

    request = _request_from_args(args)
    repo = os.getcwd()
    plan = engine.build_plan(repo, request)
    if plan.is_noop:
        return _report_nothing_to_do(plan, args)
    if args.command == "plan":
        return _run_plan(plan, args)

    result = engine.apply_plan(plan)
    issues = engine.verify_plan(plan)
    return _run_apply(result, issues, args)


def _request_from_args(args: argparse.Namespace) -> engine.RewriteRequest:
    timezone_info = _timezone(args.tz)
    workdays, hours = _calendar(args)
    return engine.RewriteRequest(
        ref=args.ref,
        from_value=args.from_value,
        to_value=args.to_value,
        range_spec=args.range_spec,
        last=args.last,
        skip=args.skip,
        days=args.days,
        start=_parse_instant(args.start, timezone_info, "--start"),
        end=_parse_instant(args.end, timezone_info, "--end"),
        tz=timezone_info,
        mode=args.mode,
        workdays=workdays,
        hours=hours,
        min_gap=schedule.parse_duration(args.min_gap),
        jitter=schedule.parse_duration(args.jitter),
        seed=args.seed,
        keep_committer=args.keep_committer,
        force=args.force,
        allow_dirty=args.allow_dirty,
    )


def _calendar(args: argparse.Namespace) -> tuple[frozenset[int], tuple | None]:
    if args.any_hours:
        return schedule.ALL_WORKDAYS, None
    return schedule.parse_workdays(args.workdays), schedule.parse_hours(args.hours)


def _timezone(name: str | None) -> tzinfo:
    if not name:
        return schedule.local_timezone()
    try:
        return ZoneInfo(name)
    except (ValueError, KeyError, OSError) as error:
        raise engine.RedateError(
            f"unknown timezone {name!r}: pass an IANA name such as Europe/Istanbul or UTC"
        ) from error


def _parse_instant(text: str | None, timezone_info: tzinfo, flag: str) -> datetime | None:
    if text is None:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as error:
        raise engine.RedateError(
            f"{flag} must be ISO-8601, e.g. 2026-11-18 or 2026-11-18T17:00:00+03:00; got {text!r}"
        ) from error
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone_info)
    return moment.astimezone(timezone_info)


# --------------------------------------------------------------------------
# plan / apply output.
# --------------------------------------------------------------------------


def _report_nothing_to_do(plan: engine.Plan, args: argparse.Namespace) -> int:
    if args.json:
        payload = _payload(plan, applied=False, issues=(), journal_path=None)
        payload["nothing_to_do"] = True
        print(json.dumps(payload, indent=2))
        return EXIT_OK
    print(f"selection: {plan.selection.description}")
    if not args.quiet:
        _print_plan_tables(plan)
    print(
        "nothing to do: the selected commits are already dated exactly as requested; "
        "nothing was written."
    )
    _print_warnings(plan)
    return EXIT_OK


def _run_plan(plan: engine.Plan, args: argparse.Namespace) -> int:
    payload = _payload(plan, applied=False, issues=(), journal_path=None)
    if args.json:
        print(json.dumps(payload, indent=2))
        return EXIT_OK
    print(f"selection: {plan.selection.description}")
    if not args.quiet:
        _print_plan_tables(plan)
    start = plan.window.start.strftime(DATE_FORMAT)
    end = plan.window.end.strftime(DATE_FORMAT)
    print(
        f"plan: {_counts(plan)} on {plan.branch}, {start} .. {end} "
        f"({plan.tz_label}); nothing was written."
    )
    print("next: re-run the same command as `redate apply` to rewrite these dates.")
    _print_warnings(plan)
    return EXIT_OK


def _run_apply(
    result: engine.ApplyResult,
    issues: Sequence[engine.VerifyIssue],
    args: argparse.Namespace,
) -> int:
    plan = result.plan
    payload = _payload(plan, applied=True, issues=issues, journal_path=result.journal_path)
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"selection: {plan.selection.description}")
        if not args.quiet:
            _print_plan_tables(plan)

    if issues:
        for issue in issues:
            _report(f"self-check failed for {issue.sha[:12]}: {issue.problem}")
        _report(
            "the branch was moved but the result did not verify. Run `redate undo` to restore "
            "the original tip before doing anything else, and report this output."
        )
        return EXIT_ERROR

    if not args.json:
        print(
            f"applied: {_counts(plan)} on {plan.branch}, rewritten and verified "
            f"(trees, messages, headers, identities, parents and dates)."
        )
        print(f"backup: {result.backup_ref}  (restore with `redate undo`)")
        print(f"journal: {result.journal_path}")
        print(f"next: {engine.next_push_command(plan)}")
    _print_warnings(plan)
    return EXIT_OK


def _counts(plan: engine.Plan) -> str:
    if plan.recreated_count:
        return (
            f"{plan.count} re-dated + {plan.recreated_count} re-created unchanged "
            "(same content and dates, new ids because a parent changed)"
        )
    return f"{plan.count} commit(s)"


def _print_plan_tables(plan: engine.Plan) -> None:
    print(f"re-dated ({plan.count}):")
    # The author date is the field that is always rewritten and the one date
    # bounds filter on, so show it rather than an unchanged committer date.
    header = f"{'#':>3}  {'old sha':<12}  {'old author date':<25}  {'new sha':<12}  new date"
    print(header)
    for entry in plan.rewritten:
        old_instant = datetime.fromtimestamp(entry.commit.author.epoch, plan.timezone)
        print(
            f"{entry.index:>3}  {entry.old_sha[:12]:<12}  "
            f"{old_instant.strftime(DATE_FORMAT):<25}  "
            f"{entry.new_sha[:12]:<12}  {entry.new_date.strftime(DATE_FORMAT)}"
        )
    if plan.recreated:
        print("")
        print(f"re-created unchanged ({plan.recreated_count}; new ids because a parent changed):")
        print(f"{'#':>3}  {'old sha':<12}  {'author date':<25}  {'new sha':<12}  author date")
        for entry in plan.recreated:
            author_instant = datetime.fromtimestamp(entry.commit.author.epoch, plan.timezone)
            print(
                f"{entry.index:>3}  {entry.old_sha[:12]:<12}  "
                f"{author_instant.strftime(DATE_FORMAT):<25}  "
                f"{entry.new_sha[:12]:<12}  {author_instant.strftime(DATE_FORMAT)}"
            )


def _print_warnings(plan: engine.Plan) -> None:
    for warning in plan.warnings:
        _report(f"warning: {warning}")


# --------------------------------------------------------------------------
# undo / verify output.
# --------------------------------------------------------------------------


def _run_undo(args: argparse.Namespace, ref: str) -> int:
    result = engine.undo(os.getcwd(), ref=ref)
    payload = {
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
    if args.json:
        print(json.dumps(payload, indent=2))
        return EXIT_OK
    if result.nothing_to_undo:
        print(f"undo: nothing to undo for {result.branch}; the journal stack is empty.")
    elif result.already_undone:
        print(
            f"undo: {result.branch} was already at {result.restored_tip[:12]}; "
            "the interrupted record was cleaned up."
        )
    else:
        print(
            f"undo: {result.branch} restored to {result.restored_tip[:12]} "
            f"(was {result.previous_tip[:12]})."
        )
        if result.journal_archive:
            print(f"journal archived to {result.journal_archive}")
        if result.backup_ref:
            print(f"backup ref {result.backup_ref} still points at the previous tip")
    return EXIT_OK


def _run_forget(args: argparse.Namespace) -> int:
    plan = forget.plan_forget(
        os.getcwd(),
        ref=args.ref,
        all_branches=args.all,
        force=args.force,
        preview=args.dry_run,
    )
    result = None if args.dry_run else forget.forget(plan)
    deleted_refs = result.deleted_backup_refs if result else ()
    deleted_journals = result.deleted_journal_paths if result else ()
    remaining = result.remaining_backup_refs if result else ()

    payload = {
        "tool": TOOL,
        "version": __version__,
        "branch": plan.branch,
        "all": plan.all_branches,
        "dry_run": args.dry_run,
        "force": args.force,
        "backup_refs": [
            {"ref": name, "sha": sha} for name, sha in plan.backup_refs
        ],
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
        "undo_possible": bool(plan.journal_paths) and bool(args.dry_run),
    }
    if args.json:
        print(json.dumps(payload, indent=2))
        return EXIT_OK

    label = plan.label
    count = len(plan.backup_refs)
    journals = len(plan.journal_paths)
    if plan.nothing_to_do:
        print(f"forget: nothing to forget for {label}.")
        return EXIT_OK
    if args.dry_run:
        print(
            f"forget (dry run): would remove {count} backup ref(s) and {journals} journal "
            f"file(s) for {label}; nothing was deleted."
        )
        if plan.unsafe_backup_refs and not args.force:
            names = ", ".join(name for name, _sha in plan.unsafe_backup_refs)
            print(
                f"unsafe without --force: {len(plan.unsafe_backup_refs)} backup ref(s) whose "
                f"rewritten commits are not on the remote yet, so they are the only record of "
                f"the original history: {names}"
            )
            print("A real run without --force refuses; push first, or use --force to accept the loss.")
        return EXIT_OK
    print(
        f"forget: removed {len(deleted_refs)} backup ref(s) and {len(deleted_journals)} "
        f"journal file(s) for {label}."
    )
    print(
        "undo is no longer possible for those commits: the pre-rewrite history is not kept "
        "by redate any more."
    )
    print(
        "note: unreachable objects may stay in .git until `git gc --prune=now`; a clone or "
        "`git push --mirror` from this repository no longer includes them."
    )
    if plan.unattributed_backup_refs:
        names = ", ".join(plan.unattributed_backup_refs)
        print(
            f"note: {len(plan.unattributed_backup_refs)} backup ref(s) had no journal record "
            f"naming them and were treated as this branch's: {names}."
        )
    if plan.skipped_backup_refs:
        names = ", ".join(name for name, _sha in plan.skipped_backup_refs)
        print(
            f"left {len(plan.skipped_backup_refs)} backup ref(s) in place because their "
            f"rewritten commits are not on a remote yet: {names}. Push those branches, or "
            "use --force to remove them anyway."
        )
    elif remaining:
        print(
            f"note: {len(remaining)} backup ref(s) still belong to other branches; "
            "run `redate forget --all` to remove them too."
        )
    if plan.unsafe_backup_refs and args.force:
        _report(
            f"warning: --force was used while {len(plan.unsafe_backup_refs)} backup ref(s) "
            "protected history that is not on any remote"
        )
    return EXIT_OK


def _run_verify(args: argparse.Namespace, ref: str) -> int:
    issues = engine.verify_journal(os.getcwd(), ref=ref)
    payload = {
        "tool": TOOL,
        "version": __version__,
        "verified": not issues,
        "issues": [{"sha": issue.sha, "problem": issue.problem} for issue in issues],
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    elif issues:
        for issue in issues:
            print(f"MISMATCH {issue.sha[:12]}: {issue.problem}")
    else:
        print(
            "verify: OK - every rewritten commit matches its original in tree, parents, "
            "headers, identities and message bytes, and has the recorded date."
        )
    return EXIT_OK if not issues else EXIT_ERROR


def _payload(
    plan: engine.Plan,
    applied: bool,
    issues: Sequence[engine.VerifyIssue],
    journal_path: str | None,
) -> dict[str, object]:
    rewritten = [
        {
            "index": entry.index,
            "old_sha": entry.old_sha,
            "new_sha": entry.new_sha,
            "old_author_date": datetime.fromtimestamp(
                entry.commit.author.epoch, plan.timezone
            ).isoformat(),
            "old_committer_date": datetime.fromtimestamp(
                entry.commit.committer.epoch, plan.timezone
            ).isoformat(),
            "new_date": entry.new_date.isoformat(),
        }
        for entry in plan.rewritten
    ]
    recreated = [
        {
            "index": entry.index,
            "old_sha": entry.old_sha,
            "new_sha": entry.new_sha,
            "author_date": datetime.fromtimestamp(
                entry.commit.author.epoch, plan.timezone
            ).isoformat(),
            "committer_date": datetime.fromtimestamp(
                entry.commit.committer.epoch, plan.timezone
            ).isoformat(),
        }
        for entry in plan.recreated
    ]
    return {
        "tool": TOOL,
        "version": __version__,
        "branch": plan.branch,
        "ref": plan.ref,
        "timezone": plan.tz_label,
        "selection": plan.selection.description,
        "window": {
            "start": plan.window.start.isoformat(),
            "end": plan.window.end.isoformat(),
        },
        "old_tip": plan.old_tip,
        "new_tip": plan.new_tip,
        "count": plan.count,
        "recreated_count": plan.recreated_count,
        "applied": applied,
        "verified": (not issues) if applied else None,
        "backup_ref": plan.backup_ref,
        "journal": journal_path,
        "journal_directory": plan.journal_directory,
        "next_command": engine.next_push_command(plan) if applied else None,
        "warnings": list(plan.warnings),
        "rewritten": rewritten,
        "recreated": recreated,
        "commits": [
            {"kind": engine.REWRITTEN, **record} for record in rewritten
        ]
        + [{"kind": engine.RECREATED, **record} for record in recreated],
        "issues": [{"sha": issue.sha, "problem": issue.problem} for issue in issues],
    }


def _report(message: str) -> None:
    print(f"{TOOL}: {message}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
