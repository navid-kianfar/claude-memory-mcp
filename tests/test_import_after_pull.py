"""import-after-pull.sh: memory a `git pull` delivers reaches the store at once.

It runs after EVERY shell command: it must import for the right ones, report
what arrived in the one envelope each harness accepts, and never fail the call.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / ".claude" / "hooks" / "import-after-pull.sh"


@pytest.fixture
def run(tmp_path):
    log = tmp_path / "calls"
    binary = tmp_path / "stand-in"

    def _run(command, *, says="", exit_code=0, raw=None, **env):
        log.unlink(missing_ok=True)
        binary.write_text(
            f'#!/bin/bash\nprintf "%s\\n" "$@" > "{log}"\nprintf "%s" "{says}"\n'
            f"echo noise >&2\nexit {exit_code}\n"
        )
        binary.chmod(0o755)
        payload = raw if raw is not None else json.dumps({
            "cwd": str(tmp_path), "tool_name": "Bash", "tool_input": {"command": command},
        })
        base = {k: v for k, v in os.environ.items() if k != "MEMORY_MCP_URL"}
        result = subprocess.run(
            ["bash", str(HOOK)], input=payload, capture_output=True, text=True,
            timeout=30, env={**base, "MEMORY_MCP_BIN": str(binary), **env},
        )
        assert (result.returncode, result.stderr) == (0, "")
        return (log.read_text().splitlines() if log.exists() else None), result.stdout

    return _run


@pytest.mark.parametrize("command", [
    "git pull", "git pull --rebase origin main", "git fetch && git merge origin/main",
    "git -c pull.ff=only pull", "git switch main", "git stash pop", "git cherry-pick abc",
])
def test_commands_that_can_change_the_file_import_it(run, tmp_path, command):
    assert run(command) == (["sync", "import", "--cwd", str(tmp_path)], "")


@pytest.mark.parametrize("command", [
    "ls", "git status", "git fetch", "git push", "git merge-base a b", "git log pull",
])
def test_other_commands_do_not(run, command):
    assert run(command) == (None, "")


def test_what_arrived_is_told_to_the_model(run):
    _, out = run("git pull", says="[Memory MCP] Imported project memory (2 new)")

    assert json.loads(out) == {"hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "additionalContext": "[Memory MCP] Imported project memory (2 new)",
    }}


def test_the_repository_named_in_the_command_is_the_one_imported(run, tmp_path):
    (tmp_path / "other repo").mkdir()

    calls, _ = run('cd "other repo" && git pull')

    assert calls[-1] == str(tmp_path / "other repo")


def test_a_failing_import_is_silent(run):
    assert run("git pull", exit_code=3)[1] == ""


@pytest.mark.parametrize("raw", ["", "git pull not json", '["git pull"]'])
def test_an_unexpected_payload_is_ignored(run, raw):
    assert run(None, raw=raw) == (None, "")


def test_client_mode_does_not_import(run):
    assert run("git pull", MEMORY_MCP_URL="https://memory.example.com") == (None, "")
