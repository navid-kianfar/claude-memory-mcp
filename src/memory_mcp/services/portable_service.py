"""Portable service - attach, make portable, sync."""

import shutil
from pathlib import Path

import duckdb

from memory_mcp.config import settings
from memory_mcp.constants import MANIFEST_NAME, PORTABLE_DB_NAME, SNAPSHOT_DIRNAME
from memory_mcp.db.connection import (
    get_connection, invalidate_path_cache, release_database,
)
from memory_mcp.db.schema import create_hnsw_index, create_schema, install_vss
from memory_mcp.exceptions import ProjectNotFoundError
from memory_mcp.repositories import ProjectRepository
from memory_mcp.utils.text import slugify, validate_slug

__all__ = ["PortableService", "PORTABLE_DB_NAME", "restore_central_db"]


def restore_central_db(repo: ProjectRepository, project) -> str | None:
    """Point a `.agent-memory/` project back at its own store, if it was moved.

    The old `memory_sync` re-pointed a project's db_path at the committed
    `<folder>/.memory-mcp.duckdb`. For a project that syncs through
    `.agent-memory/` that file is a frozen pre-migration copy, and writing into
    it also dirties a tracked file. Returns the restored path, or None when the
    project was not affected.

    When the central file is missing, the portable one is copied there first,
    so nothing written since (tasks, sessions) is lost. When it exists, it is
    the newer store and is used as-is; `sync import` carries the portable
    file's memories across separately.
    """
    if not project or not project.project_uid or not project.db_path:
        return None
    current = Path(project.db_path)
    if current.name != PORTABLE_DB_NAME:
        return None
    central = settings.projects_dir / f"{project.slug}.duckdb"
    release_database(current)
    if not central.exists() and current.exists():
        settings.ensure_dirs()
        shutil.copy2(str(current), str(central))
    repo.update_db_path(project.slug, str(central))
    invalidate_path_cache(project.slug)
    return str(central)


