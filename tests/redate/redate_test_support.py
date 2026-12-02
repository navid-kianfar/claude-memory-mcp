"""Fixtures for the ``redate`` tests.

A throwaway repository per test, built with real ``git`` calls in a
``tempfile.mkdtemp()`` directory and removed in ``tearDown``. Commit dates are
pinned through the environment so every run sees the same input.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Vendored from upstream redate 52dae01. The CLI now runs as
# ``python -m memory_mcp.redate`` from the installed package, so no sys.path or
# PYTHONPATH setup is needed; the ``bin/redate`` shim was not vendored.

GIT = "git"
FIXED_NAME = "Ada Lovelace"
FIXED_EMAIL = "ada@example.com"
DEFAULT_DATE = "2021-03-01T10:00:00+0000"
UTF8_MESSAGE = "feat: ünïcode ✨ — 日本語"


class TempRepo:
    """A small git repository whose whole life is one test."""

    def __init__(self, object_format: str = "sha1") -> None:
        self.path = tempfile.mkdtemp(prefix="redate-test-")
        self._file_counter = 0
        self._remote_directories: list[str] = []
        self.git("init", "-q", "-b", "main", *self._format_args(object_format))
        self.git("config", "user.name", FIXED_NAME)
        self.git("config", "user.email", FIXED_EMAIL)
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "tag.gpgsign", "false")
        self.git("config", "gc.auto", "0")

    @staticmethod
    def _format_args(object_format: str) -> tuple[str, ...]:
        if object_format == "sha1":
            return ()
        return (f"--object-format={object_format}",)

    # -- lifecycle ---------------------------------------------------------

    def cleanup(self) -> None:
        shutil.rmtree(self.path, ignore_errors=True)
        for directory in self._remote_directories:
            shutil.rmtree(directory, ignore_errors=True)

    def __enter__(self) -> TempRepo:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.cleanup()

    # -- git ---------------------------------------------------------------

    def git(
        self,
        *args: str,
        env: dict[str, str] | None = None,
        check: bool = True,
        input_bytes: bytes | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        environment = dict(os.environ)
        if env:
            environment.update(env)
        completed = subprocess.run(
            [GIT, *args],
            cwd=self.path,
            input=input_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
            check=False,
        )
        if check and completed.returncode != 0:
            command = " ".join(args)
            raise AssertionError(
                f"git {command} failed (exit {completed.returncode}): "
                f"{completed.stderr.decode('utf-8', 'replace')}"
            )
        return completed

    # -- content -----------------------------------------------------------

    def write(self, name: str, content: str) -> str:
        target = Path(self.path) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return name

    def commit(
        self,
        message: str,
        when: str = DEFAULT_DATE,
        name: str | None = None,
        content: str | None = None,
    ) -> str:
        self._file_counter += 1
        filename = name or f"file-{self._file_counter}.txt"
        self.write(filename, content if content is not None else f"{message}\n")
        self.git("add", "--", filename)
        self.git(
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            message,
            env={"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when},
        )
        return self.rev("HEAD")

    def commit_at(self, message: str, when: str, **kwargs: str) -> str:
        return self.commit(message, when=when, **kwargs)

    # -- inspection --------------------------------------------------------

    def rev(self, specification: str = "HEAD") -> str:
        return self.git("rev-parse", specification).stdout.decode().strip()

    def log(self, fmt: str = "%H", revision: str = "HEAD") -> list[str]:
        output = self.git("log", f"--format={fmt}", revision).stdout.decode()
        return [line for line in output.splitlines() if line]

    def raw_commit(self, sha: str) -> bytes:
        return self.git("cat-file", "commit", sha).stdout

    def message_bytes(self, sha: str) -> bytes:
        raw = self.raw_commit(sha)
        return raw.split(b"\n\n", 1)[1]

    def commit_metadata(self, sha: str) -> dict[str, str]:
        raw = self.raw_commit(sha)
        block = raw.split(b"\n\n", 1)[0].decode("utf-8", "surrogateescape")
        metadata: dict[str, str] = {}
        for line in block.split("\n"):
            if line.startswith(" "):
                continue
            name, _, value = line.partition(" ")
            metadata.setdefault(name, value)
        return metadata

    def identity(self, sha: str, header: str) -> str:
        value = self.commit_metadata(sha)[header]
        ident, _, _zone = value.rsplit(" ", 2)
        return ident

    def write_ref(self, ref: str, value: str) -> None:
        self.git("update-ref", ref, value)

    def store_commit(self, content: bytes) -> str:
        result = self.git("hash-object", "-t", "commit", "-w", "--stdin", input_bytes=content)
        return result.stdout.decode().strip()

    def journal_directory(self) -> Path:
        return Path(self.path) / ".git" / "redate"

    def journal_files(self, prefix: str = "applied-") -> list[Path]:
        directory = self.journal_directory()
        if not directory.is_dir():
            return []
        return sorted(directory.glob(f"{prefix}*.json"))

    def journal_records(self, prefix: str = "applied-") -> list[dict[str, object]]:
        return [
            json.loads(path.read_text(encoding="utf-8"))
            for path in self.journal_files(prefix)
        ]

    def journal(self, branch: str = "main") -> dict[str, object]:
        records = [
            record
            for record in self.journal_records("applied-")
            if str(record.get("branch", "")) == branch
        ]
        if not records:
            raise AssertionError(f"no applied redate record for branch {branch!r}")
        return records[-1]

    def refs(self, pattern: str = "") -> list[str]:
        args = ["for-each-ref", "--format=%(refname) %(objectname)"]
        if pattern:
            args.append(pattern)
        return self.git(*args).stdout.decode().splitlines()

    def status(self) -> str:
        return self.git("status", "--porcelain").stdout.decode()

    def add_bare_remote(self, name: str = "origin") -> str:
        remote_dir = tempfile.mkdtemp(prefix="redate-remote-")
        self._remote_directories.append(remote_dir)
        bare = os.path.join(remote_dir, f"{name}.git")
        subprocess.run(
            [GIT, "init", "-q", "--bare", bare],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.git("remote", "add", name, bare)
        return bare


def run_cli(
    repo: TempRepo,
    *args: str,
    timeout: float = 180.0,
) -> subprocess.CompletedProcess[str]:
    """Run ``python -m memory_mcp.redate`` inside ``repo`` exactly as a user would."""

    environment = dict(os.environ)
    environment.pop("GIT_DIR", None)
    environment.pop("GIT_WORK_TREE", None)
    completed = subprocess.run(
        [sys.executable, "-m", "memory_mcp.redate", *args],
        cwd=repo.path,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
        timeout=timeout,
        check=False,
    )
    if not isinstance(completed.stdout, str):  # pragma: no cover - defensive for typing
        raise AssertionError("subprocess did not return text output")
    return completed
