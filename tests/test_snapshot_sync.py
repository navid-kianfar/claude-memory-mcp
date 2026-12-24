"""`memory-mcp sync export|import` against the DuckDB snapshot.

These drive the real CLI functions with the daemon's HTTP layer replaced by a
direct call into a real Container - so the whole path runs: folder I/O, the
snapshot file format, SyncService, and the project DuckDB underneath.

The migration tests are the important ones. On a machine that has just cloned a
repo and not yet imported, `.agent-memory/*.json` is the ONLY copy of that
project's rules and decisions. A migration that deletes its source after a
truncated write is unrecoverable, so "it refuses to delete" is tested as
carefully as "it deletes".
"""

import json

import pytest

from memory_mcp import sync_cli
from memory_mcp.constants import (
    GITATTRIBUTES_NAME, MANIFEST_NAME, SNAPSHOT_DB_NAME, SNAPSHOT_DIRNAME,
)
from memory_mcp.container import Container
from memory_mcp.db.connection import get_connection
from memory_mcp.db.snapshot import read_snapshot, write_snapshot
from memory_mcp.models import MemoryCategory, StoreMemoryRequest


@pytest.fixture
def container():
    return Container()


@pytest.fixture
def fake_daemon(container, monkeypatch):
    """Route sync_cli's HTTP calls straight into a Container.

    The CLI and the daemon are two processes in real life precisely because the
    daemon owns the project DuckDB's write lock. In a test there is one process,
    so the transport is the only thing worth faking - the routes' logic is the
    thing under test and runs for real.
    """
    def _claimed_slug(payload):
        """What /api/hook/claim does: match the folder to a registered project.

        By committed uid first, then by bound path - the same order the real
        route uses, and the reason a moved folder rebinds instead of registering
        a duplicate.
        """
        uid = payload.get("project_id")
        if uid:
            project = container.project_repo.get_by_uid(uid)
            if project:
                return project.slug
        cwd = str(payload.get("cwd") or "")
        for project in container.project_repo.list_all():
            if project.project_path and cwd.startswith(project.project_path):
                return project.slug
        return payload.get("slug")

    def _daemon(path, method="GET", payload=None):
        if path == "/api/hook/claim":
            return {"action": "existing", "slug": _claimed_slug(payload)}
        if path.endswith("/sync-export"):
            slug = path.split("/")[3]
            payload = container.sync_service.build_full_snapshot(slug)
            payload["links"] = sync_cli._manifest_links(
                container.task_bridge.manifest_links(slug)
            )
            return payload
        if path.endswith("/asoode/link-proposals"):
            slug = path.split("/")[3]
            return {"proposals": container.task_bridge.set_link_proposals(
                slug, sync_cli._manifest_links(payload["links"]),
            )}
        if path.endswith("/sync-import"):
            slug = path.split("/")[3]
            result = container.sync_service.apply_snapshot(
                slug, payload["categories"], payload["reconcile"],
                provenance=payload.get("provenance"),
                tombstones=payload.get("tombstones"),
            )
            return {"status": "ok", **result}
        if path.endswith("/branch-marks/merged"):
            slug = path.split("/")[3]
            return {"status": "ok", **container.sync_service.clear_merged_branches(
                slug, payload["branches"],
            )}
        if path.endswith("/branch-marks"):
            return container.sync_service.branch_marks(path.split("/")[3])
        if path.endswith("/worktrees"):
            slug = path.split("/")[3]
            return {"status": "ok", **container.sync_service.register_worktree(
                slug, payload["path"], payload["branch"],
            )}
        raise AssertionError(f"unexpected daemon call: {method} {path}")

    monkeypatch.setattr(sync_cli, "_daemon", _daemon)
    return _daemon


def _project(container, slug, path):
    container.project_repo.register(
        slug, slug, project_path=str(path), project_uid=f"uid-{slug}",
    )
    get_connection(slug).close()
    return slug


def _store(container, project, category, title, content):
    return container.memory_service.store(
        StoreMemoryRequest(
            project=project, category=MemoryCategory(category),
            title=title, content=content,
        )
    )


def _snap(repo):
    return repo / SNAPSHOT_DIRNAME


def _write_legacy_json(repo, categories):
    """Lay down a pre-DuckDB snapshot, the way every project on disk has one."""
    snap = _snap(repo)
    snap.mkdir(parents=True, exist_ok=True)
    for category, items in categories.items():
        (snap / f"{category}.json").write_text(json.dumps(items, indent=2))
    (snap / MANIFEST_NAME).write_text(json.dumps({
        "version": 1, "project_id": "uid-legacy", "slug": "legacy",
        "categories": sorted(categories),
    }))
    return snap


