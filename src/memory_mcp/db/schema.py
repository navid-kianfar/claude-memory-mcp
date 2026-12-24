"""Database schema creation and migration for per-project DuckDB files."""

import duckdb

CURRENT_SCHEMA_VERSION = 22


def install_vss(conn: duckdb.DuckDBPyConnection) -> None:
    """Install and load the VSS extension."""
    conn.execute("INSTALL vss;")
    conn.execute("LOAD vss;")
    conn.execute("SET hnsw_enable_experimental_persistence = true;")


# Task tables (v5). Deliberately NOT a MemoryCategory: SYNC_CATEGORIES is derived
# automatically from the category enum (constants.py), so a task category would
# immediately start writing every task into the committed .agent-memory/ JSON
# snapshot. Keeping tasks in their own tables is what keeps that snapshot small.
#
# claimed_by/claimed_at/lease_expires_at implement the multi-session claim: one
# daemon, many Claude sessions, and a task that must be picked up by exactly one
# of them. See TaskService.claim_next.
#
# `task_sync` and `task_outbox` below are the asoode bridge's durable half: a
# local mutation appends an outbox row and returns immediately, and a flusher
# drains it whenever the remote is reachable. Being unable to reach asoode is a
# normal state, not an error - the local store is always the source of truth and
# never waits on a network call.
_TASK_DDL = (
    """
    CREATE TABLE IF NOT EXISTS tasks (
        id                VARCHAR PRIMARY KEY,
        title             VARCHAR NOT NULL,
        description       VARCHAR,
        state             VARCHAR NOT NULL DEFAULT 'todo',
        priority          INTEGER DEFAULT 0,
        assignee          VARCHAR,
        labels            VARCHAR[],
        due_at            TIMESTAMP,
        begin_at          TIMESTAMP,
        end_at            TIMESTAMP,
        estimated_minutes INTEGER,
        parent_id         VARCHAR,
        position          INTEGER DEFAULT 0,
        source            VARCHAR NOT NULL DEFAULT 'user',
        triage            BOOLEAN DEFAULT FALSE,
        claimed_by        VARCHAR,
        claimed_at        TIMESTAMP,
        -- Which agent this task is FOR: 'frontend', 'backend', 'e2e', ...
        -- NULL means anyone may take it, which is what every task predating the
        -- agent team is, so the queue never empties out from under a claimer.
        role              VARCHAR,
        lease_expires_at  TIMESTAMP,
        created_at        TIMESTAMP DEFAULT current_timestamp,
        updated_at        TIMESTAMP DEFAULT current_timestamp,
        done_at           TIMESTAMP,
        archived_at       TIMESTAMP,
        -- Which linked asoode board this task belongs to. NULL means "the
        -- project's default link" - a monorepo maps one memory project to many
        -- boards, and a task has to be able to say which app it is for.
        link_id           INTEGER,
        -- (v21) The git branch of the linked worktree whose session last set
        -- this task's state, while that branch is unmerged. NULL means the
        -- state was set on the main checkout, or the branch has been merged.
        branch            VARCHAR
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_comments (
        id         VARCHAR PRIMARY KEY,
        task_id    VARCHAR NOT NULL,
        body       VARCHAR NOT NULL,
        kind       VARCHAR NOT NULL DEFAULT 'note',
        author     VARCHAR,
        created_at TIMESTAMP DEFAULT current_timestamp,
        -- When this comment was mirrored. No platform gives a comment an
        -- idempotency key, so "already sent" has to be remembered here or a
        -- retried flush posts it again - and asoode has no delete endpoint to
        -- undo that with.
        mirrored_at TIMESTAMP
    )
    """,
    # `end` is a DuckDB reserved word and cannot be used as a column name even
    # quoted-free in a SELECT, so the clock columns are begin_at/end_at - also
    # matching the date columns on `tasks`. end_at IS NULL means "running".
    """
    CREATE TABLE IF NOT EXISTS task_time_entries (
        id       VARCHAR PRIMARY KEY,
        task_id  VARCHAR NOT NULL,
        begin_at TIMESTAMP NOT NULL,
        end_at   TIMESTAMP,
        manual   BOOLEAN DEFAULT FALSE,
        -- When this stretch was mirrored to the remote platform. A time entry
        -- has no externalRef to make the send idempotent, so "already sent" has
        -- to be remembered here or a retried flush double-counts the work.
        mirrored_at TIMESTAMP,
        -- Which memory session clocked on (v13). NULL for a clock started from
        -- the UI or a caller with no session. This is what lets a session end
        -- stop exactly the clocks it started and no other session's.
        session_id VARCHAR,
        -- The platform's own id for this stretch (v17): set on a stretch
        -- imported from the board, and on one of ours once the board has been
        -- seen holding it. It is what makes re-importing a card add nothing.
        remote_id VARCHAR
    )
    """,
    # No secondary indexes on `tasks` (dropped in v19). See migrate_v18_to_v19.
    "CREATE INDEX IF NOT EXISTS idx_task_comments_task ON task_comments (task_id)",
    """
    CREATE TABLE IF NOT EXISTS task_attachments (
        id           VARCHAR NOT NULL,
        task_id      VARCHAR NOT NULL,
        filename     VARCHAR NOT NULL,
        content_type VARCHAR,
        size_bytes   BIGINT NOT NULL DEFAULT 0,
        -- Content-addressed: the same screenshot attached twice is one file on
        -- disk, and the hash gives the send-once guard something stable to key
        -- on even if the filename changes.
        sha256       VARCHAR NOT NULL,
        -- Bytes live on disk, not in DuckDB: the per-project DB sits next to a
        -- committed snapshot and a few screenshots would bloat it badly.
        path         VARCHAR NOT NULL,
        created_at   TIMESTAMP DEFAULT current_timestamp,
        mirrored_at  TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_attach_task ON task_attachments (task_id)",
    "CREATE INDEX IF NOT EXISTS idx_task_attach_id ON task_attachments (id)",
    # v15: TaskService.attach looks a (task, bytes) pair up before inserting, so
    # the same file attached twice to one task is one row and one upload.
    "CREATE INDEX IF NOT EXISTS idx_task_attach_hash ON task_attachments (task_id, sha256)",
    # v15: files the user put in the Claude compose box, copied out of the
    # session transcript on first sight and parked until the session binds one
    # to a task. The bytes live in the same content-addressed store as
    # task_attachments, so binding costs no second copy.
    #
    # No PRIMARY KEY and, since v20, no index, for the task_outbox reason below:
    # a parked inbox read by id or by (claude_session_id, sha256) is a scan.
    """
    CREATE TABLE IF NOT EXISTS attachment_inbox (
        -- The pending_id the session is told to bind with.
        id                VARCHAR NOT NULL,
        -- Claude Code's session id from the hook payload, NOT a memory session
        -- id. With sha256 it is the idempotency key: one paste, one row.
        claude_session_id VARCHAR,
        sha256            VARCHAR NOT NULL,
        filename          VARCHAR NOT NULL,
        content_type      VARCHAR,
        size_bytes        BIGINT NOT NULL DEFAULT 0,
        path              VARCHAR NOT NULL,
        -- Where the bytes came from: 'transcript'.
        source            VARCHAR,
        created_at        TIMESTAMP DEFAULT current_timestamp,
        bound_task_id     VARCHAR,
        bound_at          TIMESTAMP,
        dismissed_at      TIMESTAMP,
        -- The line the session is told, and when it was put in its context.
        notice            VARCHAR,
        notified_at       TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_task_time_task ON task_time_entries (task_id)",
    # A task deleted here must not come back from the board (v13). The remote
    # card is archived by the flusher, but until that lands - and forever, if
    # the board fetch ever includes archived cards - a reconcile would see a
    # card whose externalRef names a task it cannot find and treat it as new.
    # The tombstone is how it tells "deleted here" from "created elsewhere".
    """
    CREATE TABLE IF NOT EXISTS task_tombstones (
        task_id    VARCHAR PRIMARY KEY,
        title      VARCHAR,
        deleted_at TIMESTAMP DEFAULT current_timestamp
    )
    """,
    # v16: one row per memory_task_plan that created tasks, so a retried plan -
    # the call did its work, its response was lost to a daemon restart, the
    # caller sent it again - returns the first set instead of doubling it on
    # the board. `request_hash` is an exact fingerprint of the project, the
    # verbatim request and the ordered titles (TaskPlanner.plan_fingerprint);
    # `task_ids` keeps the plan's own order, which no column on `tasks` does -
    # every task in one plan shares the transaction's created_at, and positions
    # restart under each parent.
    #
    # No PRIMARY KEY and, since v20, NO INDEX: a 30-minute retry table holds a
    # handful of rows, a scan is enough, and its index was the one that took a
    # database down on 2026-10-29 - see migrate_v19_to_v20.
    """
    CREATE TABLE IF NOT EXISTS task_plans (
        id           VARCHAR NOT NULL,
        request_hash VARCHAR NOT NULL,
        task_ids     VARCHAR[] NOT NULL,
        created_at   TIMESTAMP DEFAULT current_timestamp
    )
    """,
    # (v21) Which branch each linked worktree of this project has checked out,
    # as last reported by the CLI running inside it. The daemon cannot run git
    # in a TCC-protected folder, so the Claude-side process tells it. A task
    # state change from a session in one of these folders is marked with the
    # branch - see SyncService.stamp_task_branch.
    #
    # No PRIMARY KEY and no index, the task_plans reasoning: a handful of rows,
    # replaced by delete + insert, and a scan answers every read.
    """
    CREATE TABLE IF NOT EXISTS worktrees (
        path    VARCHAR NOT NULL,
        branch  VARCHAR NOT NULL,
        seen_at TIMESTAMP DEFAULT current_timestamp
    )
    """,
)


# The asoode outbox. A queue: rows are inserted and deleted constantly from more
# than one thread, and it is the table DuckDB's storage has broken twice.
#
# Deliberately NO PRIMARY KEY and, since v18, NO INDEX. First the ART index got
# into a state where a row could be read but never deleted ("Failed to delete
# all rows from index"), so the flusher retried it forever and re-posted its side
# effect each time. Then, on 2026-09-16, the rebuilt table did it again without
# the key: `WHERE id = ?` matched nothing for rows a plain SELECT returned, so
# every resolve and every fail was a silent no-op and two Done cards were
# re-sent every 1.2s for ten hours. The table is small; an index buys nothing a
# scan does not, and every one is one more structure that can disagree with the
# rows. OutboxRepository checks that its writes land and rebuilds when not.
_OUTBOX_DDL = """
    CREATE TABLE IF NOT EXISTS task_outbox (
        id         VARCHAR NOT NULL,
        task_id    VARCHAR NOT NULL,
        -- Null until a flush resolves which board the task routes to. The local
        -- store must not have to know about links to record that something
        -- changed, or every task mutation would depend on the registry.
        link_id    INTEGER,
        op         VARCHAR NOT NULL,
        payload    VARCHAR,
        created_at TIMESTAMP NOT NULL DEFAULT current_timestamp,
        attempts   INTEGER NOT NULL DEFAULT 0,
        last_error VARCHAR,
        -- Failures that spent no attempt (an outage). Capped too: past a limit
        -- they start counting, so no row can retry forever for free.
        transient_failures INTEGER NOT NULL DEFAULT 0
    )
"""

_OUTBOX_COLUMNS = (
    "id", "task_id", "link_id", "op", "payload", "created_at", "attempts",
    "last_error", "transient_failures",
)


def rebuild_outbox(conn: duckdb.DuckDBPyConnection) -> None:
    """Copy task_outbox into a fresh table and swap it in, rows and order kept.

    The repair for storage that no longer answers `WHERE id = ?`: a plain read
    of every row still works, and a table written from that read is clean. Any
    index is dropped on the way - see _OUTBOX_DDL. Raises on failure; the caller
    decides whether that may stop anything.
    """
    present = {row[1] for row in conn.execute("PRAGMA table_info('task_outbox')").fetchall()}
    select = ", ".join(c if c in present else "0" for c in _OUTBOX_COLUMNS)
    conn.execute("DROP TABLE IF EXISTS task_outbox_rebuild")
    conn.execute(_OUTBOX_DDL.replace("task_outbox (", "task_outbox_rebuild (", 1))
    conn.execute(
        f"INSERT INTO task_outbox_rebuild ({', '.join(_OUTBOX_COLUMNS)}) "
        f"SELECT {select} FROM task_outbox ORDER BY epoch_us(created_at), rowid"
    )
    for name in ("idx_outbox_id", "idx_outbox_task", "idx_outbox_created"):
        conn.execute(f"DROP INDEX IF EXISTS {name}")
    conn.execute("DROP TABLE task_outbox")
    conn.execute("ALTER TABLE task_outbox_rebuild RENAME TO task_outbox")


_SYNC_DDL = (
    """
    CREATE TABLE IF NOT EXISTS task_sync (
        task_id           VARCHAR NOT NULL,
        link_id           INTEGER NOT NULL,
        remote_task_id    VARCHAR,
        remote_updated_at TIMESTAMP,
        last_pushed_state VARCHAR,
        updated_at        TIMESTAMP DEFAULT current_timestamp,
        PRIMARY KEY (task_id, link_id)
    )
    """,
    _OUTBOX_DDL,
)


# Digest tables (v14). A memory digest is a review pass over the corpus: the
# agent proposes rewrites, merges, recategorizations and archivals, the user
# approves them one by one, and only then is anything written.
#
# The proposal is stored rather than held in the agent's context because the
# diff the user approved has to be the exact diff that gets applied - a lost
# turn, a compacted context or a second session must not be able to change what
# "approve" meant. `before_json` is the pre-apply image of every memory an op
# touches, which is what makes revert exact rather than a second attempt at
# reconstructing the old text (and a second chance to lose a clause).
#
# Deliberately NOT a MemoryCategory, for the same reason as the task tables:
# SYNC_CATEGORIES is derived from the category enum, so a digest category would
# immediately start writing every review artifact into the committed
# .agent-memory/ snapshot. A digest is local scratch work about memories, not
# a memory.
_DIGEST_DDL = (
    """
    CREATE TABLE IF NOT EXISTS digests (
        id          VARCHAR PRIMARY KEY,
        project     VARCHAR NOT NULL,
        -- open: analysed, nothing proposed yet. proposed: ops are waiting for a
        -- decision. applied / reverted / rejected are terminal.
        state       VARCHAR NOT NULL DEFAULT 'open',
        -- The signals the analysis found, kept so a digest can be audited later
        -- against what the corpus actually looked like when it was reviewed.
        analysis    JSON,
        notes       VARCHAR,
        created_at  TIMESTAMP DEFAULT current_timestamp,
        proposed_at TIMESTAMP,
        applied_at  TIMESTAMP,
        reverted_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS digest_ops (
        id          VARCHAR PRIMARY KEY,
        digest_id   VARCHAR NOT NULL,
        position    INTEGER NOT NULL DEFAULT 0,
        -- keep | rewrite | merge | split | recategorize | retag | reprioritize
        -- | archive. There is no delete: see DigestService - a digest never
        -- hard-deletes, so a wrongly dropped rule is always recoverable.
        op          VARCHAR NOT NULL,
        -- Every memory this op reads or writes. A merge lists all its sources.
        memory_ids  VARCHAR[],
        -- The survivor of a merge, or the memory a split/rewrite produces.
        target_id   VARCHAR,
        payload     JSON,
        -- Pre-apply rows of memory_ids, keyed by id. Written at apply time, not
        -- at propose time: the corpus may change in between, and the undo has to
        -- restore what was actually overwritten.
        before_json JSON,
        -- pending | approved | rejected. Nothing is applied while pending.
        decision    VARCHAR NOT NULL DEFAULT 'pending',
        decided_at  TIMESTAMP,
        applied_at  TIMESTAMP,
        error       VARCHAR
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_digests_state ON digests (state)",
    "CREATE INDEX IF NOT EXISTS idx_digest_ops_digest ON digest_ops (digest_id)",
)


def create_digest_tables(conn: duckdb.DuckDBPyConnection) -> None:
    """Create the digest store. Shared by create_schema and migrate_v13_to_v14 so
    a fresh DB and a migrated one can never drift apart."""
    for ddl in _DIGEST_DDL:
        try:
            conn.execute(ddl)
        except Exception:
            pass


def create_task_tables(conn: duckdb.DuckDBPyConnection) -> None:
    """Create the task store. Shared by create_schema and the migrations so a
    fresh DB and a migrated one can never drift apart."""
    for ddl in (*_TASK_DDL, *_SYNC_DDL):
        try:
            conn.execute(ddl)
        except Exception:
            pass


def create_schema(conn: duckdb.DuckDBPyConnection) -> None:
    """Create the full schema for a project database."""
    install_vss(conn)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS memories (
            id              VARCHAR PRIMARY KEY,
            category        VARCHAR NOT NULL,
            title           VARCHAR NOT NULL,
            content         VARCHAR NOT NULL,
            summary         VARCHAR,
            tags            VARCHAR[],
            metadata        JSON,
            embedding       FLOAT[384],
            status          VARCHAR DEFAULT 'active',
            priority        INTEGER DEFAULT 0,
            source          VARCHAR,
            related_ids     VARCHAR[],
            entities        VARCHAR[],
            access_count    INTEGER DEFAULT 0,
            expires_at      TIMESTAMP,
            created_at      TIMESTAMP DEFAULT current_timestamp,
            updated_at      TIMESTAMP DEFAULT current_timestamp,
            created_by      VARCHAR,
            approval_status VARCHAR DEFAULT 'approved',
            approved_by     VARCHAR,
            approved_at     TIMESTAMP,
            pending         BOOLEAN DEFAULT FALSE
        )
    """)

    conn.execute("""
        CREATE SEQUENCE IF NOT EXISTS seq_provenance_id START 1;
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS provenance (
            id              INTEGER PRIMARY KEY DEFAULT nextval('seq_provenance_id'),
            memory_id       VARCHAR NOT NULL,
            operation       VARCHAR NOT NULL,
            details         JSON,
            actor           VARCHAR,
            created_at      TIMESTAMP DEFAULT current_timestamp
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            id                VARCHAR PRIMARY KEY,
            started_at        TIMESTAMP NOT NULL,
            ended_at          TIMESTAMP,
            summary           VARCHAR,
            memories_created  INTEGER DEFAULT 0,
            memories_accessed INTEGER DEFAULT 0,
            metadata          JSON,
            last_seen_at      TIMESTAMP
        )
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_version (
            version    INTEGER PRIMARY KEY,
            applied_at TIMESTAMP DEFAULT current_timestamp
        )
    """)

    # Indexes
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_category ON memories (category)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_status ON memories (status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_approval ON memories (approval_status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_pending ON memories (pending)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_provenance_memory ON provenance (memory_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_provenance_op ON provenance (operation)")

    create_task_tables(conn)
    create_digest_tables(conn)

    # Record schema version
    conn.execute(
        "INSERT OR IGNORE INTO schema_version (version) VALUES (?)",
        [CURRENT_SCHEMA_VERSION],
    )


def migrate_v1_to_v2(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate from schema v1 to v2: add summary, entities, expires_at, provenance."""
    try:
        conn.execute("ALTER TABLE memories ADD COLUMN summary VARCHAR")
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE memories ADD COLUMN entities VARCHAR[]")
    except Exception:
        pass
    try:
        conn.execute("ALTER TABLE memories ADD COLUMN expires_at TIMESTAMP")
    except Exception:
        pass
    try:
        conn.execute("CREATE SEQUENCE IF NOT EXISTS seq_provenance_id START 1;")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS provenance (
                id              INTEGER PRIMARY KEY DEFAULT nextval('seq_provenance_id'),
                memory_id       VARCHAR NOT NULL,
                operation       VARCHAR NOT NULL,
                details         JSON,
                created_at      TIMESTAMP DEFAULT current_timestamp
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_provenance_memory ON provenance (memory_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_provenance_op ON provenance (operation)")
    except Exception:
        pass
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_expires ON memories (expires_at)")
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (2)")


def migrate_v2_to_v3(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v2 -> v3: rule approval lifecycle + provenance actor.

    Adds the columns the admin approval workflow needs. Existing rows must keep
    behaving exactly as before, so every rule is backfilled to 'approved' - in
    local mode (and for any pre-existing rule) 'approved' means "enforced as
    today". DuckDB's ADD COLUMN cannot be guarded with IF NOT EXISTS, so each
    ALTER is wrapped in try/except for idempotency, and we never rely on the
    column DEFAULT to backfill existing rows (that behavior is version-sensitive)
    - an explicit UPDATE guarantees it.
    """
    for ddl in (
        "ALTER TABLE memories ADD COLUMN created_by VARCHAR",
        "ALTER TABLE memories ADD COLUMN approval_status VARCHAR DEFAULT 'approved'",
        "ALTER TABLE memories ADD COLUMN approved_by VARCHAR",
        "ALTER TABLE memories ADD COLUMN approved_at TIMESTAMP",
        "ALTER TABLE provenance ADD COLUMN actor VARCHAR",
    ):
        try:
            conn.execute(ddl)
        except Exception:
            pass
    try:
        conn.execute(
            "UPDATE memories SET approval_status = 'approved' "
            "WHERE approval_status IS NULL"
        )
    except Exception:
        pass
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_approval ON memories (approval_status)")
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (3)")


def migrate_v3_to_v4(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v3 -> v4: `pending`, the import-adaptation gate.

    A memory copied in from another project starts pending: it is stored, but
    kept out of the rule block, search, session context and the git snapshot
    until an agent has rewritten it for THIS project. Every pre-existing memory
    was written for the project it lives in, so all of them backfill to FALSE -
    behavior is unchanged for anything already stored.
    """
    try:
        conn.execute("ALTER TABLE memories ADD COLUMN pending BOOLEAN DEFAULT FALSE")
    except Exception:
        pass
    try:
        conn.execute("UPDATE memories SET pending = FALSE WHERE pending IS NULL")
    except Exception:
        pass
    conn.execute("CREATE INDEX IF NOT EXISTS idx_memories_pending ON memories (pending)")
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (4)")


def migrate_v4_to_v5(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v4 -> v5: the task store.

    Three new tables plus one column on `sessions`. `memories` is untouched, so
    every existing memory keeps behaving exactly as before. Tasks are queued
    requirements with their own lifecycle (state, comments, time entries); they
    are NOT memories and NOT a MemoryCategory, which is what keeps them out of
    the committed .agent-memory/ snapshot.

    `sessions.last_seen_at` is the free heartbeat behind the multi-session claim
    - every tool call already reaches the daemon. Existing sessions are
    backfilled explicitly from started_at rather than left to the column
    DEFAULT, which is version-sensitive: a session with no timestamp at all
    would look infinitely stale.
    """
    create_task_tables(conn)
    try:
        conn.execute("ALTER TABLE sessions ADD COLUMN last_seen_at TIMESTAMP")
    except Exception:
        pass
    try:
        conn.execute(
            "UPDATE sessions SET last_seen_at = started_at WHERE last_seen_at IS NULL"
        )
    except Exception:
        pass
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (5)")


def migrate_v5_to_v6(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v5 -> v6: the bridge's outbox and remote-id map.

    `task_sync` remembers which remote task a local one became, so mirroring an
    edit does not have to re-POST a create just to recover the id. `task_outbox`
    holds mutations not yet mirrored, so a task edited while asoode is unreachable
    is mirrored later rather than lost.

    Both are created by create_task_tables, so a fresh v6 DB and a migrated v5 one
    are identical. Existing tasks get no task_sync rows: the first flush after
    this creates them, and a create with the task's externalRef returns whatever
    already exists rather than duplicating it.
    """
    create_task_tables(conn)
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (6)")


def migrate_v6_to_v7(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v6 -> v7: a task can name the board it belongs to.

    One memory project maps to MANY asoode work packages - a monorepo has one per
    app - so a task needs to say which. Nullable on purpose: every task that
    existed before this column routes to the project's default link, which is
    what keeps single-board projects working unchanged.
    """
    try:
        conn.execute("ALTER TABLE tasks ADD COLUMN link_id INTEGER")
    except Exception:
        pass
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (7)")


def migrate_v7_to_v8(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v7 -> v8: rebuild task_outbox without its PRIMARY KEY.

    A live outbox reached a state where a row could be SELECTed but never
    DELETEd - DuckDB's ART index reported "Failed to delete all rows from index.
    Only deleted 0 out of 1 rows." The flusher therefore retried that row on
    every pass, re-posting its comment each time, because the remote call
    succeeded and only the local cleanup failed.

    Rebuilding drops the index that could not be repaired and takes the
    constraint off for good: this is a queue addressed by id through a plain
    index, so uniqueness was never enforcing anything the code relied on. Rows
    that survive the copy keep their place in the queue.
    """
    try:
        existing = {r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables"
        ).fetchall()}
        if "task_outbox" not in existing:
            return
        conn.execute("""
            CREATE TABLE IF NOT EXISTS task_outbox_v8 (
                id         VARCHAR NOT NULL,
                task_id    VARCHAR NOT NULL,
                link_id    INTEGER,
                op         VARCHAR NOT NULL,
                payload    VARCHAR,
                created_at TIMESTAMP NOT NULL DEFAULT current_timestamp,
                attempts   INTEGER NOT NULL DEFAULT 0,
                last_error VARCHAR
            )
        """)
        conn.execute("""
            INSERT INTO task_outbox_v8
            SELECT id, task_id, link_id, op, payload, created_at, attempts, last_error
            FROM task_outbox
        """)
        conn.execute("DROP TABLE task_outbox")
        conn.execute("ALTER TABLE task_outbox_v8 RENAME TO task_outbox")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_outbox_id ON task_outbox(id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_outbox_task ON task_outbox(task_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_outbox_created ON task_outbox(created_at)")
    except Exception:
        # A rebuild that fails must not stop the DB opening: the outbox is a
        # queue, not the record. create_task_tables recreates it if it vanished.
        pass
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (8)")


def migrate_v10_to_v11(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v10 -> v11: task attachments.

    Bytes go on disk and the row holds metadata plus a sha256. Two reasons: the
    per-project DuckDB sits beside a committed .agent-memory snapshot and a few
    screenshots would bloat it badly, and a content hash gives deduplication plus
    a stable key for the send-once guard even when a filename changes.

    `mirrored_at` is there from the start rather than added later, because
    comments and time entries both had to be retrofitted with it after duplicates
    reached a real board.
    """
    create_task_tables(conn)
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (11)")


def migrate_v11_to_v12(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v11 -> v12: a task can name the agent role it is for.

    Five specialised agents share one queue, so a claim has to be able to say
    "work meant for me" - without it the frontend agent takes a migration and
    the e2e agent takes a design spec.

    Nullable ON PURPOSE, and the claim treats NULL as claimable by anyone: every
    task that existed before this column has no role, and a claim that demanded
    one would empty the queue for every caller at once.

    Added here AND to _TASK_DDL, so a database created fresh and one migrated to
    v12 have the same shape. A column that exists on only one of those paths is a
    bug that appears exclusively on someone else's machine.
    """
    try:
        conn.execute("ALTER TABLE tasks ADD COLUMN role VARCHAR")
    except Exception:
        pass
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (12)")


def migrate_v12_to_v13(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v12 -> v13: a clock remembers who started it, and a deleted
    task leaves a tombstone.

    `task_time_entries.session_id` is what lets memory_session_end stop exactly
    the clocks its own session opened. Without it a session that started a task
    and ended without finishing left the clock running forever - the reported
    bug - because nothing could tell whose clock it was. Nullable: a clock
    started from the UI has no session, and every existing row predates the
    column.

    `task_tombstones` records a hard delete so the inbound reconcile can tell a
    card whose externalRef names a task deleted HERE from one created on another
    machine. Before this the deleted card resurrected the task on the next read.

    Both are added here AND to the fresh-create DDL, so a database created new and
    one migrated to v13 have the same shape.
    """
    try:
        conn.execute("ALTER TABLE task_time_entries ADD COLUMN session_id VARCHAR")
    except Exception:
        pass
    # Stamp the version only when the column is really there. Swallowing the
    # ALTER and stamping anyway would leave a v12 table marked v13, and every
    # time-entry read after that would fail on the missing column.
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info('task_time_entries')").fetchall()
    }
    if "session_id" not in columns:
        raise RuntimeError(
            "schema v13: could not add task_time_entries.session_id - not stamping"
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS task_tombstones (
            task_id    VARCHAR PRIMARY KEY,
            title      VARCHAR,
            deleted_at TIMESTAMP DEFAULT current_timestamp
        )
        """
    )
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (13)")


def migrate_v9_to_v10(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v9 -> v10: remember which comments have been mirrored.

    Comments were sent from the outbox row's PAYLOAD, so every retry re-posted
    them: one task ended up with the same comment nine times remotely against one
    locally, because a row that could not be deleted locally kept being retried
    after its remote call had already succeeded. asoode has no comment
    idempotency key and no delete endpoint, so the guard has to be local - the
    same fix time entries got in v9.

    Existing comments are marked mirrored rather than left NULL: they have
    already been sent (repeatedly), and treating them as unsent would post the
    whole history again the first time a task is touched.
    """
    try:
        conn.execute("ALTER TABLE task_comments ADD COLUMN mirrored_at TIMESTAMP")
    except Exception:
        pass
    try:
        conn.execute(
            "UPDATE task_comments SET mirrored_at = created_at WHERE mirrored_at IS NULL"
        )
    except Exception:
        pass
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (10)")


def migrate_v8_to_v9(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v8 -> v9: remember which time entries have been mirrored.

    Time spent was recorded locally and never sent, so every task on the board
    read 0 minutes. Sending it needs a guard the other mirrors get for free: a
    task carries an externalRef, so re-sending it returns the existing row, but a
    time entry has no such key and a retried flush would add the hours twice.
    `mirrored_at` is that guard. NULL on every existing row, which is correct -
    none of them has been sent.
    """
    try:
        conn.execute("ALTER TABLE task_time_entries ADD COLUMN mirrored_at TIMESTAMP")
    except Exception:
        pass
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (9)")


def migrate_v13_to_v14(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v13 -> v14: the memory digest's proposal store.

    Two new tables, no change to any existing one, so an unmigrated reader is
    unaffected: a database that has never run a digest simply has them empty.
    Created through the same helper as a fresh DB, so the two shapes cannot
    drift.

    The version is stamped only once both tables are really there. Stamping on a
    swallowed CREATE would leave a v13 database marked v14, and every digest read
    after that would fail on a missing table with nothing left to repair it.
    """
    create_digest_tables(conn)
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT table_name FROM information_schema.tables"
        ).fetchall()
    }
    missing = {"digests", "digest_ops"} - tables
    if missing:
        raise RuntimeError(
            f"schema v14: could not create {sorted(missing)} - not stamping"
        )
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (14)")


#: What v15 must leave behind before it may stamp itself.
#: The inbox's own two indexes were here too until v20 dropped them.
_V15_INDEXES = frozenset({"idx_task_attach_hash"})


def migrate_v14_to_v15(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v14 -> v15: the compose-box attachment inbox, and a hash index.

    `attachment_inbox` is new and `task_attachments` only gains an index, so no
    existing row changes and an unmigrated reader is unaffected. Created through
    `create_task_tables`, the same helper a fresh database uses, so the two shapes
    cannot drift.

    Stamped only once the table and the hash index are really there - the v14
    rule. `create_task_tables` swallows a failed CREATE, and a database marked v15
    without its inbox would fail every hook scan with nothing left to repair it.
    """
    create_task_tables(conn)
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT table_name FROM information_schema.tables"
        ).fetchall()
    }
    if "attachment_inbox" not in tables:
        raise RuntimeError("schema v15: could not create attachment_inbox - not stamping")
    indexes = {
        row[0] for row in conn.execute("SELECT index_name FROM duckdb_indexes()").fetchall()
    }
    missing = _V15_INDEXES - indexes
    if missing:
        raise RuntimeError(f"schema v15: could not create {sorted(missing)} - not stamping")
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (15)")


def migrate_v15_to_v16(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v15 -> v16: the plan record that makes memory_task_plan idempotent.

    `task_plans` is new and nothing else changes, so every existing row keeps
    its shape and an unmigrated reader is unaffected. Nothing is backfilled: a
    plan created before the upgrade has no record, so only a retry straddling
    the upgrade itself goes uncaught - once, for at most the dedup window.
    Created through `create_task_tables`, the helper a fresh database uses, so
    the two shapes cannot drift.

    Stamped only once the table is really there - the v14 rule:
    `create_task_tables` swallows a failed CREATE, and a database marked v16
    without the table would fail every plan with nothing left to repair it.
    """
    create_task_tables(conn)
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT table_name FROM information_schema.tables"
        ).fetchall()
    }
    if "task_plans" not in tables:
        raise RuntimeError("schema v16: could not create task_plans - not stamping")
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (16)")


def migrate_v16_to_v17(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v16 -> v17: a time entry remembers the platform's id for it.

    Importing a card's time needs an identity for each stretch, or every
    re-import of the board would add the same hours again. The platform's entry
    id is that identity. Nullable, and NULL on every existing row: a stretch
    clocked here has no remote id until the board is seen holding it.
    Added here AND to the fresh-create DDL, so the two shapes cannot drift.

    Stamped only once the column is really there - the v13 rule: a table marked
    v17 without it would fail every time-entry import with nothing to repair it.
    """
    conn.execute("ALTER TABLE task_time_entries ADD COLUMN IF NOT EXISTS remote_id VARCHAR")
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info('task_time_entries')").fetchall()
    }
    if "remote_id" not in columns:
        raise RuntimeError(
            "schema v17: could not add task_time_entries.remote_id - not stamping"
        )
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (17)")


def migrate_v17_to_v18(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v17 -> v18: rebuild task_outbox - repaired, unindexed, and with
    `transient_failures`.

    The rebuild is also the repair: an outbox whose storage stopped matching
    `WHERE id = ?` (see _OUTBOX_DDL) comes out of it clean, so upgrading stops a
    running resend loop without anyone touching the file. If the rebuild itself
    fails the column is added in place, and the version is stamped only once the
    column is really there - the v13 rule.
    """
    try:
        rebuild_outbox(conn)
    except Exception:
        conn.execute("DROP TABLE IF EXISTS task_outbox_rebuild")
        conn.execute(
            "ALTER TABLE task_outbox ADD COLUMN IF NOT EXISTS "
            "transient_failures INTEGER NOT NULL DEFAULT 0"
        )
    columns = {row[1] for row in conn.execute("PRAGMA table_info('task_outbox')").fetchall()}
    if "transient_failures" not in columns:
        raise RuntimeError(
            "schema v18: could not add task_outbox.transient_failures - not stamping"
        )
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (18)")


# The secondary indexes `tasks` carried until v19. Dropped, not replaced.
_TASK_SECONDARY_INDEXES = (
    "idx_tasks_state", "idx_tasks_source", "idx_tasks_triage",
    "idx_tasks_parent", "idx_tasks_claimed", "idx_tasks_created",
)


def migrate_v18_to_v19(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v18 -> v19: drop the secondary indexes on `tasks`.

    DuckDB runs an UPDATE that touches an indexed column as a DELETE plus an
    INSERT of the row, and that path is the one that aborts the whole process
    ("Failed to append to PRIMARY_tasks_0: duplicate key") on a row whose
    primary-key entry has gone stale. state, claimed_by and parent_id were all
    indexed, so nearly every task write - start, claim, release, done - took it.
    Unindexed, those are updates in place. The indexes bought nothing back: a
    project holds hundreds of tasks, and DuckDB answers these filters with a
    scan and zone maps whether an ART index exists or not.

    Only a write to `labels` (a list column) still goes delete+insert, and
    `memory-mcp repair` rebuilds a table whose key index has gone stale.
    """
    for name in _TASK_SECONDARY_INDEXES:
        conn.execute(f"DROP INDEX IF EXISTS {name}")
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (19)")


# Indexes on queue-like and short-lived tables, dropped by v20. Not replaced.
_V20_DROPPED_INDEXES = (
    "idx_task_plans_hash", "idx_attach_inbox_id", "idx_attach_inbox_session",
)


def migrate_v19_to_v20(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v19 -> v20: no index on a queue-like or short-lived table.

    On 2026-10-29 `TaskRepository.record_plan`'s purge (`DELETE FROM task_plans
    WHERE created_at < ...`) failed with "Failed to delete all rows from index.
    Only deleted 0 out of 1 rows" on idx_task_plans_hash, DuckDB invalidated the
    database, and every call on that project failed until the daemon restarted.
    task_plans is a 30-minute retry table and attachment_inbox a parked inbox:
    both hold a handful of rows, a scan answers every read, and an index is one
    more structure that can disagree with its rows - the task_outbox v18
    reasoning. Dropping an index is metadata only; no row moves.
    """
    for name in _V20_DROPPED_INDEXES:
        conn.execute(f"DROP INDEX IF EXISTS {name}")
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (20)")


def migrate_v20_to_v21(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v20 -> v21: task state set on an unmerged worktree branch.

    Every worktree writes into this one store, so a task finished on a branch
    that is not merged yet read as plainly done on main. `tasks.branch` records
    the branch; the `worktrees` registry is how the daemon learns which branch
    a worktree folder is on. One is a nullable column and the other a new
    table, so no existing row changes and an unmigrated reader is unaffected.

    Added here AND to the fresh-create DDL, so the two shapes cannot drift. The
    ADD COLUMN on `tasks` is the path v7 (link_id) and v12 (role) took.

    Stamped only once both are really there - the v13/v14 rules.
    """
    conn.execute("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS branch VARCHAR")
    create_task_tables(conn)
    columns = {row[1] for row in conn.execute("PRAGMA table_info('tasks')").fetchall()}
    if "branch" not in columns:
        raise RuntimeError("schema v21: could not add tasks.branch - not stamping")
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT table_name FROM information_schema.tables"
        ).fetchall()
    }
    if "worktrees" not in tables:
        raise RuntimeError("schema v21: could not create worktrees - not stamping")
    conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (21)")


def get_schema_version(conn: duckdb.DuckDBPyConnection) -> int:
    """Return the schema version of this DB. A missing table means a legacy v1 DB."""
    try:
        row = conn.execute("SELECT max(version) FROM schema_version").fetchone()
        if row and row[0] is not None:
            return int(row[0])
    except Exception:
        pass
    return 1


# (v22) Every date of a memory and of its audit trail.
_UTC_COLUMNS = {
    "memories": ("expires_at", "created_at", "updated_at", "approved_at"),
    "provenance": ("created_at",),
}


def migrate_v21_to_v22(conn: duckdb.DuckDBPyConnection) -> None:
    """Migrate v21 -> v22: memory and provenance dates from local time to UTC.

    They were filled from `current_timestamp`, which a TIMESTAMP column keeps as
    LOCAL time without saying so. Two machines in different timezones then
    compared different clocks when deciding whose edit is newer. Task tables
    stay local (see utils/clock.py).

    Shifting twice would be as wrong as not shifting, so the rows and the stamp
    commit together or not at all.

    The two date indexes go first, and for good. DuckDB rewrites an indexed
    column as DELETE plus INSERT, the path v19 moved `tasks` off; without them
    this is an update in place, and a scan answers those filters as well.
    """
    for name in ("idx_memories_created", "idx_memories_expires"):
        conn.execute(f"DROP INDEX IF EXISTS {name}")
    conn.execute("BEGIN TRANSACTION")
    try:
        for table, wanted in _UTC_COLUMNS.items():
            have = {r[1] for r in conn.execute(f"PRAGMA table_info('{table}')").fetchall()}
            sets = ", ".join(
                f"{c} = {c} AT TIME ZONE current_setting('TimeZone') AT TIME ZONE 'UTC'"
                for c in wanted if c in have
            )
            if sets:
                conn.execute(f"UPDATE {table} SET {sets}")
        conn.execute("INSERT OR IGNORE INTO schema_version (version) VALUES (22)")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def run_migrations(conn: duckdb.DuckDBPyConnection) -> int:
    """Apply pending migrations to an existing DB. Returns the resulting version.

    Idempotent: safe to call on every connection open. Legacy DBs created before
    the schema_version table existed are treated as v1 and upgraded in place.
    """
    install_vss(conn)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_version (
            version    INTEGER PRIMARY KEY,
            applied_at TIMESTAMP DEFAULT current_timestamp
        )
    """)
    version = get_schema_version(conn)
    if version < 2:
        migrate_v1_to_v2(conn)
        version = 2
    if version < 3:
        migrate_v2_to_v3(conn)
        version = 3
    if version < 4:
        migrate_v3_to_v4(conn)
        version = 4
    if version < 5:
        migrate_v4_to_v5(conn)
        version = 5
    if version < 6:
        migrate_v5_to_v6(conn)
        version = 6
    if version < 7:
        migrate_v6_to_v7(conn)
        version = 7
    if version < 8:
        migrate_v7_to_v8(conn)
        version = 8
    if version < 9:
        migrate_v8_to_v9(conn)
        version = 9
    if version < 10:
        migrate_v9_to_v10(conn)
        version = 10
    if version < 11:
        migrate_v10_to_v11(conn)
        version = 11
    if version < 12:
        migrate_v11_to_v12(conn)
        version = 12
    if version < 13:
        migrate_v12_to_v13(conn)
        version = 13
    if version < 14:
        migrate_v13_to_v14(conn)
        version = 14
    if version < 15:
        migrate_v14_to_v15(conn)
        version = 15
    if version < 16:
        migrate_v15_to_v16(conn)
        version = 16
    if version < 17:
        migrate_v16_to_v17(conn)
        version = 17
    if version < 18:
        migrate_v17_to_v18(conn)
        version = 18
    if version < 19:
        migrate_v18_to_v19(conn)
        version = 19
    if version < 20:
        migrate_v19_to_v20(conn)
        version = 20
    if version < 21:
        migrate_v20_to_v21(conn)
        version = 21
    if version < 22:
        migrate_v21_to_v22(conn)
        version = 22
    return version


def create_hnsw_index(conn: duckdb.DuckDBPyConnection) -> None:
    """Create or recreate HNSW vector index with cosine metric."""
    try:
        # Check if index exists
        indexes = conn.execute(
            "SELECT index_name FROM duckdb_indexes() WHERE table_name = 'memories' AND index_name = 'idx_memories_embedding'"
        ).fetchall()

        if indexes:
            # Drop and recreate to ensure correct metric
            conn.execute("DROP INDEX IF EXISTS idx_memories_embedding")

        # Check if there are any rows with embeddings
        count = conn.execute("SELECT COUNT(*) FROM memories WHERE embedding IS NOT NULL").fetchone()[0]
        if count > 0:
            conn.execute("""
                CREATE INDEX idx_memories_embedding
                ON memories USING HNSW (embedding)
                WITH (metric = 'cosine')
            """)
    except Exception:
        # HNSW index is optional - search works without it (brute force)
        pass
