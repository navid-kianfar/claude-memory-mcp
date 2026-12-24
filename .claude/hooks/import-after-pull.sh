#!/bin/bash
# PostToolUse hook on the shell tool: bring pulled memory into the central store.
#
# `git pull` replaces the snapshot file with one that holds other machines'
# memories. The store only read that file at session start, so a rule pulled in
# the middle of a session stayed unknown until the next one. This imports right
# after any git command that can change the file, and tells the model what
# arrived, including a merge review it has to settle.
#
# The import is additive: absence never deletes, and the newer edit wins.
# IT NEVER FAILS THE TOOL CALL: every path exits 0, and it prints only when the
# import has something to say. Failures are logged to sync.log.
INPUT=$(cat)

# This runs after EVERY shell command, so the usual case leaves here without
# starting another process.
case "$INPUT" in
  *git*pull*|*git*merge*|*git*rebase*|*git*cherry-pick*|*git*checkout*|*git*switch*|*git*reset*|*git*stash*) ;;
  *) exit 0 ;;
esac

# A remote server owns its own storage and is not synced from this machine.
[ -n "$MEMORY_MCP_URL" ] && exit 0
export MEMORY_MCP_BIN="${MEMORY_MCP_BIN:-$HOME/.claude-memory-mcp/runtime/bin/memory-mcp}"
[ -x "$MEMORY_MCP_BIN" ] || exit 0

printf '%s' "$INPUT" | python3 -c '
import json, os, re, subprocess, sys

# New memories are embedded during the import, so this can take seconds.
IMPORT_TIMEOUT_SECONDS = 25

# git, any global options, then a subcommand that can replace tracked files.
VALUE = r"(?:\"[^\"]*\"|\x27[^\x27]*\x27|[^\s\"\x27])+"
GIT = re.compile(
    r"(?<![\w.-])git(?P<options>(?:\s+(?:-[Cc]\s+" + VALUE + r"|-\S+))*)"
    r"\s+(?P<verb>pull|merge|rebase|cherry-pick|checkout|switch|reset|stash)(?![\w-])"
)
CD = re.compile(r"(?:^|[;&|(\n])\s*cd\s+(" + VALUE + r")")
DASH_C = re.compile(r"\s-C\s+(" + VALUE + r")")


def target_dir(command, match, cwd):
    """The folder this git call works in, or None when it cannot be told.

    `cd x && git pull` and `git -C x pull` may name another repository, and it
    is that one whose memory changed.
    """
    path = cwd
    steps = CD.findall(command[:match.start()]) + DASH_C.findall(match.group("options"))
    for step in steps:
        step = os.path.expanduser(step.strip("\"\x27").rstrip(";&|)"))
        path = os.path.join(path, step)
    return path if os.path.isdir(path) else None


d = json.load(sys.stdin)
command = (d.get("tool_input") or {}).get("command")
if isinstance(command, list):
    command = " ".join(str(part) for part in command)
if not isinstance(command, str):
    sys.exit(0)
call = GIT.search(command)
cwd = d.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.environ.get("ZCODE_PROJECT_DIR")
if call is None or not cwd or not os.path.isdir(cwd):
    sys.exit(0)
folder = target_dir(command, call, cwd)
if folder is None:
    sys.exit(0)

done = subprocess.run(
    [os.environ["MEMORY_MCP_BIN"], "sync", "import", "--cwd", folder],
    stdin=subprocess.DEVNULL, capture_output=True, text=True,
    timeout=IMPORT_TIMEOUT_SECONDS,
)
notice = done.stdout.strip()
if notice:
    # The one envelope every harness here accepts; a strict one drops the whole
    # answer when it carries any other key.
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PostToolUse", "additionalContext": notice,
    }}))
' 2>/dev/null
exit 0