def _clone_snapshot(src_repo, dst_repo):
    """Copy a committed snapshot into another checkout, as `git clone` would.

    The manifest's `project_id` is dropped on the way: in real life the two
    checkouts are on different machines with separate registries, but here one
    registry holds both, and leaving the uid in would make the claim resolve the
    clone back to the SOURCE project - which is correct behaviour (identity
    travels with the repo) and would test nothing.
    """
    dst = dst_repo / SNAPSHOT_DIRNAME
    dst.mkdir(parents=True, exist_ok=True)
    (dst / SNAPSHOT_DB_NAME).write_bytes(
        (src_repo / SNAPSHOT_DIRNAME / SNAPSHOT_DB_NAME).read_bytes()
    )
    manifest = json.loads(
        (src_repo / SNAPSHOT_DIRNAME / MANIFEST_NAME).read_text()
    )
    manifest.pop("project_id", None)
    (dst / MANIFEST_NAME).write_text(json.dumps(manifest))
    return dst


def _legacy_memory(mid, category, title, content, updated="2026-01-01T10:00:00"):
    return {
        "id": mid, "category": category, "title": title, "content": content,
        "summary": None, "tags": ["t"], "metadata": None, "status": "active",
        "priority": 2, "source": "user", "related_ids": [], "entities": [],
        "expires_at": None, "created_at": "2026-01-01T09:00:00",
        "updated_at": updated, "created_by": None,
        "approval_status": "approved", "approved_by": None, "approved_at": None,
    }


class TestExport:
    def test_writes_the_database_manifest_and_gitattributes(
        self, container, fake_daemon, tmp_path,
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "expo", repo)
        _store(container, slug, "mandatory_rules", "R1", "always do this")

        sync_cli._export(str(repo))

        snap = _snap(repo)
        assert (snap / SNAPSHOT_DB_NAME).is_file()
        assert (snap / MANIFEST_NAME).is_file()
        # The .gitattributes is what points git at the merge driver. Without it
        # the driver is registered and never used, and a pull takes one side.
        text = (snap / GITATTRIBUTES_NAME).read_text()
        assert f"{SNAPSHOT_DB_NAME} merge=agent-memory-snapshot" in text

        manifest = json.loads((snap / MANIFEST_NAME).read_text())
        assert manifest["snapshot"] == SNAPSHOT_DB_NAME
        assert manifest["project_id"] == "uid-expo"
        # It would differ on every machine and conflict on every pull.
        assert "exported_at" not in manifest

    def test_an_unchanged_store_leaves_every_file_untouched(
        self, container, fake_daemon, tmp_path,
    ):
        """An export runs before each commit; rewriting equal content would
        leave the tree modified straight after it."""
        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "same", repo)
        _store(container, slug, "mandatory_rules", "R1", "always do this")
        doomed = _store(container, slug, "decision", "D1", "we chose duckdb")
        container.memory_service.delete(slug, doomed.id, hard=True)
        sync_cli._export(str(repo))
        before = {p.name: p.read_bytes() for p in _snap(repo).iterdir()}

        sync_cli._export(str(repo))

        assert {p.name: p.read_bytes() for p in _snap(repo).iterdir()} == before

    def test_any_change_is_exported(self, container, fake_daemon, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "moved", repo)
        kept = _store(container, slug, "decision", "D1", "we chose duckdb")
        sync_cli._export(str(repo))

        _store(container, slug, "mandatory_rules", "R1", "always do this")
        sync_cli._export(str(repo))
        assert "mandatory_rules" in read_snapshot(_snap(repo) / SNAPSHOT_DB_NAME)["categories"]

        container.memory_service.delete(slug, kept.id, hard=True)
        sync_cli._export(str(repo))
        back = read_snapshot(_snap(repo) / SNAPSHOT_DB_NAME)
        assert "decision" not in back["categories"]
        assert [t["memory_id"] for t in back["tombstones"]] == [kept.id]

    def test_no_json_category_files_are_written(
        self, container, fake_daemon, tmp_path,
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "nojson", repo)
        _store(container, slug, "decision", "D1", "we chose duckdb")

        sync_cli._export(str(repo))

        assert not list(_snap(repo).glob("decision.json"))
        # The whole snapshot folder: the database, the identity manifest, and
        # the two sidecars that make git treat the database correctly.
        assert sorted(p.name for p in _snap(repo).iterdir()) == [
            GITATTRIBUTES_NAME, ".gitignore", MANIFEST_NAME, SNAPSHOT_DB_NAME,
        ]


