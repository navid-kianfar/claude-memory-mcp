"""The undo stack: crash-safe, per branch, shared across worktrees.

Every ``apply`` writes a unique ``pending-*.json`` *before* the branch moves and
only promotes it to an ``applied-*.json`` after the compare-and-swap succeeds.
A record is never overwritten, so a failed or killed second run cannot destroy
the undo record of the last good one - and a crash between the ref move and the
promotion leaves the pending record usable.

``undo`` pops the newest record for the branch. Records are only removed when
an undo consumes them (they are archived as ``undone-*.json``), so
``apply chunk1``, ``apply chunk2``, ``undo``, ``undo`` walks all the way back.

The directory lives in the **common** git dir, so a rewrite made in a linked
worktree can be undone from the main checkout. Each record carries the branch
and the worktree so several branches can be rewritten independently.
"""

from __future__ import annotations

import json
import os
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone

from . import git
from .errors import RedateError, SafetyError

DIRECTORY = "redate"
VERSION = 2
PENDING_PREFIX = "pending-"
APPLIED_PREFIX = "applied-"
UNDONE_PREFIX = "undone-"
LEGACY_FILENAME = "last.json"


@dataclass(frozen=True)
class Record:
    """One journal file, with the payload it holds."""

    path: str
    payload: dict[str, object]
    role: str

    @property
    def branch(self) -> str:
        return str(self.payload.get("branch", ""))

    @property
    def old_tip(self) -> str:
        return str(self.payload.get("old_tip", ""))

    @property
    def new_tip(self) -> str:
        return str(self.payload.get("new_tip", ""))


@dataclass(frozen=True)
class Resolution:
    """What ``undo`` should do: pop ``record``, after tidying ``cleanup``."""

    record: Record | None
    applied: bool
    nothing_to_undo: bool = False
    cleanup: tuple[Record, ...] = ()


def directory(repo: str) -> str:
    return os.path.join(git.common_dir(repo), DIRECTORY)


def branch_key(branch: str) -> str:
    """A filename-safe key that cannot collide between ``a/b`` and ``a_b``."""

    return urllib.parse.quote(branch, safe="")


def write_pending(repo: str, payload: dict[str, object]) -> str:
    branch = str(payload.get("branch", ""))
    name = f"{PENDING_PREFIX}{branch_key(branch)}-{_stamp()}-{os.getpid()}.json"
    path = os.path.join(directory(repo), name)
    _write(path, payload)
    return path


def promote(repo: str, pending_path: str, payload: dict[str, object]) -> str:
    """Turn the pending intent into an applied record, then drop the intent.

    The applied record is written *and fsynced* before the pending file is
    removed; a crash between the two leaves both, and the newer applied record
    wins in ``records``.
    """

    applied = dict(payload)
    applied["state"] = "applied"
    applied["applied_at"] = _now()
    branch = str(payload.get("branch", ""))
    name = f"{APPLIED_PREFIX}{branch_key(branch)}-{_stamp()}-{os.getpid()}.json"
    path = os.path.join(directory(repo), name)
    _write(path, applied)
    _unlink(pending_path)
    return path


def records(repo: str, branch: str) -> tuple[Record, ...]:
    """Every record for ``branch``, newest first (applied and pending)."""

    return tuple(record for record in all_records(repo) if record.branch == branch)


def all_records(repo: str, *, include_archived: bool = False) -> tuple[Record, ...]:
    """Every record for every branch, newest first.

    ``include_archived`` also returns the ``undone-*`` files. They are excluded
    from ``undo`` resolution (a consumed record must not be undone twice) but
    ``forget`` needs them: they still name the backup refs a branch left behind.
    """

    base = directory(repo)
    if not os.path.isdir(base):
        return ()
    found: list[Record] = []
    for name in os.listdir(base):
        applied = name.startswith(APPLIED_PREFIX)
        pending = name.startswith(PENDING_PREFIX)
        archived = include_archived and name.startswith(UNDONE_PREFIX)
        legacy = name == LEGACY_FILENAME
        if not (applied or pending or archived or legacy):
            continue
        path = os.path.join(base, name)
        payload = _read(path)
        if payload is None:
            continue
        if archived:
            role = "archived"
        else:
            is_applied = applied or payload.get("state") == "applied"
            role = "applied" if is_applied else "pending"
        found.append(Record(path=path, payload=payload, role=role))
    found.sort(key=lambda record: os.path.basename(record.path), reverse=True)
    return tuple(found)


