#!/bin/bash
# PreToolUse hook on the shell tool: put the current memory snapshot into the
# commit an agent is about to make.
#
#   git add | git commit   export the snapshot. The Stop hook exports at the end
#                          of a turn, too late for a commit made inside it.
#   git commit             also stage it, because agents stage the files they
#                          edited and leave the snapshot behind.
#
# Staging needs a snapshot git ALREADY tracks. Whether a repository publishes
# its memory at all is the user's decision, so the first commit of it is theirs.
#
# IT NEVER BLOCKS AND NEVER SPEAKS. Every path exits 0 with nothing on stdout or
# stderr, because a PreToolUse hook's output and status can stop the command. A
# failed export leaves the previous snapshot in place and is logged to sync.log.
INPUT=$(cat)

# This runs before EVERY shell command, so the usual case leaves here without
# starting another process.
case "$INPUT" in
  *git*add*|*git*stage*|*git*commit*) ;;
  *) exit 0 ;;
esac

# A remote server owns its own storage and is not synced from this machine.
[ -n "$MEMORY_MCP_URL" ] && exit 0
export MEMORY_MCP_BIN="${MEMORY_MCP_BIN:-$HOME/.claude-memory-mcp/runtime/bin/memory-mcp}"
[ -x "$MEMORY_MCP_BIN" ] || exit 0

printf '%s' "$INPUT" | python3 -c '
import json, os, re, subprocess, sys

# Bounds the wait a commit can ever see; a normal export takes well under 1s.
EXPORT_TIMEOUT_SECONDS = 10

# git, any global options (`-C path`, `-c key=value`, `--no-pager`), then a
# subcommand that stages or commits. `commit-tree` and friends do not match.
VALUE = r"(?:\"[^\"]*\"|\x27[^\x27]*\x27|[^\s\"\x27])+"
GIT = re.compile(
    r"(?<![\w.-])git(?P<options>(?:\s+(?:-[Cc]\s+" + VALUE + r"|-\S+))*)"
    r"\s+(?P<verb>add|stage|commit)(?![\w-])"
)
CD = re.compile(r"(?:^|[;&|(\n])\s*cd\s+(" + VALUE + r")")
DASH_C = re.compile(r"\s-C\s+(" + VALUE + r")")


def target_dir(command, match, cwd):
    """The folder this git call works in, or None when it cannot be told.

    `cd x && git commit` and `git -C x commit` may name another repository, and
    staging in the wrong one would alter an index nobody is committing.
    """
    path = cwd
    steps = CD.findall(command[:match.start()]) + DASH_C.findall(match.group("options"))
    for step in steps:
        step = os.path.expanduser(step.strip("\"\x27").rstrip(";&|)"))
        path = os.path.join(path, step)
    return path if os.path.isdir(path) else None


def git(folder, *args):
    return subprocess.run(
        ["git", "-C", folder, *args], capture_output=True, text=True, timeout=5,
    )


def snapshot_dir(folder, top):
    """The nearest .agent-memory at or above `folder`, inside the repository."""
    folder, top = os.path.realpath(folder), os.path.realpath(top)
    while True:
        if os.path.isdir(os.path.join(folder, ".agent-memory")):
            return folder
        if folder == top or os.path.dirname(folder) == folder:
            return None
        folder = os.path.dirname(folder)


d = json.load(sys.stdin)
command = (d.get("tool_input") or {}).get("command")
if isinstance(command, list):
    command = " ".join(str(part) for part in command)
if not isinstance(command, str):
    sys.exit(0)
calls = list(GIT.finditer(command))
if not calls:
    sys.exit(0)
cwd = d.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.environ.get("ZCODE_PROJECT_DIR")
if not cwd or not os.path.isdir(cwd):
    sys.exit(0)
commits = [c for c in calls if c.group("verb") == "commit"]
folder = target_dir(command, (commits or calls)[0], cwd)
if folder is None:
    sys.exit(0)

found = git(folder, "rev-parse", "--absolute-git-dir", "--show-toplevel")
if found.returncode != 0:
    sys.exit(0)
git_dir, top = found.stdout.splitlines()[:2]

# In the middle of a merge or rebase the snapshot on disk is the MERGED one, and
# may hold rows this machine has not imported yet. Exporting would replace them.
IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")
if any(os.path.exists(os.path.join(git_dir, name)) for name in IN_PROGRESS):
    sys.exit(0)

subprocess.run(
    [os.environ["MEMORY_MCP_BIN"], "sync", "export", "--cwd", folder],
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    timeout=EXPORT_TIMEOUT_SECONDS,
)

# A linked worktree never writes the snapshot, so there is nothing to stage.
if commits and not os.path.isfile(os.path.join(top, ".git")):
    root = snapshot_dir(folder, top)
    if root and git(root, "ls-files", "--", ".agent-memory").stdout.strip():
        git(root, "add", "--", ".agent-memory")
' >/dev/null 2>&1
exit 0