def _bind(slug, wp, label, paths=None, *, is_default=False):
    from memory_mcp.db.registry import upsert_project_link

    return upsert_project_link(
        slug, base_url="https://api.asoode.com", remote_project_id="p1",
        remote_work_package_id=wp, label=label, is_default=is_default,
        default_list_id="l1", state_list_map={"todo": "l1"}, match_paths=paths,
    )


class TestManifestLinks:
    """The user's instruction: store the path->board bindings in the JSON, so a
    clone knows where tasks land and the mapping is reviewable in git - without
    ever binding a board on its own."""

    def test_export_writes_version_3_with_the_bindings_and_no_credential(
        self, container, fake_daemon, tmp_path,
    ):
        from memory_mcp.db.registry import set_credential

        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "bound", repo)
        _bind(slug, "wp-main", "Main", is_default=True)
        _bind(slug, "wp-ui", "UI", ["frontend/**"])
        set_credential("https://api.asoode.com", "asoode_pat_NEVER_IN_GIT")

        sync_cli._export(str(repo))

        text = (_snap(repo) / MANIFEST_NAME).read_text()
        manifest = json.loads(text)
        assert manifest["version"] == 3
        assert manifest["links"] == [
            {"provider": "asoode", "base_url": "https://api.asoode.com",
             "remote_project_id": "p1", "remote_work_package_id": "wp-main",
             "label": "Main", "is_default": True, "match_paths": []},
            {"provider": "asoode", "base_url": "https://api.asoode.com",
             "remote_project_id": "p1", "remote_work_package_id": "wp-ui",
             "label": "UI", "is_default": False, "match_paths": ["frontend"]},
        ]
        assert "NEVER_IN_GIT" not in text

    def test_the_daemon_route_carries_links_without_a_pat(self, tmp_path):
        from memory_mcp.container import container as live
        from memory_mcp.db.registry import set_credential
        from memory_mcp.web import routes

        live.project_service.init_project("route-links", "Route Links")
        _bind("route-links", "wp-main", "Main", ["src"], is_default=True)
        set_credential("https://api.asoode.com", "asoode_pat_NEVER_IN_GIT")

        payload = routes._sync_export({"slug": "route-links"}, {}, {})

        assert payload["links"][0]["match_paths"] == ["src"]
        assert "NEVER_IN_GIT" not in json.dumps(payload)
        assert "id" not in payload["links"][0]

    def test_a_version_3_manifest_is_still_read_for_identity(
        self, container, fake_daemon, tmp_path,
    ):
        from memory_mcp.context import detect_project_from_cwd

        repo = tmp_path / "repo"
        (repo / "apps" / "api").mkdir(parents=True)
        slug = _project(container, "ident", repo)
        _bind(slug, "wp-main", "Main", ["apps/api"], is_default=True)
        sync_cli._export(str(repo))
        # Registered under a path that no longer matches: only the manifest's
        # project_id can answer "which project is this folder?".
        container.project_repo.update_project_path(slug, str(tmp_path / "moved-away"))

        assert json.loads((_snap(repo) / MANIFEST_NAME).read_text())["version"] == 3
        assert detect_project_from_cwd(str(repo / "apps" / "api")) == slug

    def test_importing_bindings_links_nothing_and_says_what_is_pending(
        self, container, fake_daemon, tmp_path, capsys,
    ):
        from memory_mcp.db.registry import get_project_links

        repo = tmp_path / "repo"
        repo.mkdir()
        src = _project(container, "team", repo)
        _store(container, src, "decision", "D1", "bindings travel")
        _bind(src, "wp-main", "Main", is_default=True)
        _bind(src, "wp-ui", "UI", ["frontend"])
        sync_cli._export(str(repo))

        clone = tmp_path / "clone"
        clone.mkdir()
        _clone_snapshot(repo, clone)
        dst = _project(container, "teammate", clone)
        capsys.readouterr()

        sync_cli._import(str(clone))

        assert get_project_links(dst) == [], "a manifest never binds a board"
        statuses = [p["status"] for p in container.task_bridge.link_proposals(dst)]
        assert statuses == ["unlinked", "unlinked"]
        assert (
            "[Memory MCP] 2 path->board bindings in .agent-memory/ are not applied. "
            "Review with memory_asoode_links."
        ) in capsys.readouterr().out

    def test_a_teammate_with_no_boards_does_not_erase_the_committed_bindings(
        self, container, fake_daemon, tmp_path,
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        src = _project(container, "origin", repo)
        _bind(src, "wp-ui", "UI", ["frontend"], is_default=True)
        sync_cli._export(str(repo))

        clone = tmp_path / "clone"
        clone.mkdir()
        _clone_snapshot(repo, clone)
        _project(container, "unbound", clone)
        sync_cli._import(str(clone))   # SessionStart
        sync_cli._export(str(clone))   # Stop

        links = json.loads((_snap(clone) / MANIFEST_NAME).read_text())["links"]
        assert [l["remote_work_package_id"] for l in links] == ["wp-ui"]
        assert links[0]["match_paths"] == ["frontend"]

    def test_an_older_daemon_sending_no_links_keeps_what_the_file_has(
        self, container, fake_daemon, tmp_path, monkeypatch,
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "older", repo)
        _bind(slug, "wp-ui", "UI", ["frontend"], is_default=True)
        sync_cli._export(str(repo))

        def _old_daemon(path, method="GET", payload=None):
            answer = fake_daemon(path, method, payload)
            if path.endswith("/sync-export"):
                answer.pop("links")
            return answer

        monkeypatch.setattr(sync_cli, "_daemon", _old_daemon)
        sync_cli._export(str(repo))

        links = json.loads((_snap(repo) / MANIFEST_NAME).read_text())["links"]
        assert links[0]["match_paths"] == ["frontend"]

    def test_a_daemon_without_the_proposals_route_costs_only_the_notice(
        self, container, fake_daemon, tmp_path, monkeypatch, capsys,
    ):
        import urllib.error

        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "no-route", repo)
        _store(container, slug, "decision", "D1", "still imported")
        link = _bind(slug, "wp-ui", "UI", ["frontend"], is_default=True)
        sync_cli._export(str(repo))
        from memory_mcp.db.registry import delete_project_link

        # Unlinked here, so a daemon WITH the route would print the notice.
        delete_project_link(link["id"])

        def _older(path, method="GET", payload=None):
            if path.endswith("/link-proposals"):
                raise urllib.error.HTTPError(path, 404, "Not Found", None, None)
            return fake_daemon(path, method, payload)

        monkeypatch.setattr(sync_cli, "_daemon", _older)
        capsys.readouterr()
        sync_cli._import(str(repo))

        assert "path->board" not in capsys.readouterr().out


