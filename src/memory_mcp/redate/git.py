"""Thin subprocess wrappers over git plumbing.

Every call is a list argv - never a shell string - so a branch name or a path
containing spaces, quotes or ``;`` can never be reinterpreted by a shell. All
outputs are bytes; the callers decode what they know is text.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass

GIT = "git"


class GitError(RuntimeError):
    """A git command failed, or git is not usable in this directory."""

    def __init__(self, message: str, stderr: str = "") -> None:
        super().__init__(message)
        self.stderr = stderr


@dataclass(frozen=True)
class GraphCommit:
    """One commit in the topology, without its body."""

    sha: str
    author_epoch: int
    parents: tuple[str, ...]


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: bytes
    stderr: bytes

    @property
    def text(self) -> str:
        return self.stdout.decode("utf-8", "replace")

    @property
    def error_text(self) -> str:
        return self.stderr.decode("utf-8", "replace").strip()


def run(
    repo: str,
    args: Sequence[str],
    *,
    input_bytes: bytes | None = None,
    check: bool = True,
) -> CommandResult:
    """Run one git command in ``repo`` and return its raw result."""

    argv = (GIT, *args)
    environment = dict(os.environ)
    # Never block a CLI on an interactive credential prompt, and never let a
    # read-only command rewrite the index behind the user's back.
    environment.setdefault("GIT_TERMINAL_PROMPT", "0")
    environment.setdefault("GIT_OPTIONAL_LOCKS", "0")
    environment.pop("GIT_INDEX_FILE", None)

    completed = subprocess.run(
        argv,
        cwd=repo,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=environment,
        check=False,
    )
    result = CommandResult(
        argv=argv,
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )
    if check and result.returncode != 0:
        raise GitError(_failure_message(argv, result), result.error_text)
    return result


def _failure_message(argv: Sequence[str], result: CommandResult) -> str:
    command = " ".join(argv)
    return f"`{command}` failed with exit {result.returncode}: {result.error_text}"


def is_inside_work_tree(repo: str) -> bool:
    result = run(repo, ["rev-parse", "--is-inside-work-tree"], check=False)
    return result.returncode == 0 and result.stdout.strip() == b"true"


def git_dir(repo: str) -> str:
    result = run(repo, ["rev-parse", "--absolute-git-dir"])
    return result.text.strip()


def common_dir(repo: str) -> str:
    """The shared git directory - the same one for every linked worktree.

    State that must be shared (the undo stack, backups) belongs here, not in
    ``--absolute-git-dir``, which points at ``.git/worktrees/<id>``.
    """

    result = run(repo, ["rev-parse", "--path-format=absolute", "--git-common-dir"])
    directory = result.text.strip()
    if not os.path.isabs(directory):
        directory = os.path.abspath(os.path.join(repo, directory))
    return directory


def toplevel(repo: str) -> str:
    result = run(repo, ["rev-parse", "--show-toplevel"])
    return result.text.strip()


def config_get(repo: str, key: str) -> str | None:
    result = run(repo, ["config", "--get", key], check=False)
    if result.returncode != 0:
        return None
    value = result.text.strip()
    return value or None


def branch_upstream(repo: str, branch: str) -> str | None:
    """The branch's configured upstream, e.g. ``origin/main``."""

    ref = f"refs/heads/{branch}"
    result = run(repo, ["for-each-ref", "--format=%(upstream:short)", ref], check=False)
    if result.returncode != 0:
        return None
    name = result.text.strip()
    return name or None


def branch_remote(repo: str, branch: str) -> str | None:
    """The remote the branch is configured to track, if any."""

    remote = config_get(repo, f"branch.{branch}.remote")
    if remote in (None, "", "."):
        return None
    return remote


def object_format(repo: str) -> str:
    """The repository's object hash: ``sha1`` (the default) or ``sha256``."""

    result = run(repo, ["rev-parse", "--show-object-format"], check=False)
    if result.returncode != 0:
        return "sha1"
    name = result.text.strip()
    return name or "sha1"


def is_shallow(repo: str) -> bool:
    result = run(repo, ["rev-parse", "--is-shallow-repository"])
    return result.stdout.strip() == b"true"


def current_branch(repo: str) -> str | None:
    result = run(repo, ["symbolic-ref", "--quiet", "--short", "HEAD"], check=False)
    if result.returncode != 0:
        return None
    name = result.text.strip()
    return name or None


def symbolic_full_name(repo: str, rev: str) -> str | None:
    result = run(repo, ["rev-parse", "--symbolic-full-name", rev], check=False)
    if result.returncode != 0:
        return None
    name = result.text.strip()
    return name or None


