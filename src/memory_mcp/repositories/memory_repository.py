"""Memory repository - all SQL for memory CRUD, search, and filtering."""

# Deferred annotations: this class defines a method named `list`, which would
# otherwise shadow the builtin in later type annotations (e.g. `list[float]`)
# and break on Python < 3.14, where annotations are evaluated eagerly.
from __future__ import annotations

import json
from datetime import datetime

from memory_mcp.db.connection import connect
from memory_mcp.models import Memory, MemoryFilter, Pagination
from memory_mcp.utils.clock import UTC_NOW_SQL, aware_utc, to_utc

# Column order is load-bearing: every read uses this list and _row_to_memory maps
# by position. The four approval columns are appended AT THE END (indices 17-20)
# so the existing indices 0-16 are untouched. When adding columns here, also bump
# the slice in vector_search (which appends a computed `distance` after them).
MEMORY_COLUMNS = "id, category, title, content, summary, tags, metadata, embedding, status, priority, source, related_ids, entities, access_count, expires_at, created_at, updated_at, created_by, approval_status, approved_by, approved_at, pending"

# Number of columns MEMORY_COLUMNS selects (index of the first appended,
# non-memory column such as vector_search's `distance`).
MEMORY_COLUMN_COUNT = 22

# Un-adapted imports are inert: excluded from rules, search, session context and
# the sync snapshot. COALESCE covers rows written before the column existed.
NOT_PENDING = "NOT COALESCE(pending, FALSE)"

# Staging notes are short-lived working state. Every read that serves recall -
# search, listing, the digest corpus - leaves them out unless the caller asks.
# The category value is a constant, not caller input, so it is inlined.
STAGING_CATEGORY = "staging"
NOT_STAGING = f"category <> '{STAGING_CATEGORY}'"


def _row_to_memory(row, include_embedding: bool = False) -> Memory:
    """Convert a DB row tuple into a Memory domain model."""
    metadata = None
    if row[6]:
        try:
            metadata = json.loads(row[6]) if isinstance(row[6], str) else row[6]
        except (json.JSONDecodeError, TypeError):
            metadata = None

    data = {
        "id": row[0],
        "category": row[1],
        "title": row[2],
        "content": row[3],
        "summary": row[4],
        "tags": row[5] or [],
        "metadata": metadata,
        "status": row[8],
        "priority": row[9],
        "source": row[10],
        "related_ids": row[11] or [],
        "entities": row[12] or [],
        "access_count": row[13],
        "expires_at": aware_utc(row[14]),
        "created_at": aware_utc(row[15]),
        "updated_at": aware_utc(row[16]),
        # Approval lifecycle (v3). Defensive length checks keep this working if a
        # caller ever passes a legacy-shaped row; approval_status never goes None
        # (the model requires a str), so a missing value reads as "approved" -
        # i.e. enforced, matching pre-v3 behavior.
        "created_by": row[17] if len(row) > 17 else None,
        "approval_status": row[18] if len(row) > 18 and row[18] is not None else "approved",
        "approved_by": row[19] if len(row) > 19 else None,
        "approved_at": aware_utc(row[20]) if len(row) > 20 else None,
        # Import adaptation gate (v4); legacy-shaped rows read as not pending.
        "pending": bool(row[21]) if len(row) > 21 and row[21] is not None else False,
    }
    if include_embedding:
        data["embedding"] = row[7]
    return Memory(**data)