class TestRoundTrip:
    def test_export_then_import_into_a_fresh_project_loses_nothing(
        self, container, fake_daemon, tmp_path,
    ):
        """The whole point of the snapshot: everything reaches the other machine."""
        repo = tmp_path / "repo"
        repo.mkdir()
        src = _project(container, "src", repo)
        rule = _store(container, src, "mandatory_rules", "R1", "always do this")
        forbidden = _store(container, src, "forbidden_rules", "F1", "never do that")
        decision = _store(container, src, "decision", "D1", "we chose duckdb")
        arch = _store(container, src, "architecture", "A1", "the daemon owns the lock")

        sync_cli._export(str(repo))

        # A second clone of the same repo folder, with an empty store.
        clone = tmp_path / "clone"
        clone.mkdir()
        _clone_snapshot(repo, clone)
        dst = _project(container, "dst", clone)

        sync_cli._import(str(clone))

        for original in (rule, forbidden, decision, arch):
            copied = container.memory_repo.get_by_id(dst, original.id)
            assert copied is not None, f"{original.title} did not survive"
            assert copied.title == original.title
            assert copied.content == original.content
            assert copied.category == original.category
            assert copied.priority == original.priority
        assert container.rules_service.get_rules(dst).total == 2

    def test_provenance_travels_with_the_memories(
        self, container, fake_daemon, tmp_path,
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        src = _project(container, "psrc", repo)
        memory = _store(container, src, "decision", "D1", "we chose duckdb")
        sync_cli._export(str(repo))

        clone = tmp_path / "pclone"
        clone.mkdir()
        _clone_snapshot(repo, clone)
        dst = _project(container, "pdst", clone)

        sync_cli._import(str(clone))

        entries = container.provenance_repo.for_memory(dst, memory.id)
        assert [e.operation for e in entries].count("create") >= 1

    def test_a_second_import_adds_nothing(self, container, fake_daemon, tmp_path):
        """Idempotence: the SessionStart hook runs this on every session."""
        repo = tmp_path / "repo"
        repo.mkdir()
        src = _project(container, "idem", repo)
        _store(container, src, "mandatory_rules", "R1", "always")
        sync_cli._export(str(repo))

        before = len(container.provenance_repo.all_for_project(src))
        sync_cli._import(str(repo))
        sync_cli._import(str(repo))

        assert len(container.provenance_repo.all_for_project(src)) == before
        assert container.rules_service.get_rules(src).total == 1


class TestExportAfterAPull:
    """`git pull` replaces the file in the middle of a session, and only session
    start used to import it: the next export wrote the store over the top and the
    colleague's memories were gone from the next commit."""

    @pytest.fixture
    def pulled(self, container, fake_daemon, tmp_path):
        """A project whose file is then rewritten as a pull would leave it."""
        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "pull", repo)
        mine = _store(container, slug, "decision", "Mine", "we chose duckdb")
        sync_cli._export(str(repo))
        path = _snap(repo) / SNAPSHOT_DB_NAME

        def pull(change):
            held = read_snapshot(path)
            change(held)
            write_snapshot(
                path, project_id=held["meta"]["project_id"], slug=slug,
                categories=held["categories"], provenance=held["provenance"],
                tombstones=held["tombstones"],
            )

        return repo, slug, mine, path, pull

    def test_a_colleagues_new_memory_reaches_the_store_and_stays_in_the_file(
        self, container, pulled,
    ):
        repo, slug, mine, path, pull = pulled
        pull(lambda held: held["categories"].setdefault("mandatory_rules", []).append(
            _legacy_memory("theirs", "mandatory_rules", "Theirs", "review first")))
        later = _store(container, slug, "decision", "Later", "stored after the pull")

        sync_cli._export(str(repo))

        assert container.memory_repo.get_by_id(slug, "theirs") is not None
        assert sync_cli._ids(read_snapshot(path)["categories"]) == {
            mine.id, later.id, "theirs",
        }

    def test_an_edit_older_than_our_import_still_arrives(self, container, pulled):
        """An imported row keeps its own date. Stamped with the import time, our
        old copy would look newer than an edit made before we imported it."""
        repo, slug, _, path, pull = pulled
        theirs = _legacy_memory("theirs", "decision", "Theirs", "v1", "2026-01-01T10:00:00")
        pull(lambda held: held["categories"]["decision"].append(theirs))
        sync_cli._export(str(repo))

        def edit(held):
            row = next(m for m in held["categories"]["decision"] if m["id"] == "theirs")
            row.update(content="v2", updated_at="2026-01-01T10:05:00")
        pull(edit)
        sync_cli._export(str(repo))

        assert container.memory_repo.get_by_id(slug, "theirs").content == "v2"

    def test_importing_leaves_the_pulled_file_as_it_was_committed(self, container, pulled):
        """Otherwise every pull ends with an uncommitted snapshot."""
        repo, slug, mine, path, pull = pulled

        def change(held):
            held["categories"]["decision"][0]["updated_at"] = "2099-01-01T00:00:00"
            held["categories"]["decision"].append(
                _legacy_memory("theirs", "decision", "Theirs", "x"))
        pull(change)
        before = path.read_bytes()

        sync_cli._import(str(repo))
        sync_cli._export(str(repo))

        assert path.read_bytes() == before

    def test_a_colleagues_newer_edit_wins(self, container, pulled):
        repo, slug, mine, path, pull = pulled
        pull(lambda held: held["categories"]["decision"][0].update(
            content="we moved to sqlite", updated_at="2099-01-01T00:00:00"))

        sync_cli._export(str(repo))

        assert container.memory_repo.get_by_id(slug, mine.id).content == "we moved to sqlite"
        assert read_snapshot(path)["categories"]["decision"][0]["content"] == "we moved to sqlite"

    def test_a_colleagues_delete_is_not_undone(self, container, pulled):
        repo, slug, mine, path, pull = pulled

        def delete(held):
            held["categories"].clear()
            held["tombstones"].append({
                "memory_id": mine.id, "category": "decision", "title": "Mine",
                "deleted_at": "2099-01-01T00:00:00", "actor": "colleague"})
        pull(delete)

        sync_cli._export(str(repo))

        assert container.memory_repo.get_by_id(slug, mine.id) is None
        assert read_snapshot(path)["categories"] == {}

    def test_a_stale_file_changes_nothing_here(self, container, pulled):
        """The usual export: the store moved on, the file is simply older."""
        repo, slug, mine, path, pull = pulled
        container.memory_service.delete(slug, mine.id, hard=True)

        sync_cli._export(str(repo))

        assert container.memory_repo.get_by_id(slug, mine.id) is None
        assert read_snapshot(path)["categories"] == {}

    def test_a_failed_import_leaves_the_pulled_file_alone(
        self, pulled, fake_daemon, monkeypatch,
    ):
        repo, _, _, path, pull = pulled
        pull(lambda held: held["categories"].setdefault("decision", []).append(
            _legacy_memory("theirs", "decision", "Theirs", "x")))
        before = path.read_bytes()

        def broken(url, method="GET", payload=None):
            if url.endswith("/sync-import"):
                raise OSError("daemon went away")
            return fake_daemon(url, method, payload)
        monkeypatch.setattr(sync_cli, "_daemon", broken)

        with pytest.raises(OSError):
            sync_cli._export(str(repo))
        assert path.read_bytes() == before

    def test_a_snapshot_from_a_newer_version_is_not_overwritten(
        self, pulled, monkeypatch,
    ):
        repo, _, _, path, pull = pulled
        before = path.read_bytes()
        monkeypatch.setattr("memory_mcp.db.snapshot.SNAPSHOT_SCHEMA_VERSION", 0)

        sync_cli._export(str(repo))

        assert path.read_bytes() == before


