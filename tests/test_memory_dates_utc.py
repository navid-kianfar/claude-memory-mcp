"""Memory dates mean the same instant on every machine.

Each step runs in its own process with its own TZ: DuckDB and Python both read
the timezone once per process, and the machine running the suite may be on UTC,
where none of these mistakes would show.
"""

import json
import os
import subprocess
import sys
import textwrap

import pytest

_PRELUDE = """
import json, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from memory_mcp.config import settings
settings.ensure_dirs()
from memory_mcp import merge_review
from memory_mcp.container import Container
from memory_mcp.db import schema, snapshot
from memory_mcp.db.connection import get_connection
from memory_mcp.models import MemoryCategory, MemoryFilter, Pagination, StoreMemoryRequest
from memory_mcp.repositories.task_repository import _DONE_OPERATION

tmp = Path(sys.argv[1])
c = Container()

def memory(**over):
    return {
        "id": "m1", "category": "decision", "title": "T", "content": "C",
        "status": "active", "priority": 2, "source": "user",
        "created_at": "2026-07-01T10:00:00", "updated_at": "2026-07-01T10:00:00",
        "approval_status": "approved", **over,
    }

def write(path, version, *memories, **rest):
    snapshot.SNAPSHOT_SCHEMA_VERSION = version
    snapshot.write_snapshot(path, project_id="uid", slug="p",
                            categories={"decision": list(memories)}, **rest)
    snapshot.SNAPSHOT_SCHEMA_VERSION = 2

def share(path):
    held = c.sync_service.build_full_snapshot("p")
    snapshot.write_snapshot(path, project_id="uid", slug="p", categories=held["categories"],
                            provenance=held["provenance"], tombstones=held["tombstones"])

def receive(path):
    held = snapshot.read_snapshot(path)
    return c.sync_service.apply_snapshot("p", held["categories"], ["decision"],
        provenance=held["provenance"], tombstones=held["tombstones"])

def project():
    c.project_repo.register("p", "p", project_uid="uid")
    get_connection("p").close()

def store(title="T", content="C"):
    return c.memory_service.store(StoreMemoryRequest(
        project="p", category=MemoryCategory("decision"), title=title, content=content))

def before_utc(conn):
    # Marks the database as one the previous version wrote.
    conn.execute("DELETE FROM schema_version WHERE version >= 22")
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (21)")

def out(value):
    print("OUT" + json.dumps(value, default=str))
"""


@pytest.fixture
def on(tmp_path):
    """Run code on a machine: its own timezone and its own data folder."""

    def _on(zone, code):
        home = tmp_path / zone.replace("/", "_")
        home.mkdir(exist_ok=True)
        script = tmp_path / "step.py"
        script.write_text(_PRELUDE + textwrap.dedent(code))
        result = subprocess.run(
            [sys.executable, str(script), str(tmp_path)], capture_output=True, text=True,
            timeout=120, env={
                **os.environ, "TZ": zone, "MEMORY_MCP_DATA_DIR": str(home),
                "MEMORY_MCP_ASOODE_AUTO_MIRROR": "false",
            },
        )
        assert result.returncode == 0, result.stderr[-3000:]
        lines = [l for l in result.stdout.splitlines() if l.startswith("OUT")]
        return json.loads(lines[-1][3:]) if lines else None

    return _on


EAST, WEST = "Asia/Tokyo", "America/New_York"


def test_the_later_edit_wins_between_timezones(on):
    on(EAST, 'project(); store(); share(tmp / "s.duckdb")')
    on(WEST, """
        project(); receive(tmp / "s.duckdb")
        m = c.sync_service.build_snapshot("p")["decision"][0]
        c.memory_repo.update("p", m["id"], {"content": "edited later"})
        share(tmp / "s.duckdb")
    """)

    content = on(EAST, """
        receive(tmp / "s.duckdb")
        out(c.sync_service.build_snapshot("p")["decision"][0]["content"])
    """)

    assert content == "edited later"


