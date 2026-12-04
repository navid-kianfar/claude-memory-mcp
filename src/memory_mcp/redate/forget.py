"""``redate forget``: drop the local traces a rewrite leaves behind.

A rewrite keeps the pre-rewrite commits alive through ``refs/redate/backups/*``
and keeps the full old->new mapping in the journal. That is exactly what makes
``undo`` possible - and exactly what someone else would see if they cloned the
folder or a mirror push published the refs.

What makes a backup safe to forget is **not** whether the pre-rewrite commits
were pushed (in the normal flow they never were - the user rewrites before
pushing). It is whether the *rewritten* tip the backup protects is on a remote:
once the rewrite is pushed, the backup is superseded metadata and the remote
holds the work. So a backup is safe when

* the rewritten tip recorded next to it (the journal record's ``new_tip``) is
  reachable from a remote-tracking ref, or
* the backup's own commit is reachable from a remote-tracking ref, or
* no record is left at all and the current branch tip is on a remote.

Otherwise ``forget`` refuses: the backup is the only record of the original
history. ``--force`` accepts the loss, ``--all`` sweeps only the branches whose
rewritten tips are pushed.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from . import engine, git, journal
from .errors import RedateError, SafetyError

BACKUP_REF_PATTERN = "refs/redate/backups"


@dataclass(frozen=True)
class ForgetPlan:
    repo: str
    branch: str | None
    ref: str | None
    all_branches: bool
    backup_refs: tuple[tuple[str, str], ...]
    journal_paths: tuple[str, ...]
    unsafe_backup_refs: tuple[tuple[str, str], ...]
    skipped_backup_refs: tuple[tuple[str, str], ...] = ()
    skipped_journal_paths: tuple[str, ...] = ()
    unattributed_backup_refs: tuple[str, ...] = ()

    @property
    def nothing_to_do(self) -> bool:
        return not self.backup_refs and not self.journal_paths

    @property
    def label(self) -> str:
        return "every branch" if self.all_branches else f"branch {self.branch!r}"


@dataclass(frozen=True)
class ForgetResult:
    plan: ForgetPlan
    deleted_backup_refs: tuple[str, ...]
    deleted_journal_paths: tuple[str, ...]
    remaining_backup_refs: tuple[str, ...]


def plan_forget(
    repo: str,
    ref: str = "HEAD",
    *,
    all_branches: bool = False,
    force: bool = False,
    preview: bool = False,
) -> ForgetPlan:
    """Work out what ``forget`` may remove, refusing to lose the only copy.

    ``preview`` (``--dry-run``) never refuses: it reports everything a forced
    run would remove plus which refs are unsafe, so the user can see the whole
    picture before deleting anything.
    """

    root = engine.require_repository(repo)
    remote_shas = git.rev_list_remotes(root)
    current_tip: str | None = None
    all_records = journal.all_records(root, include_archived=True)
    all_refs = git.refs_with_values(root, BACKUP_REF_PATTERN)
    claimed_anywhere = {
        name for record in all_records for name in [_ref_name(record)] if name
    }

    if all_branches:
        branch = None
        ref_name = None
        try:
            _, _, current_tip = engine.resolve_ref(root, "HEAD")
        except SafetyError:
            current_tip = None
        records = all_records
        candidate_refs = all_refs
        unattributed: tuple[str, ...] = tuple(
            name for name, _sha in all_refs if name not in claimed_anywhere
        )
    else:
        ref_name, branch, current_tip = engine.resolve_ref(root, ref)
        records = tuple(record for record in all_records if record.branch == branch)
        claimed_by_branch = {
            name for record in records for name in [_ref_name(record)] if name
        }
        # Refs no record names are still this repository's leftovers: keep the
        # branch's own, and attribute orphans (no record anywhere) to it too -
        # otherwise a consumed journal would make them invisible to `forget`.
        candidate_refs = tuple(
            (name, sha)
            for name, sha in all_refs
            if name in claimed_by_branch or name not in claimed_anywhere
        )
        unattributed = tuple(
            name for name, _sha in candidate_refs if name not in claimed_by_branch
        )

    protecting, paths_by_ref, loose_paths = _protecting_tips(records)
    safe, unsafe = _partition(candidate_refs, protecting, remote_shas, current_tip)

    if force or preview:
        swept_refs = candidate_refs
        skipped_refs: tuple[tuple[str, str], ...] = ()
    elif all_branches:
        if unsafe and not safe:
            raise SafetyError(_refusal(unsafe, protecting))
        swept_refs = safe
        skipped_refs = unsafe
    else:
        if unsafe:
            raise SafetyError(_refusal(unsafe, protecting))
        swept_refs = candidate_refs
        skipped_refs = ()

    swept_names = {name for name, _sha in swept_refs}
    candidate_names = {name for name, _sha in candidate_refs}
    journal_paths: list[str] = []
    skipped_journals: list[str] = []
    for name, paths in paths_by_ref.items():
        if name not in candidate_names:
            # The backup ref is already gone; only the mapping file leaks.
            journal_paths.extend(paths)
        elif name in swept_names:
            journal_paths.extend(paths)
        else:
            skipped_journals.extend(paths)
    journal_paths.extend(loose_paths)

    return ForgetPlan(
        repo=root,
        branch=branch,
        ref=ref_name,
        all_branches=all_branches,
        backup_refs=swept_refs,
        journal_paths=tuple(journal_paths),
        unsafe_backup_refs=unsafe,
        skipped_backup_refs=skipped_refs,
        skipped_journal_paths=tuple(skipped_journals),
        unattributed_backup_refs=unattributed,
    )


def forget(plan: ForgetPlan) -> ForgetResult:
    """Delete the journals, then the backup refs, and report what went."""

    deleted_journals: list[str] = []
    for path in plan.journal_paths:
        try:
            os.unlink(path)
        except FileNotFoundError:
            continue
        deleted_journals.append(path)

    deleted_refs: list[str] = []
    for name, sha in plan.backup_refs:
        try:
            git.delete_ref(plan.repo, name, sha)
        except git.GitError as error:
            raise RedateError(f"could not delete {name}: {error}") from error
        deleted_refs.append(name)

    remaining = tuple(name for name, _sha in git.refs_with_values(plan.repo, BACKUP_REF_PATTERN))
    return ForgetResult(
        plan=plan,
        deleted_backup_refs=tuple(deleted_refs),
        deleted_journal_paths=tuple(deleted_journals),
        remaining_backup_refs=remaining,
    )


def _ref_name(record: journal.Record) -> str:
    return str(record.payload.get("backup_ref", ""))


def _protecting_tips(
    records: tuple[journal.Record, ...],
) -> tuple[dict[str, set[str]], dict[str, list[str]], list[str]]:
    protecting: dict[str, set[str]] = {}
    paths_by_ref: dict[str, list[str]] = {}
    loose_paths: list[str] = []
    for record in records:
        name = str(record.payload.get("backup_ref", ""))
        if not name:
            loose_paths.append(record.path)
            continue
        protecting.setdefault(name, set()).add(str(record.payload.get("new_tip", "")))
        paths_by_ref.setdefault(name, []).append(record.path)
    return protecting, paths_by_ref, loose_paths


def _partition(
    refs: tuple[tuple[str, str], ...],
    protecting: dict[str, set[str]],
    remote_shas: frozenset[str],
    current_tip: str | None,
) -> tuple[tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]]:
    safe: list[tuple[str, str]] = []
    unsafe: list[tuple[str, str]] = []
    for name, sha in refs:
        tips = {tip for tip in protecting.get(name, set()) if tip}
        if sha in remote_shas:
            safe.append((name, sha))
        elif any(tip in remote_shas for tip in tips):
            # The rewritten tip this backup protects is already on the remote,
            # so the backup is superseded metadata.
            safe.append((name, sha))
        elif not tips and current_tip is not None and current_tip in remote_shas:
            safe.append((name, sha))
        else:
            unsafe.append((name, sha))
    return tuple(safe), tuple(unsafe)


def _refusal(
    unsafe: tuple[tuple[str, str], ...], protecting: dict[str, set[str]]
) -> str:
    lines = []
    for name, sha in unsafe:
        tips = sorted(tip for tip in protecting.get(name, set()) if tip)
        if tips:
            protects = f"protects {tips[-1][:12]}"
        else:
            protects = "no journal record; the branch tip is not on a remote"
        lines.append(f"{name} -> {sha[:12]} ({protects})")
    return (
        "the rewritten commits are not on the remote yet, so this backup is the only record "
        "of the original history:\n  " + "\n  ".join(lines) + "\n"
        "Push the branch first, or accept the loss with --force once you no longer need "
        "`redate undo`."
    )


__all__ = [
    "BACKUP_REF_PATTERN",
    "ForgetPlan",
    "ForgetResult",
    "forget",
    "plan_forget",
]