class TestJsonMigration:
    def test_json_only_is_imported_written_and_then_deleted(
        self, container, fake_daemon, tmp_path,
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "legacy", repo)
        _write_legacy_json(repo, {
            "mandatory_rules": [
                _legacy_memory("r1", "mandatory_rules", "R1", "always do this"),
            ],
            "decision": [
                _legacy_memory("d1", "decision", "D1", "we chose duckdb"),
            ],
        })

        sync_cli._import(str(repo))

        # 1. the rows reached the store
        assert container.memory_repo.get_by_id(slug, "r1").title == "R1"
        assert container.memory_repo.get_by_id(slug, "d1").title == "D1"
        # 2. the database exists and holds them
        snapshot = read_snapshot(_snap(repo) / SNAPSHOT_DB_NAME)
        assert {m["id"] for items in snapshot["categories"].values() for m in items} == {
            "r1", "d1",
        }
        # 3. and only then were the category JSON files removed. manifest.json
        #    is identity, not data, and deliberately stays (see the test below).
        assert [p.name for p in _snap(repo).glob("*.json")] == [MANIFEST_NAME]

    def test_the_manifest_is_kept_and_rewritten(
        self, container, fake_daemon, tmp_path,
    ):
        """manifest.json is identity, not data - it survives the migration.

        `context._uid_from_manifest` reads it on every project detection in the
        daemon; making that path open DuckDB to answer "which project is this
        folder?" would be a regression, so the one small JSON file stays.
        """
        repo = tmp_path / "repo"
        repo.mkdir()
        _project(container, "keepman", repo)
        _write_legacy_json(repo, {
            "decision": [_legacy_memory("d1", "decision", "D1", "x")],
        })

        sync_cli._import(str(repo))

        manifest = json.loads((_snap(repo) / MANIFEST_NAME).read_text())
        assert manifest["project_id"] == "uid-keepman"
        assert manifest["snapshot"] == SNAPSHOT_DB_NAME

    def test_json_is_kept_when_a_row_did_not_reach_the_database(
        self, container, fake_daemon, tmp_path, monkeypatch,
    ):
        """THE TEST THIS WHOLE TASK EXISTS FOR.

        A truncated write followed by an unlink destroys a project's history on
        a machine where the JSON was the only copy. The delete is gated on
        reading the rows back out and accounting for every id, so a snapshot
        that silently dropped one must leave the JSON exactly where it is.
        """
        repo = tmp_path / "repo"
        repo.mkdir()
        _project(container, "truncated", repo)
        _write_legacy_json(repo, {
            "mandatory_rules": [
                _legacy_memory("r1", "mandatory_rules", "R1", "always do this"),
                _legacy_memory("r2", "mandatory_rules", "R2", "also always this"),
            ],
        })

        real_write = sync_cli.write_snapshot

        def truncating_write(path, **kwargs):
            """Write only the first memory - a migration that lost a row."""
            categories = {
                c: items[:1] for c, items in (kwargs.pop("categories") or {}).items()
            }
            return real_write(path, categories=categories, **kwargs)

        monkeypatch.setattr(sync_cli, "write_snapshot", truncating_write)

        sync_cli._import(str(repo))

        # The JSON is still there, untouched, with BOTH rules in it.
        surviving = json.loads((_snap(repo) / "mandatory_rules.json").read_text())
        assert {m["id"] for m in surviving} == {"r1", "r2"}
        # ...and the database really is the truncated one, so this is not a
        # test that passes because nothing went wrong.
        snapshot = read_snapshot(_snap(repo) / SNAPSHOT_DB_NAME)
        assert {m["id"] for items in snapshot["categories"].values() for m in items} == {
            "r1",
        }

    def test_unparseable_json_blocks_the_delete(
        self, container, fake_daemon, tmp_path,
    ):
        """A file left with git conflict markers is not a file we can account for."""
        repo = tmp_path / "repo"
        repo.mkdir()
        _project(container, "conflicted", repo)
        snap = _write_legacy_json(repo, {
            "decision": [_legacy_memory("d1", "decision", "D1", "fine")],
        })
        (snap / "mandatory_rules.json").write_text(
            "<<<<<<< HEAD\n[]\n=======\n[]\n>>>>>>> theirs\n"
        )

        sync_cli._import(str(repo))

        assert (snap / "mandatory_rules.json").is_file()
        assert (snap / "decision.json").is_file()

    def test_both_present_prefers_the_database_and_folds_json_only_rows(
        self, container, fake_daemon, tmp_path,
    ):
        """Case 3: a DuckDB snapshot with stale JSON beside it.

        The database wins for anything both hold, but a memory that exists ONLY
        in the JSON is a memory this clone has never seen - dropping it to
        "prefer the database" is exactly the silent loss this work is about.
        """
        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "both", repo)
        snap = _snap(repo)
        snap.mkdir(parents=True, exist_ok=True)
        write_snapshot(
            snap / SNAPSHOT_DB_NAME, project_id="uid-both", slug=slug,
            categories={"decision": [
                _legacy_memory("d1", "decision", "From the database", "db copy"),
            ]},
        )
        (snap / MANIFEST_NAME).write_text(json.dumps({
            "version": 2, "project_id": "uid-both", "slug": slug,
        }))
        (snap / "decision.json").write_text(json.dumps([
            _legacy_memory("d1", "decision", "From the JSON", "json copy"),
            _legacy_memory("d2", "decision", "Only in the JSON", "json only"),
        ]))

        sync_cli._import(str(repo))

        assert container.memory_repo.get_by_id(slug, "d1").title == "From the database"
        assert container.memory_repo.get_by_id(slug, "d2").title == "Only in the JSON"
        assert not (snap / "decision.json").exists()

    def test_a_tombstoned_memory_is_not_resurrected_by_stale_json(
        self, container, fake_daemon, tmp_path,
    ):
        """The mirror image of the loss this task prevents.

        A memory somebody hard-deleted still sits in an old JSON file. Folding
        it back in would undo the delete, so a tombstoned id is accounted for
        without being re-added.
        """
        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "tomb", repo)
        snap = _snap(repo)
        snap.mkdir(parents=True, exist_ok=True)
        write_snapshot(
            snap / SNAPSHOT_DB_NAME, project_id="uid-tomb", slug=slug,
            categories={},
            tombstones=[{"memory_id": "d1", "category": "decision",
                         "title": "Deleted elsewhere",
                         "deleted_at": "2026-05-01T00:00:00", "actor": None}],
        )
        (snap / MANIFEST_NAME).write_text(json.dumps({
            "version": 2, "project_id": "uid-tomb", "slug": slug,
        }))
        (snap / "decision.json").write_text(json.dumps([
            _legacy_memory("d1", "decision", "Deleted elsewhere", "old copy"),
        ]))

        sync_cli._import(str(repo))

        assert container.memory_repo.get_by_id(slug, "d1") is None
        # It was accounted for by the tombstone, so the JSON could still go.
        assert not (snap / "decision.json").exists()