@pytest.mark.parametrize("zone", [EAST, WEST])
def test_a_new_memory_is_dated_now_and_says_which_zone(on, zone):
    age, offsets = on(zone, """
        project(); m = store()
        trail = c.provenance_repo.for_memory("p", m.id)[0].created_at
        dates = [m.created_at, m.updated_at, trail]
        now = datetime.now(timezone.utc)
        out([max(abs((now - d).total_seconds()) for d in dates),
             [d.utcoffset().total_seconds() for d in dates]])
    """)

    assert age < 60
    assert offsets == [0, 0, 0]


@pytest.mark.parametrize("zone", [EAST, WEST])
def test_a_memory_expires_at_its_instant(on, zone):
    found = on(zone, """
        project()
        now = datetime.now(timezone.utc)
        for name, hours in (("gone", -1), ("alive", 1)):
            m = store(name)
            c.memory_repo.update("p", m.id, {"expires_at": now + timedelta(hours=hours)})
        held = c.memory_repo.list("p", MemoryFilter(), Pagination())
        out([m.title for m in (held[0] if isinstance(held, tuple) else held)])
    """)

    assert found == ["alive"]


def test_the_migration_converts_once_and_leaves_tasks_alone(on):
    result = on(WEST, """
        project(); store()
        def rows(conn):
            return [str(v) for v in conn.execute(
                "SELECT created_at, updated_at, expires_at, approved_at, "
                "(SELECT min(created_at) FROM provenance), (SELECT min(created_at) FROM tasks) "
                "FROM memories").fetchone()]
        conn = get_connection("p")
        conn.execute("INSERT INTO tasks (id, title, state, source, created_at) "
                     "VALUES ('t', 't', 'queued', 'user', '2026-07-01 10:00')")
        conn.execute("UPDATE memories SET created_at='2026-07-01 10:00', "
                     "updated_at='2026-01-01 10:00', expires_at=NULL, approved_at='2026-11-01 01:30'")
        conn.execute("UPDATE provenance SET created_at='2026-07-01 10:00'")
        before_utc(conn)
        versions = [schema.run_migrations(conn), schema.run_migrations(conn)]
        out([versions, rows(conn)])
    """)

    assert result == [[22, 22], [
        "2026-07-01 14:00:00", "2026-01-01 15:00:00", "None", "2026-11-01 06:30:00",
        "2026-07-01 14:00:00", "2026-07-01 10:00:00",
    ]]


def test_a_migration_that_fails_changes_nothing(on):
    result = on(WEST, """
        project(); store()
        conn = get_connection("p")
        conn.execute("UPDATE memories SET created_at='2026-07-01 10:00'")
        before_utc(conn)

        class Failing:
            def execute(self, sql, *args):
                if sql.startswith("UPDATE provenance"):
                    raise RuntimeError("disk full")
                return conn.execute(sql, *args)

        try:
            schema.migrate_v21_to_v22(Failing())
        except RuntimeError:
            pass
        out([schema.get_schema_version(conn),
             str(conn.execute("SELECT created_at FROM memories").fetchone()[0])])
    """)

    assert result == [21, "2026-07-01 10:00:00"]


def test_a_store_and_its_own_old_snapshot_agree_after_the_upgrade(on):
    """Converted by DuckDB on one side and Python on the other. A mismatch
    would re-import every audit entry and call old rows newer. 01:30 on
    1 November happens twice in New York."""
    result = on(WEST, """
        project(); m = store()
        conn = get_connection("p")
        conn.execute("DELETE FROM provenance")
        for d in ("2026-07-01 10:00:00.123456", "2026-11-01 01:30", "2026-01-01 10:00"):
            conn.execute("INSERT INTO provenance (memory_id, operation, created_at) "
                         "VALUES (?, 'update', ?)", [m.id, d])
        conn.execute("UPDATE memories SET created_at='2026-07-01 10:00', updated_at='2026-11-01 01:30'")
        row = memory(id=m.id, updated_at="2026-11-01T01:30:00")
        trail = [{"memory_id": m.id, "operation": "update", "created_at": d} for d in
                 ("2026-07-01T10:00:00.123456", "2026-11-01T01:30:00", "2026-01-01T10:00:00")]
        write(tmp / "old.duckdb", 1, row, provenance=trail)
        before_utc(conn)
        schema.run_migrations(conn)
        conn.close()
        held = snapshot.read_snapshot(tmp / "old.duckdb")
        full = c.sync_service.build_full_snapshot("p")
        out([snapshot.snapshot_has_news(held, full["categories"], full["provenance"], full["tombstones"]),
             c.sync_service._apply_provenance("p", held["provenance"]),
             snapshot.snapshot_matches(tmp / "old.duckdb", project_id="uid", slug="p",
                 categories=held["categories"], provenance=held["provenance"])])
    """)

    assert result == [False, 0, False], "no news, nothing re-added, but the file is rewritten"


