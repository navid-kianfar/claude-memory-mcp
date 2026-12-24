"""Leaf constants shared across layers.

These live outside `services` on purpose. `context` and the `sync` CLI need the
filenames below, and importing them from a service pulls in the whole
`memory_mcp.services` package - which imports `memory_service`, which imports
`context`. That cycle crashed `memory-mcp sync` on import. Keeping the names in
a dependency-free module makes the cycle impossible to reintroduce.
"""

from memory_mcp.models import MemoryCategory

# Portable per-project DuckDB file, committed alongside a project's source.
PORTABLE_DB_NAME = ".memory-mcp.duckdb"

# Git-committable snapshot directory written by `memory-mcp sync export`.
# Named for every harness, not one vendor: ZCode, Codex and OpenCode read the
# same folder (task: 89bd7647). The legacy name is a READ-ONLY fallback so a
# teammate's older clone (or a git pull mid-migration) still reads; the rename
# to the new name happens once, in ProjectService.migrate_snapshot_dir.
SNAPSHOT_DIRNAME = ".agent-memory"
LEGACY_SNAPSHOT_DIRNAME = ".claude-memory"

# Snapshot manifest. Carries `project_id`, the project's stable identity: it is
# committed with the repo, so the project survives a move, a rename, and a
# teammate's clone.
#
# It stays JSON on purpose, even though the memories themselves moved into
# DuckDB. `context.detect_project_from_cwd` reads it on every project detection
# in the daemon; making that hot path open a DuckDB file (and take its lock)
# to answer "which project is this folder?" would be a real regression. It is
# ~300 bytes, does not grow, and conflicts visibly line by line.
MANIFEST_NAME = "manifest.json"

# The memory snapshot itself: one DuckDB file inside SNAPSHOT_DIRNAME, replacing
# the per-category JSON that was rewritten in full every session (kalagh reached
# 1.1M of it). Binary to git, which is why the merge driver below exists.
SNAPSHOT_DB_NAME = "memory.duckdb"

# Bumped when the snapshot's own tables change. A snapshot stamped NEWER than
# the reader supports is refused with a message, never half-imported.
# 2: every date is UTC. Version 1 held the writing machine's local time.
SNAPSHOT_SCHEMA_VERSION = 2
SNAPSHOT_UTC_VERSION = 2

# DuckDB's default 256KB blocks give a ~525KB floor for an empty database, which
# would make the committed snapshot bigger than the JSON it replaces. 16KB blocks
# (the minimum) put a real project's snapshot in the tens of KB. Only applied at
# CREATE; readers take the block size from the file header.
SNAPSHOT_BLOCK_SIZE = 16384

# The git merge driver that reconciles two snapshot databases with SQL.
# `memory-mcp-setup` registers the driver machine-wide under this name, and every
# export writes SNAPSHOT_DIRNAME/.gitattributes pointing the snapshot at it - so
# a clone that has memory-mcp installed merges, and one that does not gets an
# ordinary binary conflict instead of a silent overwrite.
#
# Renamed from claude-memory-snapshot with the snapshot folder (2026-11-02, user
# decision: it is OUR driver, registered by OUR setup on every install and
# update, and nothing else consumes it). setup_merge_driver retires the legacy
# keys from ~/.gitconfig on the same run, so the rename breaks nothing.
MERGE_DRIVER_NAME = "agent-memory-snapshot"
LEGACY_MERGE_DRIVER_NAME = "claude-memory-snapshot"
GITATTRIBUTES_NAME = ".gitattributes"

# Categories carried by the snapshot. `session` is device-local; `staging` is
# working state that leaves with its task, and committing it would churn the
# binary snapshot on every note.
_UNSYNCED_CATEGORIES = frozenset({MemoryCategory.SESSION, MemoryCategory.STAGING})
SYNC_CATEGORIES = [c.value for c in MemoryCategory if c not in _UNSYNCED_CATEGORIES]

# asoode's hosted service - the right answer for ~90% of installs, so these are
# defaults rather than required configuration. An on-premise site overrides them
# (MEMORY_MCP_ASOODE_*_URL, or the Integrations screen); nothing reads these
# names directly except `asoode.get_endpoints`, which applies that precedence.
ASOODE_DEFAULT_APP_URL = "https://app.asoode.com"
ASOODE_DEFAULT_API_URL = "https://api.asoode.com"
ASOODE_DEFAULT_SOCKET_URL = "https://socket.asoode.com"


# Which harness is calling. Hook commands set MEMORY_MCP_HARNESS and the scripts
# forward it as `harness`; MCP configs send it as the X-Memory-Harness header.
# Absent or unknown means Claude Code: every install before this field existed
# was Claude's, and its wording is the one that must not change.
HARNESS_CLAUDE = "claude"
HARNESS_ZCODE = "zcode"
HARNESS_DEEPSEEK = "deepseek"
KNOWN_HARNESSES = frozenset({HARNESS_CLAUDE, HARNESS_ZCODE, HARNESS_DEEPSEEK})
HARNESS_HEADER = "x-memory-harness"


def normalize_harness(value: str | None) -> str:
    """The harness name the guidance is worded for; Claude when unknown."""
    name = (value or "").strip().lower()
    return name if name in KNOWN_HARNESSES else HARNESS_CLAUDE

# Service names the installer registers the daemon under. Error messages that
# tell a user how to stop the daemon read them from here, so the command they
# print always names the service setup actually installed.
LAUNCHD_LABEL = "com.claude-memory-mcp.daemon"
SYSTEMD_UNIT = "memory-mcp.service"