def newest(repo: str, branch: str) -> Record | None:
    found = records(repo, branch)
    return found[0] if found else None


def find_for_tip(repo: str, branch: str, tip: str) -> Record | None:
    for record in records(repo, branch):
        if record.new_tip == tip:
            return record
    return None


def resolve_for_undo(repo: str, branch: str, tip: str) -> Resolution:
    """Decide which record ``undo`` should pop for a branch currently at ``tip``.

    The newest record whose ``new_tip`` is the current tip is the pass to undo.
    Records newer than it that never moved the branch (a failed apply) or were
    already undone by a killed process are cleaned up in the same call - they
    are not passes, and they must not hide the pass below them.
    """

    found = records(repo, branch)
    if not found:
        return Resolution(record=None, applied=False, nothing_to_undo=True)
    for index, record in enumerate(found):
        if record.new_tip != tip:
            continue
        cleanup = tuple(
            other for other in found[:index] if other.old_tip == tip
        )
        # Either a normal applied record, or a pending one whose CAS succeeded
        # just before the process died - both are undone the same way.
        return Resolution(record=record, applied=True, cleanup=cleanup)

    cleanup = tuple(
        record for record in found if record.new_tip != tip and record.old_tip == tip
    )
    if cleanup:
        return Resolution(
            record=None, applied=False, nothing_to_undo=True, cleanup=cleanup
        )
    newest = found[0]
    raise SafetyError(
        f"the branch {branch!r} is at {tip}, which is neither the rewritten tip {newest.new_tip} "
        f"nor the original tip {newest.old_tip} of the newest recorded rewrite. New commits were "
        "made after it, so restoring would drop them; redate refuses. Recover manually with "
        f"`git update-ref refs/heads/{branch} {newest.new_tip}` if you want that rewrite back."
    )


def consume(repo: str, record: Record) -> str:
    """Remove a record from the stack, keeping it as an audit trail."""

    base = directory(repo)
    archive = os.path.join(base, f"{UNDONE_PREFIX}{_stamp()}-{os.getpid()}.json")
    try:
        os.replace(record.path, archive)
    except FileNotFoundError:
        return archive
    _fsync_directory(base)
    return archive


def read_optional(path: str) -> dict[str, object] | None:
    """The payload at ``path``, or ``None`` when it is missing or malformed."""

    return _read(path)


def read_payload(path: str) -> dict[str, object]:
    payload = _read(path)
    if payload is None:
        raise RedateError(f"cannot read the redate journal at {path}")
    return payload


# --------------------------------------------------------------------------
# Files.
# --------------------------------------------------------------------------


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write(path: str, payload: dict[str, object]) -> None:
    base = os.path.dirname(path)
    os.makedirs(base, exist_ok=True)
    temporary = f"{path}.tmp-{os.getpid()}"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    _fsync_directory(base)


def _read(path: str) -> dict[str, object] | None:
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(payload, dict):
        return None
    for key in ("ref", "branch", "old_tip", "new_tip"):
        if key not in payload:
            return None
    return payload


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    _fsync_directory(os.path.dirname(path))


def _fsync_directory(path: str) -> None:
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        # Some filesystems refuse fsync on a directory; the rename is still
        # atomic, it just leaves a smaller power-loss window.
        pass
    finally:
        os.close(descriptor)


__all__ = [
    "Record",
    "all_records",
    "Resolution",
    "branch_key",
    "consume",
    "directory",
    "find_for_tip",
    "newest",
    "promote",
    "read_payload",
    "records",
    "resolve_for_undo",
    "write_pending",
]
