"""Selection, rewriting, the undo stack and verification.

The engine is the only module that knows what a commit object is. It reads a
commit with ``git cat-file commit``, rebuilds the header block replacing only
the date field of the ``author``/``committer`` lines (and the parent shas of
rewritten commits), then hands the bytes to ``git hash-object -t commit
-w --stdin``. Trees, identities, message bytes, ``encoding`` and every other
header are carried across untouched.

A rewrite has two classes of commit:

* **re-dated** - the selected chunk. Its author (and committer, unless
  ``--keep-committer``) date becomes the scheduled instant, so its id changes.
* **re-created unchanged** - every descendant of the chunk up to the branch
  tip. Its bytes are copied with only the parent shas remapped: same tree,
  same message, same dates, same identities. Its id still changes, because a
  parent changed.

Commits older than the chunk are left completely untouched.

Safety comes from four things working together:

* the new objects are written *before* the branch moves, so the branch only
  ever points at complete objects;
* the old tip is saved as ``refs/redate/backups/<stamp>`` and the complete
  old->new mapping is journalled *before* the move, into its own unique
  pending file - never over the undo record of the previous run;
* the branch moves with a compare-and-swap ``git update-ref <ref> <new> <old>``,
  so a commit made while redate was running aborts the run instead of being
  silently dropped;
* the whole result is re-read and checked afterwards, and the run refuses to
  report success unless every commit matches.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, time as clock_time, timedelta, timezone, tzinfo

from . import git, journal, schedule, selection
from .errors import RedateError, SafetyError

JOURNAL_VERSION = journal.VERSION
BACKUP_REF_PREFIX = "refs/redate/backups/"
DEFAULT_DAYS = 7
PARENT_GAP = 30 * 60
EARLIEST_END_HORIZON_DAYS = 32
REWRITTEN = "rewritten"
RECREATED = "recreated"

SIGNATURE_HEADERS = (b"gpgsig", b"gpgsig-sha256")
PARENT_HEADER = b"parent"
TREE_HEADER = b"tree"
ZONE_DIGITS = 2


# --------------------------------------------------------------------------
# Commit objects.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DateField:
    """The identity and date of an ``author``/``committer`` header."""

    ident: bytes
    epoch: int
    zone: bytes


@dataclass(frozen=True)
class ParsedCommit:
    sha: str
    tree: str
    parents: tuple[str, ...]
    headers: tuple[tuple[bytes, tuple[bytes, ...]], ...]
    message: bytes
    author: DateField
    committer: DateField
    has_signature: bool


def read_commit(repo: str, sha: str) -> ParsedCommit:
    raw = git.cat_file_commit(repo, sha)
    return parse_commit(sha, raw)


def parse_commit(sha: str, raw: bytes) -> ParsedCommit:
    block, message = _split_raw(sha, raw)
    headers = _parse_headers(block)
    tree = ""
    parents: list[str] = []
    author: DateField | None = None
    committer: DateField | None = None
    has_signature = False
    for name, lines in headers:
        if name == TREE_HEADER:
            tree = _header_value(lines[0]).decode("ascii")
        elif name == PARENT_HEADER:
            parents.append(_header_value(lines[0]).decode("ascii"))
        elif name == b"author":
            author = _parse_date(_header_value(lines[0]))
        elif name == b"committer":
            committer = _parse_date(_header_value(lines[0]))
        elif name in SIGNATURE_HEADERS:
            has_signature = True
    if not tree:
        raise RedateError(f"commit {sha} has no tree header")
    if author is None or committer is None:
        raise RedateError(f"commit {sha} has no author/committer header")
    return ParsedCommit(
        sha=sha,
        tree=tree,
        parents=tuple(parents),
        headers=headers,
        message=message,
        author=author,
        committer=committer,
        has_signature=has_signature,
    )


def _split_raw(sha: str, raw: bytes) -> tuple[bytes, bytes]:
    separator = raw.find(b"\n\n")
    if separator < 0:
        raise RedateError(f"commit {sha} has no header/message separator")
    return raw[:separator], raw[separator + 2 :]


def _parse_headers(block: bytes) -> tuple[tuple[bytes, tuple[bytes, ...]], ...]:
    grouped: list[list[bytes]] = []
    for line in block.split(b"\n"):
        if line.startswith(b" ") and grouped:
            grouped[-1].append(line)
        else:
            grouped.append([line])
    headers: list[tuple[bytes, tuple[bytes, ...]]] = []
    for lines in grouped:
        name = lines[0].split(b" ", 1)[0]
        headers.append((name, tuple(lines)))
    return tuple(headers)


def _header_value(line: bytes) -> bytes:
    _, _, value = line.partition(b" ")
    return value


def _parse_date(value: bytes) -> DateField:
    parts = value.rsplit(b" ", 2)
    if len(parts) != 3:
        raise RedateError(f"cannot parse a date from {value!r}")
    ident, epoch, zone = parts
    try:
        seconds = int(epoch)
    except ValueError as error:
        raise RedateError(f"cannot parse a timestamp from {value!r}") from error
    return DateField(ident=ident, epoch=seconds, zone=zone)


def render_commit(
    commit: ParsedCommit,
    mapping: dict[str, str],
    *,
    author: DateField | None = None,
    committer: DateField | None = None,
) -> bytes:
    """Rebuild a commit object, changing only what the caller names.

    ``author``/``committer`` are the dates to write; ``None`` keeps the
    original header line verbatim. Parents are always remapped through
    ``mapping``, which is what re-creates the descendants of a chunk.
    """

    lines: list[bytes] = []
    for name, header_lines in commit.headers:
        if name in SIGNATURE_HEADERS:
            continue
        if name == PARENT_HEADER:
            parent = _header_value(header_lines[0]).decode("ascii")
            rewritten = mapping.get(parent, parent)
            lines.append(PARENT_HEADER + b" " + rewritten.encode("ascii"))
            continue
        if name == b"author":
            if author is None:
                lines.extend(header_lines)
            else:
                lines.append(_format_date(b"author", author))
            continue
        if name == b"committer":
            if committer is None:
                lines.extend(header_lines)
            else:
                lines.append(_format_date(b"committer", committer))
            continue
        lines.extend(header_lines)
    return b"\n".join(lines) + b"\n\n" + commit.message


def _format_date(name: bytes, date: DateField) -> bytes:
    seconds = str(date.epoch).encode("ascii")
    return name + b" " + date.ident + b" " + seconds + b" " + date.zone


def _date_with(original: DateField, epoch: int, zone: bytes) -> DateField:
    return DateField(ident=original.ident, epoch=epoch, zone=zone)


def zone_bytes(instant: datetime) -> bytes:
    offset = instant.utcoffset()
    total = int(offset.total_seconds()) if offset is not None else 0
    sign = b"+" if total >= 0 else b"-"
    total = abs(total)
    hours, remainder = divmod(total, 3600)
    minutes = remainder // 60
    return sign + f"{hours:0{ZONE_DIGITS}d}{minutes:02d}".encode("ascii")


def commit_sha(body: bytes, algorithm: str = "sha1") -> str:
    """The object id git will give these exact bytes.

    Computing it here is what lets ``plan`` show real new shas without writing
    a single object into the repository. The algorithm is the repository's own
    (``git rev-parse --show-object-format``), so a sha256 repository works too.
    """

    header = f"commit {len(body)}\0".encode("ascii")
    digest = hashlib.new(algorithm, usedforsecurity=False)
    digest.update(header)
    digest.update(body)
    return digest.hexdigest()


# --------------------------------------------------------------------------
# The request and the plan.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RewriteRequest:
    """Everything the CLI can ask for, as one immutable value."""

    ref: str = "HEAD"
    from_value: str | None = None
    to_value: str | None = None
    range_spec: str | None = None
    last: int | None = None
    skip: int | None = None
    days: int = DEFAULT_DAYS
    start: datetime | None = None
    end: datetime | None = None
    tz: tzinfo = timezone.utc
    mode: str = "even"
    workdays: frozenset[int] = schedule.DEFAULT_WORKDAYS
    hours: tuple[clock_time, clock_time] | None = schedule.DEFAULT_HOURS
    min_gap: int = schedule.DEFAULT_MIN_GAP
    jitter: int = schedule.DEFAULT_JITTER
    seed: int = 0
    keep_committer: bool = False
    force: bool = False
    allow_dirty: bool = False
    now: datetime | None = None


@dataclass(frozen=True)
class PlanEntry:
    index: int
    kind: str
    commit: ParsedCommit
    new_sha: str
    new_epoch: int
    new_date: datetime
    body: bytes
    keep_committer: bool = False
    new_zone: bytes | None = None

    @property
    def old_sha(self) -> str:
        return self.commit.sha


@dataclass(frozen=True)
class Plan:
    repo: str
    worktree: str
    ref: str
    branch: str
    old_tip: str
    new_tip: str
    rewritten: tuple[PlanEntry, ...]
    recreated: tuple[PlanEntry, ...]
    changed: tuple[PlanEntry, ...]
    selection: selection.Selection
    window: schedule.Window
    timezone: tzinfo
    tz_label: str
    request: RewriteRequest
    backup_ref: str
    journal_directory: str
    git_directory: str
    created_at: str
    warnings: tuple[str, ...]
    force_push_required: bool
    signature_commits: tuple[str, ...] = field(default_factory=tuple)

    @property
    def count(self) -> int:
        """How many commits were re-dated."""

        return len(self.rewritten)

    @property
    def recreated_count(self) -> int:
        return len(self.recreated)

    @property
    def entries(self) -> tuple[PlanEntry, ...]:
        """The re-dated commits, oldest first (kept as the primary list)."""

        return self.rewritten

    @property
    def mapping(self) -> dict[str, str]:
        return {entry.old_sha: entry.new_sha for entry in self.changed}

    @property
    def is_noop(self) -> bool:
        """True when the scheduled dates are exactly the dates already there."""

        return self.new_tip == self.old_tip


@dataclass(frozen=True)
class ApplyResult:
    plan: Plan
    journal_path: str
    backup_ref: str

    @property
    def new_tip(self) -> str:
        return self.plan.new_tip


@dataclass(frozen=True)
class VerifyIssue:
    sha: str
    problem: str


@dataclass(frozen=True)
class UndoResult:
    branch: str
    ref: str
    restored_tip: str
    previous_tip: str
    already_undone: bool
    journal_archive: str | None = None
    backup_ref: str | None = None
    nothing_to_undo: bool = False


# --------------------------------------------------------------------------
# Planning.
# --------------------------------------------------------------------------


def build_plan(repo: str, request: RewriteRequest) -> Plan:
    """Read the repository and compute the rewrite without writing anything."""

    root = require_repository(repo)
    if git.is_shallow(root):
        raise SafetyError(
            "this is a shallow clone: its history is incomplete, so rewriting it would "
            "produce commits with missing parents. Run `git fetch --unshallow` first."
        )
    if not request.allow_dirty:
        dirty = git.status_porcelain(root)
        if dirty:
            preview = dirty.decode("utf-8", "replace").strip().splitlines()[:5]
            listing = "\n  ".join(preview)
            raise SafetyError(
                "the working tree has uncommitted changes; commit or stash them first, "
                f"or pass --allow-dirty:\n  {listing}"
            )

    ref, branch, old_tip = resolve_ref(root, request.ref)
    chosen = selection.select(
        root,
        old_tip,
        branch,
        selection.SelectionOptions(
            from_value=request.from_value,
            to_value=request.to_value,
            range_spec=request.range_spec,
            last=request.last,
            skip=request.skip,
            tz=request.tz,
            force=request.force,
        ),
    )
    warnings, force_push_required = _check_pushed(root, chosen)
    warnings = (
        *warnings,
        *_tracking_warnings(root, branch),
        *_mirror_warnings(root),
    )

    window = _resolve_window(request)
    tz = request.tz
    tz_label = schedule.zone_label(tz)
    config = schedule.ScheduleConfig(
        mode=request.mode,
        workdays=request.workdays,
        hours=request.hours,
        min_gap=request.min_gap,
        jitter=request.jitter,
        seed=request.seed,
    )

    selected_set = frozenset(chosen.shas)
    cache: dict[str, ParsedCommit] = {}

    def commit_for(sha: str) -> ParsedCommit:
        commit = cache.get(sha)
        if commit is None:
            commit = read_commit(root, sha)
            cache[sha] = commit
        return commit

    originals = tuple(commit_for(sha).committer.epoch for sha in chosen.shas)
    placements = schedule.plan_schedule(originals, window, tz, config)
    window, placements, shift_warning = _respect_untouched_parents(
        chosen, selected_set, commit_for, originals, config, window, placements, tz
    )
    if shift_warning:
        warnings = (*warnings, shift_warning)

    placement_by_sha = dict(zip(chosen.shas, placements, strict=True))
    algorithm = git.object_format(root)

    mapping: dict[str, str] = {}
    rewritten: list[PlanEntry] = []
    recreated: list[PlanEntry] = []
    changed: list[PlanEntry] = []
    signature_commits: list[str] = []
    for node in chosen.graph:
        entry: PlanEntry | None = None
        if node.sha in selected_set:
            commit = commit_for(node.sha)
            placement = placement_by_sha[node.sha]
            zone = zone_bytes(placement.instant)
            author = _date_with(commit.author, placement.epoch, zone)
            committer = (
                None
                if request.keep_committer
                else _date_with(commit.committer, placement.epoch, zone)
            )
            body = render_commit(commit, mapping, author=author, committer=committer)
            new_sha = commit_sha(body, algorithm)
            entry = PlanEntry(
                index=len(rewritten) + 1,
                kind=REWRITTEN,
                commit=commit,
                new_sha=new_sha,
                new_epoch=placement.epoch,
                new_date=placement.instant,
                body=body,
                keep_committer=request.keep_committer,
                new_zone=zone,
            )
        elif any(mapping.get(parent, parent) != parent for parent in node.parents):
            commit = commit_for(node.sha)
            body = render_commit(commit, mapping)
            new_sha = commit_sha(body, algorithm)
            author_date = datetime.fromtimestamp(commit.author.epoch, tz)
            entry = PlanEntry(
                index=len(recreated) + 1,
                kind=RECREATED,
                commit=commit,
                new_sha=new_sha,
                new_epoch=commit.author.epoch,
                new_date=author_date,
                body=body,
                keep_committer=True,
                new_zone=commit.author.zone,
            )
        if entry is None:
            continue
        mapping[node.sha] = entry.new_sha
        if entry.commit.has_signature:
            signature_commits.append(entry.old_sha)
        if entry.kind == REWRITTEN:
            rewritten.append(entry)
        else:
            recreated.append(entry)
        changed.append(entry)

    new_tip = mapping.get(old_tip, old_tip)

    if signature_commits:
        names = ", ".join(sha[:12] for sha in signature_commits)
        warnings = (
            *warnings,
            f"dropped the GPG signature of {len(signature_commits)} commit(s): {names} "
            "(a signature cannot survive a date or parent change; the rewritten commits are "
            "unsigned)",
        )

    return Plan(
        repo=root,
        worktree=git.toplevel(root),
        ref=ref,
        branch=branch,
        old_tip=old_tip,
        new_tip=new_tip,
        rewritten=tuple(rewritten),
        recreated=tuple(recreated),
        changed=tuple(changed),
        selection=chosen,
        window=window,
        timezone=tz,
        tz_label=tz_label,
        request=request,
        backup_ref=f"{BACKUP_REF_PREFIX}{_backup_stamp()}",
        journal_directory=journal.directory(root),
        git_directory=git.git_dir(root),
        created_at=datetime.now(timezone.utc).isoformat(),
        warnings=tuple(warnings),
        force_push_required=force_push_required,
        signature_commits=tuple(signature_commits),
    )


def _respect_untouched_parents(
    chosen: selection.Selection,
    selected_set: frozenset[str],
    commit_for: Callable[[str], ParsedCommit],
    originals: tuple[int, ...],
    config: schedule.ScheduleConfig,
    window: schedule.Window,
    placements: tuple[schedule.Placement, ...],
    tz: tzinfo,
) -> tuple[schedule.Window, tuple[schedule.Placement, ...], str | None]:
    """Never date a re-dated commit before a parent that stays untouched.

    A child older than its parent reads as broken history in `git log`. The
    newest original date of any boundary parent becomes the floor for the whole
    chunk, so the first scheduled commit is at least ``PARENT_GAP`` after it.
    The rule is the same for a chunk in the middle of the branch: the chunk
    must not start before its unchanged boundary parent.
    """

    newest_parent: tuple[str, int] | None = None
    for node in chosen.graph:
        if node.sha not in selected_set:
            continue
        for parent in node.parents:
            if parent in selected_set:
                continue
            commit = commit_for(parent)
            epoch = max(commit.author.epoch, commit.committer.epoch)
            if newest_parent is None or epoch > newest_parent[1]:
                newest_parent = (parent, epoch)
    if newest_parent is None or placements[0].epoch > newest_parent[1]:
        return window, placements, None

    parent_sha, parent_epoch = newest_parent
    parent_date = datetime.fromtimestamp(parent_epoch, tz)
    new_start = max(window.start, datetime.fromtimestamp(parent_epoch + PARENT_GAP, tz))
    shifted = schedule.Window(start=new_start, end=window.end)
    min_gap = max(1, config.min_gap)
    needed = (len(originals) - 1) * min_gap
    earliest = _earliest_fitting_end(new_start, tz, config, needed)

    try:
        segments = schedule.build_segments(shifted, tz, config.workdays, config.hours)
    except schedule.ScheduleError:
        segments = ()
    if not segments:
        # The floor pushed the start past the last open slot before --end.
        # --days only moves the start earlier, so it cannot help here.
        raise schedule.ScheduleError(
            f"the untouched parent {parent_sha[:12]} is dated {parent_date.isoformat()}, so the "
            f"window start was pushed to {new_start.isoformat()} - and every instant from there "
            f"to the window end {window.end.isoformat()} is closed by --workdays/--hours"
            + (
                f". The earliest end that fits: --end "
                f"{earliest.strftime('%Y-%m-%dT%H:%M%z')} "
                f"({_capacity_phrase(len(originals), needed)})"
                if earliest is not None
                else ""
            )
            + ". Use a later --end or --any-hours."
        )
    available = sum(segment.length for segment in segments)
    if len(originals) > 1 and available - 1 < needed:
        raise schedule.ScheduleError(
            f"not enough working time after the untouched parent {parent_sha[:12]} dated "
            f"{parent_date.isoformat()}: {len(originals)} commit(s) need {_minutes(needed)} of "
            f"working time but only {_minutes(available)} is open between "
            f"{new_start.isoformat()} and {window.end.isoformat()}"
            + (
                f". The earliest end that fits: --end "
                f"{earliest.strftime('%Y-%m-%dT%H:%M%z')}"
                if earliest is not None
                else ""
            )
            + ". Use a later --end, a lower --min-gap, or --any-hours."
        )
    new_placements = schedule.plan_schedule(originals, shifted, tz, config)
    if new_placements[0].epoch <= parent_epoch:
        raise schedule.ScheduleError(
            "internal scheduling error: the shifted window still dates a commit before its parent"
        )
    warning = (
        f"window start shifted to {new_start.isoformat()} (the untouched parent "
        f"{parent_sha[:12]} is dated {parent_date.isoformat()})"
    )
    return shifted, new_placements, warning


def _earliest_fitting_end(
    start: datetime, tz: tzinfo, config: schedule.ScheduleConfig, needed: int
) -> datetime | None:
    """The earliest ``--end`` that would hold the commits after ``start``.

    Scans forward over the business-time line (up to a month) and returns the
    end of the first segment by which the required working time exists, so the
    error can print a `--end` that actually fits instead of advice that cannot.
    """

    horizon = schedule.Window(
        start=start, end=start + timedelta(days=EARLIEST_END_HORIZON_DAYS)
    )
    try:
        segments = schedule.build_segments(horizon, tz, config.workdays, config.hours)
    except schedule.ScheduleError:
        return None
    total = 0
    for segment in segments:
        if total + segment.length >= needed + 1:
            offset = max(0, needed + 1 - total)
            instant = datetime.fromtimestamp(segment.start + offset, tz)
            # Round up to a whole minute so the printed `--end` is
            # copy-pasteable and cannot shave the last second off the fit.
            rounded = instant.replace(second=0, microsecond=0)
            if instant != rounded:
                rounded += timedelta(minutes=1)
            return rounded
        total += segment.length
    return None


def _capacity_phrase(count: int, needed: int) -> str:
    if count == 1:
        return "1 commit needs a single open instant"
    return f"{count} commit(s) need {_minutes(needed)} of working time"


def _minutes(seconds: int) -> str:
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds / 60:.1f}m"


def _resolve_window(request: RewriteRequest) -> schedule.Window:
    tz = request.tz
    now = request.now.astimezone(tz) if request.now else datetime.now(tz)
    if request.end is not None:
        end = _as_aware(request.end, tz)
    else:
        # Never schedule a commit in the future: the window closes a minute ago.
        end = now - timedelta(minutes=1)
        if end > now:
            end = now
    if request.start is not None:
        start = _as_aware(request.start, tz)
    else:
        if request.days < 1:
            raise RedateError("--days must be at least 1")
        start = end - timedelta(days=request.days)
    if end <= start:
        raise RedateError(
            f"the window must end after it starts (start={start.isoformat()}, "
            f"end={end.isoformat()})"
        )
    return schedule.Window(start=start, end=end)


def _as_aware(moment: datetime, tz: tzinfo) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=tz)
    return moment.astimezone(tz)


def _check_pushed(
    repo: str, chosen: selection.Selection
) -> tuple[tuple[str, ...], bool]:
    pushed = tuple(sha for sha in chosen.shas if sha in chosen.remote_shas)
    if not pushed:
        return ((), False)
    branches = git.refs_containing(repo, pushed[0])
    where = ", ".join(branches) if branches else "a remote-tracking ref"
    detail = (
        f"{len(pushed)} of the selected commits are already on a remote ({where}), "
        f"starting with {pushed[0][:12]}"
    )
    return (
        (f"{detail}: the branch will have to be force-pushed (git push --force-with-lease)",),
        True,
    )


def _tracking_warnings(repo: str, branch: str) -> tuple[str, ...]:
    """Warn when the already-pushed check cannot be trusted.

    The check only knows the local remote-tracking refs. A branch that is
    configured against a remote but has no tracking ref locally may have
    pushed commits that look local, so say so loudly instead of guessing.
    """

    remotes = git.remotes(repo)
    if not remotes:
        return ()
    remote = git.branch_remote(repo, branch) or (remotes[0] if len(remotes) == 1 else None)
    if remote is None:
        return ()
    tracking = f"refs/remotes/{remote}/{branch}"
    if git.ref_exists(repo, tracking):
        return ()
    return (
        f"the branch tracks remote {remote!r} but {tracking} does not exist locally, so the "
        f"already-pushed check may be stale. Run `git fetch {remote}` before rewriting.",
    )


def _mirror_warnings(repo: str) -> tuple[str, ...]:
    """Warn when a mirror push would publish the backup refs to the remote."""

    warnings: list[str] = []
    for remote in git.remotes(repo):
        value = git.config_get(repo, f"remote.{remote}.mirror")
        if value is None or value.strip().lower() not in ("true", "1", "yes", "on"):
            continue
        warnings.append(
            f"remote {remote!r} has remote.{remote}.mirror=true, so `git push --mirror` would "
            "publish refs/redate/* (the pre-rewrite backups). Run `redate forget` after pushing "
            "if you do not want that."
        )
    return tuple(warnings)


def require_repository(repo: str) -> str:
    root = os.path.abspath(repo)
    if not os.path.isdir(root):
        raise SafetyError(f"no such directory: {root}")
    if not git.is_inside_work_tree(root):
        raise SafetyError(f"not a git working tree: {root} (bare repositories are not supported)")
    return root


def resolve_ref(repo: str, requested: str) -> tuple[str, str, str]:
    if requested in ("", "HEAD"):
        branch = git.current_branch(repo)
        if branch is None:
            raise SafetyError(
                "HEAD is detached; check out the branch whose commits you want to rewrite "
                "(or pass --ref <branch>)"
            )
        ref = f"refs/heads/{branch}"
    else:
        full_name = git.symbolic_full_name(repo, requested)
        if full_name is None:
            raise SafetyError(f"unknown ref: {requested!r}")
        if not full_name.startswith("refs/heads/"):
            raise SafetyError(
                f"{requested!r} is {full_name}, not a local branch: redate only moves a local branch"
            )
        ref = full_name
        branch = full_name[len("refs/heads/") :]
    tip = git.rev_parse(repo, ref)
    if tip is None:
        raise SafetyError(f"the branch {branch!r} has no commits yet")
    return ref, branch, tip


def _backup_stamp() -> str:
    # Microseconds as well as seconds: two applies in the same second (a
    # scripted `apply chunk1; apply chunk2`) must not collide on one backup
    # ref, which would silently overwrite the first pass's safety copy.
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{stamp}-{os.getpid()}"


# --------------------------------------------------------------------------
# Applying.
# --------------------------------------------------------------------------


def apply_plan(plan: Plan) -> ApplyResult:
    """Journal the intent, back up, write the objects, move the branch, promote."""

    if plan.is_noop:
        raise RedateError(
            "nothing to do: the selected commits are already dated exactly as requested"
        )

    payload = _journal_payload(plan, state="pending")
    pending_path = journal.write_pending(plan.repo, payload)

    git.create_ref(plan.repo, plan.backup_ref, plan.old_tip)

    for entry in plan.changed:
        written = git.hash_object_commit(plan.repo, entry.body)
        if written != entry.new_sha:
            raise RedateError(
                f"git stored commit {entry.old_sha[:12]} as {written}, but the plan "
                f"predicted {entry.new_sha}; aborting before the branch moves"
            )

    try:
        git.update_ref(
            plan.repo,
            plan.ref,
            plan.new_tip,
            plan.old_tip,
            message="redate: rewrite commit dates",
        )
    except git.GitError as error:
        raise SafetyError(
            f"the branch {plan.branch!r} moved while redate was working, so the rewrite was "
            f"abandoned rather than overwriting the new commits. Nothing was lost; the new "
            f"commit objects are unreachable, and the undo stack is untouched. ({error})"
        ) from error

    applied_path = journal.promote(plan.repo, pending_path, payload)
    return ApplyResult(plan=plan, journal_path=applied_path, backup_ref=plan.backup_ref)


# --------------------------------------------------------------------------
# Verification.
# --------------------------------------------------------------------------


def verify_plan(plan: Plan) -> tuple[VerifyIssue, ...]:
    """Re-read every rewritten commit and check it against the plan."""

    return _verify_entries(plan.repo, plan.changed, plan.mapping, plan.old_tip, plan.new_tip)


def _verify_entries(
    repo: str,
    entries: Sequence[PlanEntry],
    mapping: dict[str, str],
    old_tip: str,
    new_tip: str,
) -> tuple[VerifyIssue, ...]:
    issues: list[VerifyIssue] = []
    for entry in entries:
        try:
            new_commit = read_commit(repo, entry.new_sha)
        except (git.GitError, RedateError) as error:
            issues.append(
                VerifyIssue(entry.old_sha, f"cannot read rewritten commit {entry.new_sha}: {error}")
            )
            continue
        issues.extend(_compare(entry, new_commit, mapping))
    if old_tip != new_tip and not git.diff_is_empty(repo, old_tip, new_tip):
        issues.append(
            VerifyIssue(
                new_tip,
                f"`git diff {old_tip[:12]} {new_tip[:12]}` is not empty: the tree content "
                "changed between the old and new tip",
            )
        )
    return tuple(issues)


def _compare(entry: PlanEntry, new: ParsedCommit, mapping: dict[str, str]) -> list[VerifyIssue]:
    old = entry.commit
    issues: list[VerifyIssue] = []
    if old.tree != new.tree:
        issues.append(VerifyIssue(old.sha, f"tree changed: {old.tree} -> {new.tree}"))
    if len(old.parents) != len(new.parents):
        issues.append(
            VerifyIssue(
                old.sha,
                f"parent count changed: {len(old.parents)} -> {len(new.parents)}",
            )
        )
    else:
        expected_parents = tuple(mapping.get(parent, parent) for parent in old.parents)
        if expected_parents != new.parents:
            issues.append(
                VerifyIssue(
                    old.sha,
                    f"parents are not the rewritten ones: expected {expected_parents}, "
                    f"got {new.parents}",
                )
            )
    if old.message != new.message:
        issues.append(VerifyIssue(old.sha, "message bytes changed"))

    old_headers = _comparable_headers(old)
    new_headers = _comparable_headers(new)
    if old_headers != new_headers:
        changed = sorted(
            {name.decode("utf-8", "replace") for name, _ in old_headers}
            ^ {name.decode("utf-8", "replace") for name, _ in new_headers}
        )
        detail = f" ({', '.join(changed)})" if changed else ""
        issues.append(VerifyIssue(old.sha, f"header bytes changed{detail}"))

    if entry.kind == REWRITTEN:
        expected_zone = entry.new_zone if entry.new_zone is not None else new.author.zone
        expected_author = DateField(old.author.ident, entry.new_epoch, expected_zone)
        if new.author != expected_author:
            issues.append(
                VerifyIssue(
                    old.sha,
                    f"author is {new.author!r}, expected {expected_author!r}",
                )
            )
        if entry.keep_committer:
            if new.committer != old.committer:
                issues.append(VerifyIssue(old.sha, "committer date changed under --keep-committer"))
        else:
            expected_committer = DateField(old.committer.ident, entry.new_epoch, expected_zone)
            if new.committer != expected_committer:
                issues.append(
                    VerifyIssue(
                        old.sha,
                        f"committer is {new.committer!r}, expected {expected_committer!r}",
                    )
                )
    else:
        if new.author != old.author:
            issues.append(
                VerifyIssue(old.sha, "a re-created commit changed its author date")
            )
        if new.committer != old.committer:
            issues.append(
                VerifyIssue(old.sha, "a re-created commit changed its committer date")
            )
    return issues


def _comparable_headers(
    commit: ParsedCommit,
) -> tuple[tuple[bytes, tuple[bytes, ...]], ...]:
    """Every header except the three the rewrite is allowed to change.

    Comparing the whole block is what catches a lost ``encoding`` or
    ``mergetag``: a commit with a header missing must not verify clean.
    """

    skipped = {PARENT_HEADER, b"author", b"committer", *SIGNATURE_HEADERS}
    return tuple(
        (name, lines) for name, lines in commit.headers if name not in skipped
    )


def verify_journal(repo: str, ref: str = "HEAD") -> tuple[VerifyIssue, ...]:
    """Check a recorded rewrite without a live plan."""

    root = require_repository(repo)
    ref_name, branch, tip = resolve_ref(root, ref)
    record = journal.find_for_tip(root, branch, tip) or journal.newest(root, branch)
    if record is None:
        raise RedateError(
            f"nothing to verify: no redate record for branch {branch!r}. "
            "Run `redate apply` first."
        )
    return verify_record(root, record.payload, ref_name=ref_name)


def verify_record(
    repo: str, payload: dict[str, object], ref_name: str | None = None
) -> tuple[VerifyIssue, ...]:
    entries = _entries_from_record(repo, payload)
    mapping = {entry.old_sha: entry.new_sha for entry in entries}
    old_tip = str(payload.get("old_tip", ""))
    new_tip = str(payload.get("new_tip", ""))
    issues = _verify_entries(repo, entries, mapping, old_tip, new_tip)
    if ref_name is not None and entries:
        current = git.rev_parse(repo, ref_name)
        if current is not None and new_tip and current != new_tip:
            issues = (
                *issues,
                VerifyIssue(
                    new_tip,
                    f"{ref_name} is at {current[:12]}, past the recorded rewrite "
                    f"{new_tip[:12]}: later commits are not covered by this record",
                ),
            )
    return issues


def _entries_from_record(repo: str, payload: dict[str, object]) -> tuple[PlanEntry, ...]:
    rewritten = payload.get("rewritten")
    recreated = payload.get("recreated")
    if not isinstance(rewritten, list) or not isinstance(recreated, list):
        rewritten, recreated = _legacy_records(payload)
    keep_committer = bool(payload.get("keep_committer", False))
    entries: list[PlanEntry] = []
    for record in rewritten:
        if not isinstance(record, dict):
            raise RedateError("the redate journal has a malformed rewritten record")
        old_sha = str(record.get("old_sha", ""))
        new_sha = str(record.get("new_sha", ""))
        epoch = int(record.get("new_epoch", 0))
        zone = record.get("new_zone")
        entries.append(
            PlanEntry(
                index=int(record.get("index", len(entries) + 1)),
                kind=REWRITTEN,
                commit=read_commit(repo, old_sha),
                new_sha=new_sha,
                new_epoch=epoch,
                new_date=datetime.fromtimestamp(epoch, timezone.utc),
                body=b"",
                keep_committer=keep_committer,
                new_zone=zone.encode("ascii") if isinstance(zone, str) else None,
            )
        )
    for record in recreated:
        if not isinstance(record, dict):
            raise RedateError("the redate journal has a malformed recreated record")
        old_sha = str(record.get("old_sha", ""))
        new_sha = str(record.get("new_sha", ""))
        commit = read_commit(repo, old_sha)
        entries.append(
            PlanEntry(
                index=int(record.get("index", len(entries) + 1)),
                kind=RECREATED,
                commit=commit,
                new_sha=new_sha,
                new_epoch=commit.author.epoch,
                new_date=datetime.fromtimestamp(commit.author.epoch, timezone.utc),
                body=b"",
                keep_committer=True,
                new_zone=commit.author.zone,
            )
        )
    if not entries:
        raise RedateError("the redate journal has no commits to verify")
    return tuple(entries)


def _legacy_records(
    payload: dict[str, object],
) -> tuple[list[object], list[object]]:
    mapping = payload.get("mapping")
    if not isinstance(mapping, list) or not mapping:
        raise RedateError("the redate journal has no mapping to verify")
    rewritten: list[object] = []
    for record in mapping:
        if not isinstance(record, dict):
            raise RedateError("the redate journal mapping is malformed")
        rewritten.append(
            {
                "index": record.get("index", len(rewritten) + 1),
                "old_sha": record.get("old_sha"),
                "new_sha": record.get("new_sha"),
                "new_epoch": record.get("new_author_epoch", 0),
            }
        )
    return rewritten, []


# --------------------------------------------------------------------------
# Undo.
# --------------------------------------------------------------------------


def undo(repo: str, ref: str = "HEAD") -> UndoResult:
    """Pop the newest record for the branch and restore the tip it replaced."""

    root = require_repository(repo)
    ref_name, branch, tip = resolve_ref(root, ref)
    resolution = journal.resolve_for_undo(root, branch, tip)
    for stale in resolution.cleanup:
        journal.consume(root, stale)
    record = resolution.record
    if record is None:
        return UndoResult(
            branch=branch,
            ref=ref_name,
            restored_tip=tip,
            previous_tip=tip,
            already_undone=True,
            nothing_to_undo=True,
        )

    old_tip = record.old_tip
    new_tip = record.new_tip
    backup_ref = record.payload.get("backup_ref")
    if resolution.applied:
        git.update_ref(root, ref_name, old_tip, new_tip, message="redate: undo")
    archive = journal.consume(root, record)
    return UndoResult(
        branch=branch,
        ref=ref_name,
        restored_tip=old_tip,
        previous_tip=tip,
        already_undone=not resolution.applied,
        journal_archive=archive,
        backup_ref=str(backup_ref) if backup_ref else None,
    )


# --------------------------------------------------------------------------
# Journal payload and the push hint.
# --------------------------------------------------------------------------


def _journal_payload(plan: Plan, state: str) -> dict[str, object]:
    return {
        "version": JOURNAL_VERSION,
        "tool": "redate",
        "state": state,
        "created_at": plan.created_at,
        "worktree": plan.worktree,
        "branch": plan.branch,
        "ref": plan.ref,
        "old_tip": plan.old_tip,
        "new_tip": plan.new_tip,
        "backup_ref": plan.backup_ref,
        "keep_committer": plan.request.keep_committer,
        "timezone": plan.tz_label,
        "selection": plan.selection.description,
        "window": {
            "start": plan.window.start.isoformat(),
            "end": plan.window.end.isoformat(),
        },
        "rewritten": [
            {
                "index": entry.index,
                "old_sha": entry.old_sha,
                "new_sha": entry.new_sha,
                "new_epoch": entry.new_epoch,
                "new_zone": (entry.new_zone or b"").decode("ascii"),
                "old_author_epoch": entry.commit.author.epoch,
                "old_committer_epoch": entry.commit.committer.epoch,
            }
            for entry in plan.rewritten
        ],
        "recreated": [
            {
                "index": entry.index,
                "old_sha": entry.old_sha,
                "new_sha": entry.new_sha,
                "author_epoch": entry.commit.author.epoch,
                "committer_epoch": entry.commit.committer.epoch,
            }
            for entry in plan.recreated
        ],
        "mapping": [
            {
                "kind": entry.kind,
                "index": entry.index,
                "old_sha": entry.old_sha,
                "new_sha": entry.new_sha,
            }
            for entry in plan.changed
        ],
    }


def next_push_command(plan: Plan) -> str:
    """The exact command the user should run - redate never pushes itself."""

    command = "git push --force-with-lease" if plan.force_push_required else "git push"
    upstream = git.branch_upstream(plan.repo, plan.branch)
    if upstream:
        return command
    remote = git.branch_remote(plan.repo, plan.branch)
    if remote is None:
        remotes = git.remotes(plan.repo)
        remote = remotes[0] if remotes else None
    if remote is None:
        return f"{command}   # no remote yet: add one with `git remote add origin <url>` first"
    return f"{command} --set-upstream {remote} {plan.branch}"


__all__ = [
    "ApplyResult",
    "DateField",
    "ParsedCommit",
    "Plan",
    "PlanEntry",
    "RECREATED",
    "REWRITTEN",
    "RedateError",
    "RewriteRequest",
    "SafetyError",
    "UndoResult",
    "VerifyIssue",
    "apply_plan",
    "build_plan",
    "commit_sha",
    "next_push_command",
    "parse_commit",
    "read_commit",
    "render_commit",
    "undo",
    "verify_journal",
    "verify_plan",
    "zone_bytes",
]