class MemoryRepository:
    """All memory-related SQL operations, centralized."""

    # ---------- Insert ----------

    def insert(
        self,
        project: str,
        memory_id: str,
        category: str,
        title: str,
        content: str,
        summary: str | None,
        tags: list[str],
        metadata: dict | None,
        embedding: list[float],
        priority: int,
        source: str,
        related_ids: list[str],
        entities: list[str],
        expires_at: datetime | None,
        status: str = "active",
        created_by: str | None = None,
        approval_status: str = "approved",
        pending: bool = False,
        approved_by: str | None = None,
        approved_at: datetime | None = None,
        created_at: datetime | None = None,
        updated_at: datetime | None = None,
    ) -> Memory:
        """Insert a memory. The two timestamps default to now; an import passes
        the originals, because a row re-dated on arrival would beat a real edit
        made elsewhere in the meantime."""
        with connect(project) as conn:
            conn.execute(
                f"""
                INSERT INTO memories (id, category, title, content, summary, tags, metadata, embedding, status, priority, source, related_ids, entities, expires_at, created_by, approval_status, pending, approved_by, approved_at, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, {UTC_NOW_SQL}), COALESCE(?, {UTC_NOW_SQL}))
                """,
                [
                    memory_id, category, title, content, summary, tags,
                    json.dumps(metadata) if metadata else None,
                    embedding, status, priority, source, related_ids, entities, to_utc(expires_at),
                    created_by, approval_status, pending,
                    approved_by, to_utc(approved_at), to_utc(created_at), to_utc(updated_at),
                ],
            )
            row = conn.execute(
                f"SELECT {MEMORY_COLUMNS} FROM memories WHERE id = ?", [memory_id]
            ).fetchone()
        return _row_to_memory(row)

    # ---------- Read ----------

    def get_by_id(self, project: str, memory_id: str) -> Memory | None:
        with connect(project) as conn:
            row = conn.execute(
                f"SELECT {MEMORY_COLUMNS} FROM memories WHERE id = ?", [memory_id]
            ).fetchone()
        return _row_to_memory(row) if row else None

    def get_by_title(
        self, project: str, title: str, status: str = "active",
        include_staging: bool = False,
    ) -> Memory | None:
        staging_clause = "" if include_staging else f" AND {NOT_STAGING}"
        with connect(project) as conn:
            row = conn.execute(
                f"SELECT {MEMORY_COLUMNS} FROM memories "
                f"WHERE title = ? AND status = ?{staging_clause}",
                [title, status],
            ).fetchone()
        return _row_to_memory(row) if row else None

    def get_rules(
        self, project: str, enforce_approval: bool = False
    ) -> tuple[list[Memory], list[Memory]]:
        """Return (mandatory_rules, forbidden_rules) as typed Memory lists.

        Deliberately has NO LIMIT: rules must always load completely. Every
        active rule is returned so session start, the per-message hook, and
        memory_get_rules apply the full rule set - never a top-N subset.

        When enforce_approval is True (server mode) only approved rules are
        returned; when False (local mode) every active rule is returned, exactly
        as before the approval columns existed.
        """
        where_approval = " AND approval_status = 'approved'" if enforce_approval else ""
        with connect(project) as conn:
            rows = conn.execute(
                f"""
                SELECT {MEMORY_COLUMNS} FROM memories
                WHERE category IN ('mandatory_rules', 'forbidden_rules')
                  AND status = 'active' AND {NOT_PENDING}{where_approval}
                ORDER BY priority DESC, created_at ASC
                """
            ).fetchall()

        mandatory: list[Memory] = []
        forbidden: list[Memory] = []
        for row in rows:
            mem = _row_to_memory(row)
            if mem.category.value == "mandatory_rules":
                mandatory.append(mem)
            else:
                forbidden.append(mem)
        return mandatory, forbidden

    def rules_by_approval(self, project: str, approval_status: str) -> list[Memory]:
        """Active rules in a given approval state (e.g. 'proposed'). Used by the
        admin moderation queue; indexed by idx_memories_approval."""
        with connect(project) as conn:
            rows = conn.execute(
                f"""
                SELECT {MEMORY_COLUMNS} FROM memories
                WHERE category IN ('mandatory_rules', 'forbidden_rules')
                  AND status = 'active' AND {NOT_PENDING} AND approval_status = ?
                ORDER BY priority DESC, created_at ASC
                """,
                [approval_status],
            ).fetchall()
        return [_row_to_memory(r) for r in rows]

    def get_recent_by_category(
        self, project: str, category: str, since: datetime, limit: int | None = 20
    ) -> list[Memory]:
        """Memories in a category since a cutoff. `limit=None` returns them all -
        session context must be complete, never a top-N sample."""
        clause = "LIMIT ?" if limit is not None else ""
        params: list = [category, to_utc(since)]
        if limit is not None:
            params.append(limit)
        with connect(project) as conn:
            rows = conn.execute(
                f"""
                SELECT {MEMORY_COLUMNS} FROM memories
                WHERE category = ? AND status = 'active' AND {NOT_PENDING}
                  AND created_at >= ?
                ORDER BY created_at DESC
                {clause}
                """,
                params,
            ).fetchall()
        return [_row_to_memory(r) for r in rows]

    def get_active_by_category(
        self, project: str, category: str, limit: int | None = 10
    ) -> list[Memory]:
        """Active memories in a category. `limit=None` returns them all."""
        clause = "LIMIT ?" if limit is not None else ""
        params: list = [category]
        if limit is not None:
            params.append(limit)
        with connect(project) as conn:
            rows = conn.execute(
                f"""
                SELECT {MEMORY_COLUMNS} FROM memories
                WHERE category = ? AND status = 'active' AND {NOT_PENDING}
                ORDER BY priority DESC, updated_at DESC
                {clause}
                """,
                params,
            ).fetchall()
        return [_row_to_memory(r) for r in rows]

    def list(
        self, project: str, filters: MemoryFilter, pagination: Pagination
    ) -> tuple[list[Memory], int]:
        """Return (memories, total_count) applying filters and pagination."""
        conditions = ["status = ?"]
        params: list = [filters.status]

        if filters.category:
            conditions.append("category = ?")
            params.append(filters.category)
        elif not filters.include_staging:
            conditions.append(NOT_STAGING)

        if filters.tags:
            tag_conditions = ["list_contains(tags, ?)"] * len(filters.tags)
            conditions.append(f"({' OR '.join(tag_conditions)})")
            params.extend(filters.tags)

        if filters.status == "active":
            conditions.append(f"(expires_at IS NULL OR expires_at > {UTC_NOW_SQL})")

        # None means "both"; False hides un-adapted imports; True shows only them.
        if filters.pending is False:
            conditions.append(NOT_PENDING)
        elif filters.pending is True:
            conditions.append("COALESCE(pending, FALSE)")

        where = " AND ".join(conditions)

        with connect(project) as conn:
            # Cleanup expired as a side-effect (only when listing active)
            if filters.status == "active":
                conn.execute(
                    "UPDATE memories SET status = 'expired' "
                    f"WHERE expires_at IS NOT NULL AND expires_at <= {UTC_NOW_SQL} AND status = 'active'"
                )

            total = conn.execute(
                f"SELECT COUNT(*) FROM memories WHERE {where}", params
            ).fetchone()[0]

            query_sql = (
                f"SELECT {MEMORY_COLUMNS} FROM memories WHERE {where} "
                f"ORDER BY {pagination.sort_by} {pagination.sort_order} "
                f"LIMIT ? OFFSET ?"
            )
            page_params = params + [pagination.limit, pagination.offset]
            rows = conn.execute(query_sql, page_params).fetchall()

        return [_row_to_memory(r) for r in rows], total

    def all_for_categories(
        self, project: str, categories: list[str], include_pending: bool = False,
    ) -> list[Memory]:
        """Every memory in the given categories, any status. Used for sync export.

        Un-adapted imports are excluded by default: they still carry another
        project's specifics, so committing them would push that project's
        wording to every teammate. They ship once they have been adapted.
        """
        if not categories:
            return []
        placeholders = ",".join("?" * len(categories))
        pending_clause = "" if include_pending else f" AND {NOT_PENDING}"
        with connect(project) as conn:
            rows = conn.execute(
                f"SELECT {MEMORY_COLUMNS} FROM memories "
                f"WHERE category IN ({placeholders}){pending_clause} ORDER BY id",
                categories,
            ).fetchall()
        return [_row_to_memory(r) for r in rows]

    def pending_memories(self, project: str) -> list[Memory]:
        """Imports waiting to be rewritten for this project, oldest first."""
        with connect(project) as conn:
            rows = conn.execute(
                f"""
                SELECT {MEMORY_COLUMNS} FROM memories
                WHERE COALESCE(pending, FALSE) AND status = 'active'
                ORDER BY created_at ASC
                """
            ).fetchall()
        return [_row_to_memory(r) for r in rows]

    def count_pending(self, project: str) -> int:
        with connect(project) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM memories "
                "WHERE COALESCE(pending, FALSE) AND status = 'active'"
            ).fetchone()
        return int(row[0]) if row else 0

    def corpus(self, project: str, categories: list[str] | None = None) -> list[Memory]:
        """Every memory a digest may review: active, adapted, this project's own.

        Un-adapted imports are excluded deliberately - they are already waiting
        on their own review (`memory_pending_list`), and a digest that proposed
        merging one into a live rule would put another project's wording into
        force through the back door. Archived rows are excluded because a digest
        reviews what is in force, not the audit trail.
        """
        where = ["status = 'active'", NOT_PENDING]
        params: list = []
        # Working notes are not knowledge to consolidate; they leave with their task.
        if not categories:
            where.append(NOT_STAGING)
        if categories:
            where.append(f"category IN ({','.join('?' * len(categories))})")
            params.extend(categories)
        with connect(project) as conn:
            rows = conn.execute(
                f"SELECT {MEMORY_COLUMNS} FROM memories WHERE {' AND '.join(where)} "
                "ORDER BY category, priority DESC, created_at",
                params,
            ).fetchall()
        return [_row_to_memory(r) for r in rows]

    def similar_pairs(
        self, project: str, max_distance: float = 0.25, limit: int = 300,
    ) -> list[tuple[str, str, float]]:
        """Pairs of active memories whose embeddings sit within `max_distance`.

        A self-join is O(n^2) in the number of memories, which is the right
        trade here: a project's corpus is tens to low hundreds of rows, the
        distance is computed in DuckDB, and an HNSW probe per row would need one
        query each to find the same pairs. `limit` caps the answer so a corpus
        that is largely one topic cannot return a quadratic result set.

        Rows with no embedding are skipped rather than treated as distant: a
        NULL there means the model never ran, not that the text is unrelated.
        """
        with connect(project) as conn:
            rows = conn.execute(
                f"""
                SELECT a.id, b.id,
                       array_cosine_distance(a.embedding, b.embedding) AS distance
                FROM memories a JOIN memories b ON a.id < b.id
                WHERE a.status = 'active' AND b.status = 'active'
                  AND NOT COALESCE(a.pending, FALSE) AND NOT COALESCE(b.pending, FALSE)
                  AND a.category <> '{STAGING_CATEGORY}' AND b.category <> '{STAGING_CATEGORY}'
                  AND a.embedding IS NOT NULL AND b.embedding IS NOT NULL
                  AND array_cosine_distance(a.embedding, b.embedding) <= ?
                ORDER BY distance
                LIMIT ?
                """,
                [max_distance, limit],
            ).fetchall()
        return [(r[0], r[1], float(r[2])) for r in rows]

    def vector_search(
        self, project: str, query_embedding: list[float], status: str, limit: int,
        include_staging: bool = False,
    ) -> list[tuple[Memory, float]]:
        """Return list of (memory, cosine_distance) pairs, ordered by distance asc.

        Staging notes are filtered here rather than after scoring, so they never
        take an oversampled slot a real memory would have filled.
        """
        staging_clause = "" if include_staging else f"AND {NOT_STAGING}"
        with connect(project) as conn:
            rows = conn.execute(
                f"""
                SELECT {MEMORY_COLUMNS},
                       array_cosine_distance(embedding, ?::FLOAT[384]) AS distance
                FROM memories
                WHERE status = ? AND {NOT_PENDING} {staging_clause}
                  AND (expires_at IS NULL OR expires_at > {UTC_NOW_SQL})
                ORDER BY array_cosine_distance(embedding, ?::FLOAT[384])
                LIMIT ?
                """,
                [query_embedding, status, query_embedding, limit],
            ).fetchall()

        results: list[tuple[Memory, float]] = []
        for row in rows:
            memory = _row_to_memory(row[:MEMORY_COLUMN_COUNT])
            distance = row[MEMORY_COLUMN_COUNT]
            results.append((memory, distance))
        return results

    # ---------- Update ----------

    def update(self, project: str, memory_id: str, fields: dict) -> Memory:
        """Apply a set of field updates. fields keys map to column names.

        Caller is responsible for serializing metadata (e.g. json.dumps).
        `updated_at` becomes now unless `fields` carries one, as an import does.
        """
        if not fields:
            return self.get_by_id(project, memory_id)

        set_parts = [f"{k} = ?" for k in fields]
        if "updated_at" not in fields:
            set_parts.append(f"updated_at = {UTC_NOW_SQL}")
        values = [
            to_utc(v) if isinstance(v, datetime) else v for v in fields.values()
        ] + [memory_id]

        with connect(project) as conn:
            conn.execute(
                f"UPDATE memories SET {', '.join(set_parts)} WHERE id = ?",
                values,
            )
            row = conn.execute(
                f"SELECT {MEMORY_COLUMNS} FROM memories WHERE id = ?", [memory_id]
            ).fetchone()
        return _row_to_memory(row)

    def increment_access(self, project: str, memory_id: str) -> None:
        with connect(project) as conn:
            conn.execute(
                "UPDATE memories SET access_count = access_count + 1 WHERE id = ?",
                [memory_id],
            )

    # ---------- Delete ----------

    def soft_delete(self, project: str, memory_id: str) -> None:
        with connect(project) as conn:
            conn.execute(
                f"UPDATE memories SET status = 'archived', updated_at = {UTC_NOW_SQL} WHERE id = ?",
                [memory_id],
            )

    def hard_delete(self, project: str, memory_id: str) -> None:
        with connect(project) as conn:
            conn.execute("DELETE FROM memories WHERE id = ?", [memory_id])

    # ---------- Staging ----------

    def staging_for_task(self, project: str, task_id: str, limit: int) -> list[Memory]:
        """A task's live staging notes, oldest first, at most `limit`."""
        with connect(project) as conn:
            rows = conn.execute(
                f"""
                SELECT {MEMORY_COLUMNS} FROM memories
                WHERE category = '{STAGING_CATEGORY}' AND status = 'active'
                  AND json_extract_string(metadata, '$.task_id') = ?
                ORDER BY created_at ASC
                LIMIT ?
                """,
                [task_id, limit],
            ).fetchall()
        return [_row_to_memory(r) for r in rows]

    def staging_live(self, project: str, limit: int) -> list[Memory]:
        """Every unexpired staging note, newest first, at most `limit`."""
        with connect(project) as conn:
            rows = conn.execute(
                f"""
                SELECT {MEMORY_COLUMNS} FROM memories
                WHERE category = '{STAGING_CATEGORY}' AND status = 'active'
                  AND (expires_at IS NULL OR expires_at > {UTC_NOW_SQL})
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                [limit],
            ).fetchall()
        return [_row_to_memory(r) for r in rows]

    def delete_staging_for_task(self, project: str, task_id: str) -> int:
        """Remove every staging row of a task in one statement; returns the count.

        Set-based on purpose: nothing hangs off a memory delete (no ORM hooks,
        no tombstone - staging never reaches the snapshot), so there is no
        tracked path to keep.
        """
        with connect(project) as conn:
            row = conn.execute(
                f"""
                DELETE FROM memories
                WHERE category = '{STAGING_CATEGORY}'
                  AND json_extract_string(metadata, '$.task_id') = ?
                RETURNING id
                """,
                [task_id],
            ).fetchall()
        return len(row)

    def purge_expired_staging(self, project: str) -> int:
        """Remove staging rows past their expiry in one statement."""
        with connect(project) as conn:
            rows = conn.execute(
                f"""
                DELETE FROM memories
                WHERE category = '{STAGING_CATEGORY}'
                  AND expires_at IS NOT NULL AND expires_at <= {UTC_NOW_SQL}
                RETURNING id
                """
            ).fetchall()
        return len(rows)

    # ---------- Counts ----------

    def count_active(self, project: str) -> int:
        with connect(project) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM memories WHERE status = 'active'"
            ).fetchone()[0]

    # ---------- Iteration for batch ops (e.g. re-embed) ----------

    def iter_active(self, project: str):
        """Yield all active memories. Used by reembed."""
        with connect(project) as conn:
            rows = conn.execute(
                f"SELECT {MEMORY_COLUMNS} FROM memories WHERE status = 'active'"
            ).fetchall()
        for row in rows:
            yield _row_to_memory(row)

    def update_embedding(self, project: str, memory_id: str, embedding: list[float]) -> None:
        with connect(project) as conn:
            conn.execute(
                f"UPDATE memories SET embedding = ?, updated_at = {UTC_NOW_SQL} WHERE id = ?",
                [embedding, memory_id],
            )