class TestSchemaVersionRefusal:
    def test_a_newer_snapshot_imports_nothing_at_all(
        self, container, fake_daemon, tmp_path, monkeypatch, capsys,
    ):
        """Refused whole, not applied in part. A half-imported rule set is worse
        than none: it looks like the project simply has fewer rules."""
        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "newer", repo)
        snap = _snap(repo)
        snap.mkdir(parents=True, exist_ok=True)
        write_snapshot(
            snap / SNAPSHOT_DB_NAME, project_id="uid-newer", slug=slug,
            categories={"mandatory_rules": [
                _legacy_memory("r1", "mandatory_rules", "R1", "always"),
            ]},
        )
        (snap / MANIFEST_NAME).write_text(json.dumps({
            "version": 2, "project_id": "uid-newer", "slug": slug,
        }))
        import duckdb

        conn = duckdb.connect()
        conn.execute(f"ATTACH '{snap / SNAPSHOT_DB_NAME}' AS s")
        conn.execute(
            "INSERT OR REPLACE INTO s.snapshot_meta VALUES ('schema_version', '99')"
        )
        conn.execute("CHECKPOINT s")
        conn.close()

        def _no_import(path, method="GET", payload=None):
            if path == "/api/hook/claim":
                return {"action": "existing", "slug": slug}
            if path.endswith("/branch-marks"):
                # A read about tasks, not an import - it runs regardless.
                return {"branches": []}
            raise AssertionError(f"nothing should have been imported: {path}")

        monkeypatch.setattr(sync_cli, "_daemon", _no_import)

        sync_cli._import(str(repo))

        assert container.memory_repo.get_by_id(slug, "r1") is None
        assert "newer memory-mcp" in capsys.readouterr().out