def test_merging_an_old_file_with_a_new_one_compares_the_same_clock(on):
    """10:00 in New York is 14:00 UTC, so the old file holds the later edit."""
    result = on(WEST, """
        old, new = tmp / "old.duckdb", tmp / "new.duckdb"
        write(old, 1, memory(content="later"),
              tombstones=[{"memory_id": "x", "category": "decision", "title": "x",
                           "deleted_at": "2026-07-01T10:00:00"}])
        write(new, 2, memory(content="earlier", updated_at="2026-07-01T12:00:00"))
        got = []
        for ours, theirs in ((old, new), (new, old)):
            snapshot.merge_snapshots(None, ours, theirs, tmp / "m.duckdb")
            held = snapshot.read_snapshot(tmp / "m.duckdb")
            row = held["categories"]["decision"][0]
            got.append([held["schema_version"], row["content"], row["updated_at"],
                        held["tombstones"][0]["deleted_at"]])
        out([got, sorted(p.name for p in tmp.glob("*.tmp*")) + sorted(p.name for p in tmp.glob(".*"))])
    """)

    merged = [2, "later", "2026-07-01T14:00:00", "2026-07-01T14:00:00"]
    assert result == [[merged, merged], []]


def test_a_review_saved_before_the_upgrade_still_holds_its_rows(on):
    result = on(WEST, """
        record = merge_review.new_record(
            {"project_id": "uid", "slug": "p", "added": [memory(id="a", metadata={"created_at": "2026-07-01T10:00:00"})],
             "changed": [{"ours": memory(), "theirs": memory(id="b")}],
             "removed": [{"tombstone": {"memory_id": "d", "deleted_at": "2026-07-01T10:00:00"}, "ours": None}]},
            pathname=None, ours_label=None, theirs_label=None)
        del record["utc"]
        merge_review.save(record)
        rows, tombs = merge_review.pending_versions("uid", "p")
        merge_review.save(merge_review.load(record["id"]))
        again = merge_review.pending_versions("uid", "p")
        out([sorted(rows), sorted(tombs), again == (rows, tombs),
             merge_review.load(record["id"])["added"][0]["metadata"]])
    """)

    at = "2026-07-01T14:00:00"
    assert result == [
        [["a", at], ["b", at]], [["d", at]], True, {"created_at": "2026-07-01T10:00:00"},
    ]


@pytest.mark.parametrize("zone", [EAST, WEST])
def test_the_close_of_a_task_is_read_back_in_local_time(on, zone):
    gap = on(zone, """
        project()
        c.provenance_repo.record("p", "other", _DONE_OPERATION, {"session_id": "s"})
        seen = c.task_repo.close_evidence("p", "t", "s", ("done",), "#")
        out((seen.now - seen.session_last_close_at).total_seconds())
    """)

    assert 0 <= gap < 60


@pytest.mark.parametrize("zone", [EAST, WEST])
def test_a_stretch_recovered_from_the_audit_trail_is_clocked_in_local_time(on, zone):
    began_ago, ended_ago = on(zone, """
        project()
        from memory_mcp.models import CreateTaskRequest
        task = c.task_service.create(CreateTaskRequest(project="p", title="t"))
        c.task_service.start("p", task.id)
        conn = get_connection("p")
        conn.execute("DELETE FROM task_time_entries")
        conn.execute("UPDATE provenance SET created_at = created_at - INTERVAL 10 MINUTE")
        c.task_service.done("p", task.id)
        entry = c.task_repo.entries_for("p", task.id)[0]
        now = datetime.now()
        out([(now - entry.begin_at).total_seconds(), (now - entry.end_at).total_seconds()])
    """)

    assert 600 <= began_ago < 660
    assert 0 <= ended_ago < 60
