"""`replay_wal_in_child`: a WAL replay that crashes duckdb costs a child process,
never the daemon (the SIGKILL-restart segfault, 2026-11-27)."""

import duckdb
import pytest

from memory_mcp.db import connection as conn_mod
from memory_mcp.db.connection import replay_wal_in_child


@pytest.fixture
def db_with_wal(tmp_path):
    """A file whose last transaction is only in its WAL: the process that wrote
    it never checkpointed (a SIGKILL leaves exactly this)."""
    path = tmp_path / "p.duckdb"
    conn = duckdb.connect(str(path))
    conn.execute("SET wal_autocheckpoint = '1GB'")
    conn.execute("CHECKPOINT")
    conn.execute("CREATE TABLE t (id INTEGER)")
    conn.execute("INSERT INTO t VALUES (1), (2)")
    wal = conn_mod._wal_path(path)
    # Copy the live file pair, which is what a crash leaves behind; the
    # original's close would checkpoint and delete the WAL.
    copy = tmp_path / "crashed.duckdb"
    copy.write_bytes(path.read_bytes())
    conn_mod._wal_path(copy).write_bytes(wal.read_bytes())
    conn.close()
    assert conn_mod._wal_path(copy).stat().st_size > 0
    return copy


def _rows(path):
    conn = duckdb.connect(str(path))
    try:
        return conn.execute("SELECT count(*) FROM t").fetchone()[0]
    except duckdb.CatalogException:
        return None
    finally:
        conn.close()


def test_no_wal_means_no_child(tmp_path, monkeypatch):
    path = tmp_path / "clean.duckdb"
    duckdb.connect(str(path)).close()
    monkeypatch.setattr("subprocess.run", lambda *a, **k: pytest.fail("spawned"))

    assert replay_wal_in_child(path) == "none"


def test_a_wal_is_replayed_and_checkpointed_by_the_child(db_with_wal):
    assert replay_wal_in_child(db_with_wal) == "replayed"

    assert not conn_mod._wal_path(db_with_wal).exists()
    assert _rows(db_with_wal) == 2


def test_a_crashing_replay_is_retried(db_with_wal, monkeypatch):
    """The first child dies the way duckdb does (SIGSEGV), the second works."""
    real = conn_mod._REPLAY
    crash_once = (
        "import os, pathlib, signal, sys\n"
        "flag = pathlib.Path(sys.argv[1] + '.crashed-once')\n"
        "if not flag.exists():\n"
        "    flag.touch(); os.kill(os.getpid(), signal.SIGSEGV)\n"
    ) + real
    monkeypatch.setattr(conn_mod, "_REPLAY", crash_once)

    assert replay_wal_in_child(db_with_wal) == "replayed"
    assert _rows(db_with_wal) == 2


def test_a_wal_that_always_crashes_is_moved_aside_never_deleted(db_with_wal, monkeypatch):
    monkeypatch.setattr(
        conn_mod, "_REPLAY",
        "import os, signal\nos.kill(os.getpid(), signal.SIGSEGV)\n",
    )

    assert replay_wal_in_child(db_with_wal, attempts=2) == "moved-aside"

    assert not conn_mod._wal_path(db_with_wal).exists()
    kept = list(db_with_wal.parent.glob("crashed.duckdb.wal.unreplayable-*"))
    assert len(kept) == 1 and kept[0].stat().st_size > 0
    # The file opens at its last checkpoint: before the table existed.
    assert _rows(db_with_wal) is None
