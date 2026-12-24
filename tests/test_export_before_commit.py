"""export-before-commit.sh: a commit carries the memory stored in the same turn.

The script runs before EVERY shell command, so the properties that matter are
that it exports for the right commands, and that nothing it does can stop one.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / ".claude" / "hooks" / "export-before-commit.sh"


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "my repo"
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


@pytest.fixture
def run(tmp_path, repo):
    """Run the hook with a stand-in memory-mcp that records its arguments."""
    log = tmp_path / "calls"
    binary = tmp_path / "stand-in"

    def _run(command, *, cwd=None, exit_code=0, raw=None, **env):
        log.unlink(missing_ok=True)
        binary.write_text(
            f'#!/bin/bash\nprintf "%s\\n" "$@" > "{log}"\necho noise\n'
            f'echo noise >&2\nexit {exit_code}\n'
        )
        binary.chmod(0o755)
        payload = raw if raw is not None else json.dumps({
            "cwd": str(cwd or repo), "tool_name": "Bash",
            "tool_input": {"command": command},
        })
        base = {k: v for k, v in os.environ.items() if k != "MEMORY_MCP_URL"}
        result = subprocess.run(
            ["bash", str(HOOK)], input=payload, capture_output=True, text=True,
            timeout=30, env={**base, "MEMORY_MCP_BIN": str(binary), **env},
        )
        # Whatever happened, the user's command must go ahead.
        assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
        return log.read_text().splitlines() if log.exists() else None

    return _run


@pytest.mark.parametrize("command", [
    "git add -A",
    "git add . && git commit -m 'x'",
    "git -c user.name='a b' --no-pager commit",
    "npm test\ngit stage a.py",
    "/usr/bin/git add x",
])
def test_staging_and_committing_export_first(run, repo, command):
    assert run(command) == ["sync", "export", "--cwd", str(repo)]


@pytest.mark.parametrize("command", [
    "ls -la", "git status", "git log --oneline", "git commit-tree abc",
    "cat digit add", "git push origin add-feature", "git diff && echo add",
])
def test_other_commands_do_not(run, command):
    assert run(command) is None


def test_a_failing_export_does_not_reach_the_command(run):
    assert run("git add -A", exit_code=3) is not None


@pytest.mark.parametrize("raw", [
    "", "git add not json", '["git add"]', '{"tool_input": "git add"}',
])
def test_an_unexpected_payload_is_ignored(run, raw):
    assert run(None, raw=raw) is None


def test_client_mode_does_not_export(run):
    assert run("git add -A", MEMORY_MCP_URL="https://memory.example.com") is None


def test_outside_a_repository_does_not_export(run, tmp_path):
    assert run("git add -A", cwd=tmp_path) is None


@pytest.mark.parametrize("marker", ["MERGE_HEAD", "CHERRY_PICK_HEAD", "rebase-merge"])
def test_a_merge_in_progress_keeps_the_merged_snapshot(run, repo, marker):
    """The merged file may hold rows this machine has not imported yet."""
    (repo / ".git" / marker).write_text("x")

    assert run("git add -A") is None


class TestStaging:
    @pytest.fixture
    def tracked(self, repo):
        """A repository that already commits its snapshot, with a newer one on disk."""
        snap = repo / ".agent-memory"
        snap.mkdir()
        (snap / "manifest.json").write_text("old")
        self._git(repo, "add", "-A")
        self._git(repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                  "commit", "-qm", "first")
        (snap / "manifest.json").write_text("new")
        (repo / "work.py").write_text("unfinished")
        return repo

    @staticmethod
    def _git(repo, *args):
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
        ).stdout

    def _staged(self, repo):
        return self._git(repo, "diff", "--cached", "--name-only").split()

    def test_a_commit_takes_the_snapshot_and_nothing_else(self, run, tracked):
        run("git commit -m x")

        assert self._staged(tracked) == [".agent-memory/manifest.json"]

    def test_git_add_alone_stages_nothing_extra(self, run, tracked):
        assert run("git add work.py") is not None

        assert self._staged(tracked) == []

    def test_a_snapshot_git_does_not_track_is_left_to_the_user(self, run, repo):
        (repo / ".agent-memory").mkdir()
        (repo / ".agent-memory" / "manifest.json").write_text("private")

        run("git commit -m x")

        assert self._staged(repo) == []

    def test_from_a_subfolder(self, run, tracked):
        (tracked / "src").mkdir()

        run("git commit -m x", cwd=tracked / "src")

        assert self._staged(tracked) == [".agent-memory/manifest.json"]

    @pytest.mark.parametrize("command", [
        'cd "{other}" && git commit -m x', 'git -C "{other}" commit -m x',
    ])
    def test_a_commit_elsewhere_leaves_this_index_alone(
        self, run, tracked, tmp_path, command,
    ):
        other = tmp_path / "other"
        subprocess.run(["git", "init", "-q", str(other)], check=True)

        calls = run(command.format(other=other))

        assert calls == ["sync", "export", "--cwd", str(other)]
        assert self._staged(tracked) == []

    def test_an_unresolvable_folder_does_nothing(self, run, tracked):
        assert run('cd "$SOMEWHERE" && git commit -m x') is None
        assert self._staged(tracked) == []