def rev_parse_commit(repo: str, value: str) -> str | None:
    """Resolve ``value`` to a commit id, or ``None`` if it is not a revision."""

    return rev_parse(repo, f"{value}^{{commit}}")


def ref_exists(repo: str, ref: str) -> bool:
    return rev_parse(repo, ref) is not None


def rev_parse(repo: str, rev: str) -> str | None:
    result = run(repo, ["rev-parse", "--verify", "--quiet", rev], check=False)
    if result.returncode != 0:
        return None
    sha = result.text.strip()
    return sha or None


def rev_list(repo: str, args: Sequence[str]) -> tuple[str, ...]:
    result = run(repo, ["rev-list", *args])
    return tuple(line for line in result.text.splitlines() if line)


def log_graph(repo: str, rev: str) -> tuple[GraphCommit, ...]:
    """Every commit reachable from ``rev``, oldest first, with its parents.

    One call gives the whole topology, so a rewrite of a chunk in the middle of
    the branch never has to read the commits it leaves untouched.
    """

    result = run(repo, ["log", "--reverse", "--topo-order", "--format=%H %at %P", rev])
    commits: list[GraphCommit] = []
    for line in result.text.splitlines():
        parts = line.split()
        if not parts:
            continue
        sha = parts[0]
        author_epoch = int(parts[1]) if len(parts) > 1 else 0
        parents = tuple(parts[2:])
        commits.append(GraphCommit(sha=sha, author_epoch=author_epoch, parents=parents))
    return tuple(commits)


def rev_list_remotes(repo: str) -> frozenset[str]:
    # `git rev-list --remotes` exits 0 with no output when no remote exists,
    # but stays defensive for an empty repository.
    result = run(repo, ["rev-list", "--remotes"], check=False)
    if result.returncode != 0:
        return frozenset()
    return frozenset(line for line in result.text.splitlines() if line)


def cat_file_commit(repo: str, sha: str) -> bytes:
    return run(repo, ["cat-file", "commit", sha]).stdout


def hash_object_commit(repo: str, content: bytes) -> str:
    result = run(repo, ["hash-object", "-t", "commit", "-w", "--stdin"], input_bytes=content)
    return result.text.strip()


def update_ref(
    repo: str,
    ref: str,
    new_value: str,
    old_value: str | None = None,
    message: str | None = None,
) -> None:
    args = ["update-ref"]
    if message:
        args.extend(["-m", message])
    args.append(ref)
    args.append(new_value)
    if old_value is not None:
        # Compare-and-swap: git refuses if the ref is not at old_value, so a
        # commit made while redate was running is never silently thrown away.
        args.append(old_value)
    run(repo, args)


def create_ref(repo: str, ref: str, value: str) -> None:
    run(repo, ["update-ref", ref, value])


def refs_containing(repo: str, sha: str, pattern: str = "refs/remotes") -> tuple[str, ...]:
    result = run(repo, ["for-each-ref", f"--contains={sha}", "--format=%(refname:short)", pattern])
    names = []
    for line in result.text.splitlines():
        name = line.strip()
        if not name or name.endswith("/HEAD"):
            continue
        names.append(name)
    return tuple(names)


def refs_with_values(repo: str, pattern: str) -> tuple[tuple[str, str], ...]:
    result = run(repo, ["for-each-ref", "--format=%(refname) %(objectname)", pattern])
    pairs: list[tuple[str, str]] = []
    for line in result.text.splitlines():
        parts = line.split()
        if len(parts) == 2:
            pairs.append((parts[0], parts[1]))
    return tuple(pairs)


def delete_ref(repo: str, ref: str, old_value: str) -> None:
    # Compare-and-swap the deletion: a ref that moved is not deleted blind.
    run(repo, ["update-ref", "-d", ref, old_value])


def remotes(repo: str) -> tuple[str, ...]:
    result = run(repo, ["remote"], check=False)
    if result.returncode != 0:
        return ()
    return tuple(line.strip() for line in result.text.splitlines() if line.strip())


def upstream(repo: str) -> str | None:
    result = run(repo, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], check=False)
    if result.returncode != 0:
        return None
    name = result.text.strip()
    return name or None


def status_porcelain(repo: str) -> bytes:
    return run(repo, ["status", "--porcelain", "--untracked-files=normal"]).stdout


def diff_is_empty(repo: str, left: str, right: str) -> bool:
    result = run(repo, ["diff", "--quiet", left, right], check=False)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise GitError(
        f"`git diff --quiet {left} {right}` failed with exit {result.returncode}: "
        f"{result.error_text}",
        result.error_text,
    )