def _write_portable(repo, rows):
    """An old-style `<repo>/.memory-mcp.duckdb`: a full project database."""
    import duckdb

    from memory_mcp.constants import PORTABLE_DB_NAME
    from memory_mcp.db.schema import create_schema

    path = repo / PORTABLE_DB_NAME
    conn = duckdb.connect(str(path))
    try:
        create_schema(conn)
        for mid, category, title, status in rows:
            conn.execute(
                "INSERT INTO memories (id, category, title, content, status) "
                "VALUES (?, ?, ?, ?, ?)",
                [mid, category, title, f"{title} body", status],
            )
    finally:
        conn.close()
    return path


class TestLegacyPortableCarryOver:
    """A project that moved to `.agent-memory/` started with an empty store, so
    its earlier memories lived only in the old `.memory-mcp.duckdb`."""

    def test_import_carries_active_old_memories_into_the_project(
        self, container, fake_daemon, tmp_path,
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "carry", repo)
        _store(container, slug, "decision", "New", "made after the move")
        sync_cli._export(str(repo))
        _write_portable(repo, [
            ("old-rule", "mandatory_rules", "Old rule", "active"),
            ("old-dec", "decision", "Old decision", "active"),
            ("gone", "decision", "Archived", "archived"),
        ])

        sync_cli._import(str(repo))

        assert container.memory_repo.get_by_id(slug, "old-rule") is not None
        assert container.memory_repo.get_by_id(slug, "old-dec") is not None
        assert container.memory_repo.get_by_id(slug, "gone") is None
        assert container.rules_service.get_rules(slug).total == 1

        before = len(container.provenance_repo.all_for_project(slug))
        sync_cli._import(str(repo))
        assert len(container.provenance_repo.all_for_project(slug)) == before

    def test_a_memory_deleted_since_is_not_brought_back(
        self, container, fake_daemon, tmp_path,
    ):
        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "carrydel", repo)
        sync_cli._export(str(repo))
        _write_portable(repo, [("old-dec", "decision", "Old decision", "active")])
        sync_cli._import(str(repo))
        container.memory_service.delete(slug, "old-dec", hard=True)

        sync_cli._import(str(repo))

        assert container.memory_repo.get_by_id(slug, "old-dec") is None