class PortableService:
    """Attach existing projects, move DBs for git sharing, and sync on new machines."""

    def __init__(self, project_repo: ProjectRepository):
        self._repo = project_repo

    def attach(
        self,
        project_path: str,
        slug: str | None = None,
        display_name: str | None = None,
        description: str | None = None,
    ) -> dict:
        project_dir = Path(project_path).resolve()
        if not project_dir.is_dir():
            return {"error": f"Directory not found: {project_path}"}

        dir_name = project_dir.name
        if not slug:
            slug = slugify(dir_name)
        elif not validate_slug(slug):
            slug = slugify(slug)
        if not display_name:
            display_name = dir_name

        settings.ensure_dirs()

        portable_db = project_dir / PORTABLE_DB_NAME
        if portable_db.exists():
            self._repo.register(slug, display_name, description, db_path=str(portable_db))
            self._repo.update_db_path(slug, str(portable_db))
            invalidate_path_cache(slug)
            return {
                "status": "ok",
                "action": "attached_existing_db",
                "project": {
                    "slug": slug, "display_name": display_name,
                    "db_path": str(portable_db), "project_path": str(project_dir),
                },
                "message": f"Found existing .memory-mcp.duckdb. Attached as '{slug}'.",
            }

        project = self._repo.register(slug, display_name, description)
        conn = get_connection(slug)
        conn.close()

        return {
            "status": "ok",
            "action": "created_new",
            "project": {
                "slug": slug, "display_name": display_name,
                "db_path": project.db_path, "project_path": str(project_dir),
            },
            "message": f"Created new memory DB for '{slug}'.",
        }

    def make_portable(self, project: str, project_path: str) -> dict:
        project_dir = Path(project_path).resolve()
        if not project_dir.is_dir():
            return {"error": f"Directory not found: {project_path}"}

        project_info = self._repo.get(project)
        if not project_info:
            raise ProjectNotFoundError(f"Project '{project}' not found")

        current_db = Path(project_info.db_path)
        target_db = project_dir / PORTABLE_DB_NAME

        if current_db == target_db:
            return {
                "status": "ok",
                "action": "already_portable",
                "db_path": str(target_db),
                "message": "DB is already in the project directory.",
            }

        if current_db.exists():
            # Checkpoints the WAL into the file and drops this process's handle,
            # so the copy is complete and nothing keeps writing the old file.
            release_database(current_db)
            shutil.copy2(str(current_db), str(target_db))
            backup_path = settings.backups_dir / f"{project}_pre-portable.duckdb"
            shutil.move(str(current_db), str(backup_path))
            backup_str = str(backup_path)
        else:
            conn = duckdb.connect(str(target_db))
            try:
                create_schema(conn)
                create_hnsw_index(conn)
            finally:
                conn.close()
            backup_str = None

        self._repo.update_db_path(project, str(target_db))
        invalidate_path_cache(project)

        gitignore_path = project_dir / ".gitignore"
        wal_entry = "*.duckdb.wal"
        gitignore_hint = None
        if not gitignore_path.exists() or wal_entry not in gitignore_path.read_text():
            gitignore_hint = f"Add '{wal_entry}' to .gitignore"

        return {
            "status": "ok",
            "action": "moved_to_project",
            "db_path": str(target_db),
            "backup": backup_str,
            "gitignore_hint": gitignore_hint,
            "message": f"DB moved to {target_db}. Commit .memory-mcp.duckdb to git.",
        }

    def _snapshot_project(self, project_dir: Path):
        """The project this folder syncs through `.agent-memory/`, if any.

        Two signals, because the daemon may not be allowed to read the folder
        (macOS privacy rules): a registered project with a uid bound to this
        path - only the snapshot claim sets one - or the committed manifest.
        """
        for project in self._repo.list_all():
            if project.project_uid and project.project_path and (
                Path(project.project_path).resolve() == project_dir
            ):
                return project, True
        try:
            has_manifest = (project_dir / SNAPSHOT_DIRNAME / MANIFEST_NAME).is_file()
        except OSError:
            has_manifest = False
        return None, has_manifest

    def sync(self, project_path: str, slug: str | None = None) -> dict:
        project_dir = Path(project_path).resolve()
        portable_db = project_dir / PORTABLE_DB_NAME

        # A folder with `.agent-memory/` syncs through that snapshot, which the
        # SessionStart hook imports. This tool used to re-point the project at a
        # leftover `.memory-mcp.duckdb` here, so the daemon then served (and
        # wrote) months-old memory. Change nothing, and undo that if it happened.
        project, uses_snapshot = self._snapshot_project(project_dir)
        if uses_snapshot:
            restored = restore_central_db(self._repo, project) if project else None
            return {
                "status": "ok",
                "action": "uses_agent_memory",
                "project": project.slug if project else None,
                "restored_db_path": restored,
                "message": (
                    "This folder syncs through .agent-memory/, not "
                    f"{PORTABLE_DB_NAME}. Nothing to do here: the SessionStart hook "
                    "imports it. After a git pull mid-session, run "
                    "`memory-mcp sync import` in the project folder."
                    + (f" The project was pointed at {PORTABLE_DB_NAME}; it now "
                       f"uses its own store again ({restored})." if restored else "")
                ),
            }

        if not portable_db.exists():
            return {"error": f"No .memory-mcp.duckdb found in {project_path}"}

        if not slug:
            slug = slugify(project_dir.name)

        settings.ensure_dirs()
        self._repo.register(slug, project_dir.name)
        self._repo.update_db_path(slug, str(portable_db))
        invalidate_path_cache(slug)

        try:
            test_conn = duckdb.connect(str(portable_db))
            try:
                install_vss(test_conn)
                count = test_conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
            finally:
                test_conn.close()
        except Exception as e:
            return {"error": f"DB exists but failed to open: {e}"}

        return {
            "status": "ok",
            "action": "synced",
            "project": {
                "slug": slug, "display_name": project_dir.name,
                "db_path": str(portable_db),
            },
            "memories_count": count,
            "message": f"Synced '{slug}' from portable DB ({count} memories).",
        }