class TestMemorySyncOnSnapshotProjects:
    def test_it_does_not_repoint_a_snapshot_project(self, container, tmp_path):
        from memory_mcp.constants import PORTABLE_DB_NAME

        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, "nosync", repo)
        _write_portable(repo, [("x", "decision", "Old", "active")])
        central = container.project_repo.get(slug).db_path

        result = container.portable_service.sync(str(repo))

        assert result["action"] == "uses_agent_memory"
        assert "memory-mcp sync import" in result["message"]
        db_path = container.project_repo.get(slug).db_path
        assert db_path == central
        assert not db_path.endswith(PORTABLE_DB_NAME)

    def test_a_manifest_alone_is_enough(self, container, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        (repo / SNAPSHOT_DIRNAME).mkdir()
        (repo / SNAPSHOT_DIRNAME / MANIFEST_NAME).write_text("{}")
        _write_portable(repo, [("x", "decision", "Old", "active")])

        result = container.portable_service.sync(str(repo))

        assert result["action"] == "uses_agent_memory"

    @pytest.mark.parametrize("heal", ["memory_sync", "claim"])
    def test_an_earlier_repoint_is_undone(self, container, tmp_path, heal):
        repo = tmp_path / "repo"
        repo.mkdir()
        slug = _project(container, f"heal-{heal}".replace("_", "-"), repo)
        central = container.project_repo.get(slug).db_path
        portable = _write_portable(repo, [("x", "decision", "Old", "active")])
        # What the old memory_sync did.
        container.project_repo.update_db_path(slug, str(portable))

        if heal == "memory_sync":
            container.portable_service.sync(str(repo))
        else:
            container.project_service.claim_folder(
                str(repo), project_uid=f"uid-{slug}",
            )

        assert container.project_repo.get(slug).db_path == central
