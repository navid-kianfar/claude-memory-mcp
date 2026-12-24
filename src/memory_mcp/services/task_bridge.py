"""The task bridge: mirror a memory project's task list onto a remote board.

Provider-agnostic since the TaskProvider interface landed - it holds a provider,
never a platform client, and every call routes through the link's provider. The
file was called asoode_bridge.py while asoode was the only implementation.

A MEMORY PROJECT LINKS TO WORK PACKAGES, NEVER TO A PROJECT. asoode's hierarchy
is project -> work package (board) -> list (column) -> task, and there is no route
that attaches a task to a project: POST /tasks/:listId/create is the only create
path, and a listId exists only inside a work package. "Linked to an asoode
project" is therefore not a state the API can represent - which is why bootstrap
CREATES a work package and attach RESOLVES one, and why project_links keys on
remote_work_package_id.

This generalises past asoode, and the planned provider interface must keep it:
every platform worth supporting has a mandatory container between the workspace
and the task - Asana project/section, Monday board/group, Trello board/list, Jira
project plus issue type. A provider with one implicit container supplies it; the
interface never makes the container optional.

Two operations, both safe to re-run:

`bootstrap` finds or creates the asoode project and its work package, works out
which board list each task state belongs in, and stores the result as a
`project_links` row. The work package carries `externalRef = <project_uid>`, so a
second bootstrap of the same memory project returns the same board rather than
adding another one.

`push` mirrors local tasks onto that board, each carrying `externalRef = <task
id>`. asoode returns the existing task for a repeated key, which makes the same
call serve as both create and lookup - so no local mapping table is needed to
stay idempotent, and a re-push after a crash cannot double anything.

The flusher (`flush` / `_flush_row`) is the outbound half: every local mutation
lands in the outbox as an op, and each op maps onto the provider calls that make
the remote card match - state, fields, labels, assignee, parent, comments,
attachments, time, archive, delete. A card created by the flusher gets EVERY
field the local task already has, not just its title.

The inbound half is `reconcile` / `import_board` below, driven by the daemon's
socket subscription and its catch-up sweep. It only CREATES: a task on both
sides is never overwritten, because that needs the two-sided conflict policy
that is still an open decision. `import_all` is the explicit path that does
overwrite title and state.
"""

import contextlib
import json
import logging
import os
import posixpath
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from memory_mcp.asoode import get_endpoints
from memory_mcp.exceptions import MemoryMCPError
from memory_mcp.providers import (
    Container, ProviderAuthError, ProviderError, ProviderNotFoundError, RemoteTimeEntry,
    TaskProvider,
    TransientProviderError,
)
from memory_mcp.repositories.task_repository import OutboxDamagedError
from memory_mcp.services.echo_log import EchoLog
from memory_mcp.db.registry import (
    _UNSET,
    _normalise_match_path,
    _validate_match_paths,
    delete_project_link,
    get_default_project_link,
    get_project_links,
    get_setting,
    get_sync_pause,
    set_setting,
    update_project_link,
    upsert_project_link,
)
from memory_mcp.models import (
    CreateTaskRequest, TaskFilter, TaskSource, TaskState, UpdateTaskRequest,
)
from memory_mcp.repositories.task_repository import (
    ImportedTimeEntry, LocalTimeEntry, RemoteTimeMatch, SyncedTimeTotal,
)

# How many batches one flush call will drain before handing back. Bounded so a
# project that is being written to continuously cannot pin the flusher thread.
_MAX_FLUSH_PASSES = 20

# Task fields `update_fields` carries, in the shared vocabulary.
_FIELD_KEYS = frozenset({
    "title", "description", "priority", "due_at", "begin_at", "end_at",
    "estimated_minutes",
})

logger = logging.getLogger(__name__)

# Board-list titles a state maps onto, in preference order. asoode's Kanban
# template names its columns in English; anything unmatched falls back to the
# first list, because `state` - not the column - is what the local store means.
_LIST_ALIASES = {
    "todo": ("to do", "todo", "backlog", "new"),
    "in_progress": ("in progress", "doing", "wip"),
    "done": ("done", "complete", "completed", "finished"),
    "paused": ("paused", "on hold", "hold"),
    "blocked": ("blocked", "impediment"),
    "cancelled": ("cancelled", "canceled", "dropped"),
    "duplicate": ("duplicate",),
    "incomplete": ("incomplete",),
    "blocker": ("blocker",),
}


# The columns a board we create should have, and the colour each one carries.
#
# The hexes are NOT invented: they are six of the twelve swatches asoode's own
# board-column picker offers (AVAILABLE_COLORS in the frontend's
# WpBoardColumn.tsx), so a board this code builds is indistinguishable from one
# a person built with the picker. #59a8ef is additionally asoode's own
# In-Progress colour across its Gantt, calendar, list and roadmap views.
#
# Asked for by the user on 2026-09-05: "when creating the lists for the board,
# use the color from the pre selected list we have" - backlog gray, todo yellow,
# in progress blue, done green, cancelled red.
#
# Order matters: it is the order the columns are created in, so a board that is
# missing several gets them left to right the way a person reads a board.
BOARD_COLUMNS: tuple[tuple[str, str], ...] = (
    ("Backlog", "#626971"),      # slate gray
    ("To Do", "#fbb900"),        # yellow
    ("In Progress", "#59a8ef"),  # blue
    ("Done", "#4caf50"),         # green
    ("Cancelled", "#f44336"),    # red
)


def _comment_text(comment: dict) -> str:
    """What the board shows for a local comment.

    A rule or a decision pinned to a task must not read as chatter there any
    more than it does here, and the author matters when several agents write
    to one card.

    The kind gets its OWN line rather than sitting inline. Comment bodies are
    markdown now, so `[decision] ## Heading` would push the heading off the
    start of its line and render it as literal text - the one part of the
    comment the prefix was meant to dignify.
    """
    body = comment.get("body") or ""
    kind = (comment.get("kind") or "note").strip().lower()
    if kind and kind != "note":
        body = f"**[{kind}]**\n\n{body}"
    author = (comment.get("author") or "").strip()
    if author:
        body = f"{body}\n\n— {author}"
    return body


def build_state_list_map(board: Container) -> tuple[dict[str, str], str | None]:
    """Map each local task state to a board list id.

    Returns (map, default_list_id). Matching is by column title, and ONLY states
    with a real column get an entry.

    A state with no column is deliberately absent rather than pointed at the
    first one. The rule is "if there is a column for that status, move the task
    there" - so a board with To Do / In Progress / Done leaves a blocked task
    exactly where it sits, instead of yanking it into Backlog and losing the
    position someone put it in. Six of the nine states used to map to the same
    fallback column, which made a state change look like a demotion.

    `default_list_id` is still returned, because CREATING a task needs some
    column even when its state has none.
    """
    groups = list(board.groups)
    if not groups:
        return {}, None
    by_title = {g.title.strip().lower(): g.id for g in groups}
    default_id = groups[0].id
    mapping: dict[str, str] = {}
    for state, aliases in _LIST_ALIASES.items():
        for alias in aliases:
            if alias in by_title:
                mapping[state] = by_title[alias]
                break
    return mapping, default_id


#: `_resolve_local`'s answer for a card whose externalRef names a task that was
#: deleted HERE - distinct from None ("never seen"), which creates.
_DELETED_HERE = "__deleted_here__"

#: Where Claude Code puts agent worktrees INSIDE a repository. A path an agent
#: passes from one (`<root>/.claude/worktrees/<name>/frontend/x.tsx`) names the
#: same subtree as `frontend/x.tsx` in the main checkout, so routing strips it.
_WORKTREE_PREFIX = (".claude", "worktrees")

#: app_settings key holding the path->board bindings a committed manifest
#: proposed for a project. Machine-local, never applied on its own.
_PROPOSALS_KEY = "link_proposals:{slug}"

#: A committed manifest is shared text, so an import is bounded before it is
#: stored: a runaway or hostile file cannot bloat the registry.
_MAX_PROPOSALS = 200


class LinkNotFoundError(MemoryMCPError):
    """A link id that is not one of this project's links."""


class SyncPausedError(MemoryMCPError):
    """An explicit board call refused because sync is paused for the project.

    Only the calls a person asks for raise it (push, import). The background
    paths - the flusher, reconcile, the time backfill - simply do nothing while
    paused, so nothing in the daemon log or a task reply turns into an error.
    """

    def __init__(self, slug: str) -> None:
        super().__init__(
            f"Sync with the board is paused for '{slug}'. Local changes are being "
            "kept in the queue; resume sync first (memory_asoode_resume via "
            "memory_more, or "
            f"`memory-mcp asoode resume {slug}`) and they will go out together."
        )


class RoutingError(ProviderError, MemoryMCPError):
    """A task or link change refused because it cannot be routed safely.

    A ProviderError, so every caller that already catches one (and the tests
    that expect one) keeps working; also a MemoryMCPError, because the fault is
    the request - a wrong board name, a path outside the repo, a tie - not the
    platform, so the HTTP layer answers 400 and not 500.
    """


def _board_name(link: dict) -> str:
    """What a person calls a board: its label, else its work package id."""
    return link.get("label") or link.get("remote_work_package_id") or "?"


def _candidate(link: dict) -> dict:
    return {
        "link_id": link["id"],
        "board": _board_name(link),
        "match_paths": list(link.get("match_paths") or []),
        "is_default": bool(link.get("is_default")),
    }


def _paths_key(paths) -> tuple[str, ...]:
    """match_paths compared as a routing table: order-free, normalised, and an
    entry the router could never honour kept verbatim so it still differs."""
    out = set()
    for entry in paths or []:
        try:
            out.add(_normalise_match_path(entry))
        except MemoryMCPError:
            out.add(str(entry))
    return tuple(sorted(out))


def _same_board(link: dict, entry: dict) -> bool:
    """Is a manifest entry about this live link? The work package id is the
    identity; base_url only disambiguates when both sides carry one."""
    if (link.get("remote_work_package_id") or "") != (entry.get("remote_work_package_id") or ""):
        return False
    ours = (link.get("base_url") or "").rstrip("/")
    theirs = (entry.get("base_url") or "").rstrip("/")
    return not ours or not theirs or ours == theirs


# ---------- time read back from the board ----------

#: How many cards one import reads the logged time of. Each is a network call
#: and an import runs after every mirror, so it is capped; a board with more
#: cards behind is finished by the imports that follow, because a card whose
#: time has caught up is never read again.
TIME_READS_PER_IMPORT = 50

#: The same cap for the once-per-link catch-up, which runs on its own thread.
#: A board past it is not marked caught up, so the next daemon start continues.
TIME_READS_PER_BACKFILL = 1000

#: Registry setting, per link, recording that its cards' time was caught up.
TIME_BACKFILL_SETTING_PREFIX = "time_backfill_done:link:"

#: A stretch we sent and read back is the same stretch within this. The board
#: keeps milliseconds and the local clock microseconds; a real second stretch
#: that starts and ends within a second of another does not exist.
SAME_STRETCH_TOLERANCE = timedelta(seconds=1)

_MILLISECONDS_PER_MINUTE = 60_000


#: Bulk sync bounds. Every read is capped; past a cap the sync refuses and asks
#: for `task_ids` rather than syncing part of a board's history.
BULK_TASK_LIMIT = 5000
BULK_ROW_LIMIT = 50_000
BULK_OUTBOX_LIMIT = 2000

#: How long a bulk import is waited for, and how often its job is read.
BULK_JOB_DEADLINE_SECONDS = 600
BULK_POLL_SECONDS = 1.5


@dataclass(frozen=True)
class TimeImportPlan:
    """What one time import writes: the board's stretches that are new here, and
    ours the board turned out to hold already."""

    imported: tuple[ImportedTimeEntry, ...]
    matched: tuple[RemoteTimeMatch, ...]


def _local_clock(instant: datetime) -> datetime:
    """An aware instant in the store's clock: naive, machine-local - the inverse
    of what the provider does on the way out."""
    return instant.astimezone().replace(tzinfo=None)


def _is_behind(reported_minutes: int | None, mirrored_milliseconds: int) -> bool:
    """Whether a card reports more time than this side knows the board holds.

    Rounded half-up to whole minutes, the way the board rounds its own total,
    so a card whose every stretch is already here is never read again. A card
    that reports no total at all has to be read to find out.
    """
    if reported_minutes is None:
        return True
    half_minute = _MILLISECONDS_PER_MINUTE // 2
    known_minutes = (mirrored_milliseconds + half_minute) // _MILLISECONDS_PER_MINUTE
    return reported_minutes > known_minutes


def _same_stretch(
    candidates: Sequence[LocalTimeEntry], begin: datetime, end: datetime,
) -> LocalTimeEntry | None:
    """The local stretch with these bounds, within SAME_STRETCH_TOLERANCE."""
    return next(
        (
            entry for entry in candidates
            if abs(entry.begin_at - begin) <= SAME_STRETCH_TOLERANCE
            and abs(entry.end_at - end) <= SAME_STRETCH_TOLERANCE
        ),
        None,
    )


def plan_time_import(
    remote_by_task: Mapping[str, Sequence[RemoteTimeEntry]],
    local: Sequence[LocalTimeEntry],
) -> TimeImportPlan:
    """Decide which of the board's stretches to record here.

    Keyed by LOCAL task id. Two identities, in order of trust:

    1. The board's entry id, once we hold it. A stretch imported before, or one
       of ours already matched, is skipped - that is what makes a re-import add
       nothing.
    2. The bounds, for a stretch of ours that went OUT: the board gave it an id
       we never learned, because the send route does not return one. Matched
       one to one, so two identical stretches on the board stay two.

    Anything else is new here, and is imported.
    """
    known_remote_ids = frozenset(entry.remote_id for entry in local if entry.remote_id)
    unclaimed: dict[str, list[LocalTimeEntry]] = {}
    for entry in local:
        if entry.remote_id is None:
            unclaimed.setdefault(entry.task_id, []).append(entry)

    arriving = tuple(
        (task_id, remote)
        for task_id, entries in remote_by_task.items()
        for remote in entries
        if remote.id not in known_remote_ids
    )
    imported: list[ImportedTimeEntry] = []
    matched: list[RemoteTimeMatch] = []
    seen: set[str] = set()
    for task_id, remote in arriving:
        if remote.id in seen:
            continue
        seen.add(remote.id)
        begin = _local_clock(remote.begin)
        end = _local_clock(remote.end)
        candidates = unclaimed.get(task_id, [])
        twin = _same_stretch(candidates, begin, end)
        if twin is not None:
            candidates.remove(twin)
            matched.append(RemoteTimeMatch(entry_id=twin.id, remote_id=remote.id))
            continue
        imported.append(ImportedTimeEntry(
            task_id=task_id, remote_id=remote.id,
            begin_at=begin, end_at=end, manual=remote.manual,
        ))
    return TimeImportPlan(imported=tuple(imported), matched=tuple(matched))


#: Ops a held archive must be sent before: their effect is not limited to the
#: row's own task (a delete removes a tree, a move carries one).
_BATCH_BARRIER_OPS = frozenset({"delete", "move", "parent"})


@dataclass
class _FlushTally:
    """What one flush pass did, row by row."""

    flushed: int = 0
    failed: int = 0
    skipped: int = 0
    abandoned: int = 0
    reason: str | None = None

    def result(self, remaining: int) -> dict:
        answer: dict = {
            "flushed": self.flushed, "failed": self.failed, "skipped": self.skipped,
            "abandoned": self.abandoned, "remaining": remaining,
        }
        if self.reason:
            answer["reason"] = self.reason
        return answer


@dataclass(frozen=True)
class _BatchedArchive:
    """One archive row's place in a bulk archive call."""

    link_id: int
    archived: bool
    remote_id: str
    provider: TaskProvider


class _ArchiveBatch:
    """Archive rows held back to go out as one bulk call per (link, archived).

    Insertion-ordered, so rows settle in the order they were queued.
    """

    def __init__(self) -> None:
        self._groups: dict[tuple[int, bool], list[tuple[dict, _BatchedArchive]]] = {}
        self._task_ids: set[str] = set()

    def add(self, row: dict, entry: _BatchedArchive) -> None:
        key = (entry.link_id, entry.archived)
        self._groups.setdefault(key, []).append((row, entry))
        self._task_ids.add(row["task_id"])

    def holds(self, task_id: str) -> bool:
        return task_id in self._task_ids

    def groups(self) -> tuple[tuple[tuple[dict, _BatchedArchive], ...], ...]:
        return tuple(tuple(group) for group in self._groups.values())

    def clear(self) -> None:
        self._groups.clear()
        self._task_ids.clear()


class TaskBridge:
    def __init__(
        self, project_service, task_service, provider: TaskProvider | None = None,
        outbox_repo=None, attachment_repo=None,
    ):
        self._projects = project_service
        self._tasks = task_service
        self._provider = provider
        self._outbox = outbox_repo
        self._attachments = attachment_repo
        # One flush per project at a time, whoever calls it. The background
        # mirror had a lock; a direct flush() bypassed it, so a manual flush
        # could race the mirror and both would DELETE the same outbox row -
        # DuckDB fails that with "Failed to delete all rows from index". The
        # lock belongs HERE, where every flush passes, not at one call site.
        self._flush_locks: dict[str, threading.Lock] = {}
        # One time import per project at a time, around its local read and
        # write only - never around the network, so a long catch-up does not
        # hold every reconcile of the project behind it.
        self._time_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        # What we have just written to the remote, so the socket can ignore the
        # broadcast of our own change. asoode does no actor exclusion and drops
        # the actor id before the client sees it, so the writer has to say.
        self.echo = EchoLog()
        # Seconds between reads of a running bulk import job; a test sets 0.
        self.bulk_poll_seconds = BULK_POLL_SECONDS

    def _flush_lock(self, slug: str) -> threading.Lock:
        with self._locks_guard:
            return self._flush_locks.setdefault(slug, threading.Lock())

    def _time_lock(self, slug: str) -> threading.Lock:
        with self._locks_guard:
            return self._time_locks.setdefault(slug, threading.Lock())

    @property
    def provider(self) -> TaskProvider:
        """The provider for calls that are not scoped to a link.

        `boards()` and a first `bootstrap` have no link to route by, so they use
        this. An explicitly injected provider wins - that is how a test drives
        the whole bridge with one fake - and otherwise the registry's default
        answers.
        """
        if self._provider is not None:
            return self._provider
        from memory_mcp.providers import get_provider

        return get_provider()

    def provider_for(self, link: dict | None) -> TaskProvider:
        """The provider a LINK routes to - the point of the registry.

        One memory project holds links to different platforms at once, so which
        implementation to use is a per-link question. An injected provider still
        overrides, so a fake stays a fake for every link in a test.
        """
        if self._provider is not None:
            return self._provider
        from memory_mcp.providers import provider_for_link

        return provider_for_link(link)

    # Kept so existing callers and tests that say `.client` keep working; the
    # bridge itself no longer uses it.
    @property
    def client(self) -> TaskProvider:
        return self.provider

    # ---------- linking ----------

    def bootstrap(
        self, slug: str, *, project_title: str | None = None,
        board_title: str | None = None, reuse_project_id: str | None = None,
        provider: str | None = None, backfill: bool = False,
        match_paths: list | None = None, is_default: bool | None = None,
    ) -> dict:
        """Create (or find) the asoode project + board for a memory project.

        `reuse_project_id` puts the board inside an existing asoode project
        instead of making a new one - the usual choice when a team already has a
        project and wants this repo as one more board in it.

        `match_paths` binds the board to repo subtrees in the same call (see
        resolve_path). `is_default` follows attach's rule: omitted, the board is
        the default only when the project has none yet.
        """
        # Refused before anything is created remotely, not after.
        _validate_match_paths(match_paths)
        project = self._projects.get(slug)
        title = project_title or project.display_name or slug
        board = board_title or project.display_name or slug

        impl = self.provider_for({"provider": provider} if provider else None)
        if reuse_project_id:
            space = next(
                (s for s in impl.list_spaces() if s.id == reuse_project_id),
                None,
            )
            if space is None:
                raise ProviderError(f"no space with id {reuse_project_id}")
        else:
            space = impl.find_space(title) or impl.create_space(
                title, description=project.description or "",
            )

        # externalRef is what makes this re-runnable: the project's stable uid,
        # so the same memory project always resolves to the same container.
        ref = project.project_uid or slug
        container = impl.create_container(
            board,
            description=f"Tasks mirrored from the {slug} memory project.",
            external_ref=f"memory-mcp:{ref}",
            space_id=space.id,
        )
        project_id, package_id = space.id, container.id
        # Give the board its columns and their colours before the state map is
        # built - a Cancelled column created here is one the map can then find,
        # and a `cancelled` task stops falling back to whatever column is first.
        container = self._ensure_columns(impl, container)
        state_map, default_list = build_state_list_map(container)
        endpoints = get_endpoints()
        link = upsert_project_link(
            slug,
            base_url=endpoints.api_url,
            socket_url=endpoints.socket_url,
            remote_project_id=project_id,
            remote_work_package_id=package_id,
            label=board,
            default_list_id=default_list,
            state_list_map=state_map,
            match_paths=match_paths,
            provider=impl.name,
            is_default=self._default_flag(slug, package_id, is_default),
        )
        self._drop_proposal(slug, link)
        return {
            "link": link,
            "project": {"id": project_id, "title": space.title},
            "work_package": {"id": package_id, "title": container.title},
            "lists": [{"id": g.id, "title": g.title} for g in container.groups],
            "url": f"{endpoints.app_url}/projects/{project_id}",
            **self._backfill_offer(slug, backfill),
        }

    def refresh_state_map(self, slug: str, link: dict | None = None,
                          container: Container | None = None) -> dict:
        """Re-read a board's columns into that link's state -> column map.

        The map is built ONCE at bootstrap and was never refreshed, so a column
        added or renamed afterwards stayed invisible: `_apply_state` looked up
        the state, found no target list, and left the card where it was.
        Concretely, a Cancelled column added on 2026-09-05 never received a
        cancelled task, because the map still held only todo/in_progress/done.

        Renaming is the nastier half - the map keeps a list id whose title has
        changed, so cards move to a column that no longer means what it did and
        nothing looks wrong anywhere.

        `container` is taken when the caller already has one, so refreshing
        costs nothing where the board was fetched anyway. NOT called from
        `_flush_row`: that runs per mutation, and a fetch there would turn every
        task edit into two round trips.
        """
        link = link or get_default_project_link(slug)
        if link is None:
            raise ProviderError(f"'{slug}' is not linked to a board")
        provider = self.provider_for(link)
        if container is None:
            container = provider.fetch_container(link["remote_work_package_id"])
        state_map, default_list = build_state_list_map(container)
        before = link.get("state_list_map") or {}
        if state_map == before:
            return {"changed": False, "state_list_map": before}
        endpoints = get_endpoints()
        upsert_project_link(
            slug,
            base_url=link.get("base_url") or endpoints.api_url,
            socket_url=link.get("socket_url"),
            remote_project_id=link["remote_project_id"],
            remote_work_package_id=link["remote_work_package_id"],
            label=link.get("label"),
            default_list_id=link.get("default_list_id") or default_list,
            default_assignee_id=link.get("default_assignee_id"),
            state_list_map=state_map,
            provider=link.get("provider") or "asoode",
            is_default=bool(link.get("is_default", True)),
        )
        return {
            "changed": True,
            "state_list_map": state_map,
            "added": sorted(set(state_map) - set(before)),
            "removed": sorted(set(before) - set(state_map)),
        }

    def column_plan(self, slug: str) -> list[dict]:
        """What ensure_board_columns WOULD do, changing nothing.

        A board is a shared artefact, so the default answer to "make my columns
        standard" is a preview rather than an edit.

        EVERY linked board, not just the default. A monorepo project has one
        board per app, and reporting on the default alone said "all done" while
        eight boards still had unstyled columns and no Cancelled - which is
        exactly what happened to the asoode project on 2026-09-06.
        """
        links = get_project_links(slug)
        if not links:
            raise ProviderError(f"'{slug}' is not linked to a board")
        out = []
        for link in links:
            board = link.get("label") or link["remote_work_package_id"]
            try:
                provider = self.provider_for(link)
                container = provider.fetch_container(link["remote_work_package_id"])
            except Exception as e:  # noqa: BLE001 - one unreachable board must
                # not hide the plan for the others.
                out.append({"board": board, "error": str(e)})
                continue
            have = {g.title.strip().lower(): g for g in container.groups}
            for title, color in BOARD_COLUMNS:
                group = have.get(title.strip().lower())
                if group is None:
                    out.append({"board": board, "column": title,
                                "action": "create", "color": color})
                elif (group.color or "").strip():
                    out.append({
                        "board": board, "column": title, "action": "keep",
                        "color": group.color,
                        "note": "colour already set - never repainted",
                    })
                else:
                    out.append({"board": board, "column": title,
                                "action": "colour", "color": color})
            for item in self._role_label_plan(provider, container.id):
                out.append({
                    "board": board, "label": item["title"], "action": "recolour",
                    "from": item["from"], "color": item["to"],
                })
        return out

    def ensure_board_columns(self, slug: str) -> dict:
        """Apply BOARD_COLUMNS to EVERY board this project is linked to.

        Separate from `bootstrap` on purpose. Bootstrap styles a board WE just
        created, which is uncontroversial. This one touches a board that already
        existed and may be someone else's, so it is only ever run when asked -
        never on attach, and never on a sweep. It still cannot repaint: the
        provider fills a blank colour and leaves a chosen one alone.
        """
        links = get_project_links(slug)
        if not links:
            raise ProviderError(f"'{slug}' is not linked to a board")
        boards = []
        for link in links:
            name = link.get("label") or link["remote_work_package_id"]
            try:
                provider = self.provider_for(link)
                before = provider.fetch_container(link["remote_work_package_id"])
                after = self._ensure_columns(provider, before)
                relabelled = self._ensure_role_labels(provider, after.id)
                # A column we just created is precisely the staleness the
                # refresh exists for: without it the new Cancelled column
                # would sit there, correct and unused.
                remapped = self.refresh_state_map(slug, link, after)
            except Exception as e:  # noqa: BLE001 - a board that is gone or
                # unreachable is reported, never fatal to the rest.
                boards.append({"board": name, "error": str(e)})
                continue
            boards.append({
                "board": name,
                "columns": [
                    {"title": g.title, "color": g.color} for g in after.groups
                ],
                "added": [
                    g.title for g in after.groups
                    if g.title.strip().lower() not in {
                        b.title.strip().lower() for b in before.groups
                    }
                ],
                "labels_recoloured": [
                    {"title": r["title"], "from": r["from"], "to": r["to"]}
                    for r in relabelled
                ],
                "state_map_refreshed": remapped["changed"],
                "state_list_map": remapped["state_list_map"],
            })
        return {"boards": boards}

    def _role_label_plan(self, provider, container_id: str) -> list[dict]:
        """Role labels off-convention on one board; [] when unsupported."""
        if not getattr(provider, "role_label_plan", None):
            return []
        if not provider.capabilities.supports_labels:
            return []
        try:
            return provider.role_label_plan(container_id)
        except Exception:  # noqa: BLE001 - cosmetics never break a report
            return []

    def _ensure_role_labels(self, provider, container_id: str) -> list[dict]:
        """Repaint off-convention role labels on one board.

        Only `agent:` labels. An ordinary label's colour is somebody's choice
        and is left alone, the same way a column's chosen colour is.
        """
        if not getattr(provider, "ensure_role_label_colors", None):
            return []
        if not provider.capabilities.supports_labels:
            return []
        try:
            return provider.ensure_role_label_colors(container_id)
        except Exception as e:  # noqa: BLE001
            logger.warning("could not fix role labels on %s: %s", container_id, e)
            return []

    def _ensure_columns(self, provider, container: Container) -> Container:
        """Give a board the BOARD_COLUMNS it is missing, with their colours.

        Best-effort and non-fatal: a board with the wrong columns is a cosmetic
        problem, and failing `bootstrap` over it would leave the project
        unlinked - much worse. Re-fetches only when something actually changed.

        The provider does the not-repainting: `ensure_group` fills in a blank
        colour and leaves a set one alone, so re-running this on a board whose
        columns someone has styled changes nothing.
        """
        if not provider.capabilities.supports_group_style:
            return container
        changed = False
        for title, color in BOARD_COLUMNS:
            existing = next(
                (g for g in container.groups
                 if g.title.strip().lower() == title.strip().lower()),
                None,
            )
            # Nothing to do for a column that is present and already coloured.
            if existing is not None and (existing.color or "").strip():
                continue
            try:
                provider.ensure_group(container.id, title, color)
                changed = True
            except Exception as e:  # noqa: BLE001 - never fail a bootstrap on cosmetics
                logger.warning(
                    "could not ensure column %r on %s: %s", title, container.id, e,
                )
        if not changed:
            return container
        try:
            return provider.fetch_container(container.id)
        except Exception:  # noqa: BLE001
            return container

    def _default_flag(self, slug: str, package_id: str, requested: bool | None) -> bool:
        """Whether a board being (re)linked should be the project's default.

        Explicit wins. OMITTED means: the default only if the project has no
        default yet, or this board already is it. Treating "not said" as "yes"
        was the reported bug - attaching a second board for `frontend/**` made
        it the default, and every task with no path followed it there.

        An explicit False on the CURRENT default is refused rather than applied,
        for the same reason update_project_link refuses it.
        """
        links = get_project_links(slug)
        current = next((l for l in links if l["is_default"]), None)
        this_is_default = (
            current is not None and current["remote_work_package_id"] == package_id
        )
        if requested is None:
            return current is None or this_is_default
        if requested is False and this_is_default:
            raise RoutingError(
                f"board {_board_name(current)!r} is the default for '{slug}'. "
                "Promote another board to default instead - a project with "
                "boards and no default cannot route a task that names none."
            )
        return requested

    def attach(
        self, slug: str, *, work_package_id: str | None = None,
        external_ref: str | None = None, label: str | None = None,
        is_default: bool | None = None, match_paths: list | None = None,
        provider: str | None = None, backfill: bool = False,
    ) -> dict:
        """Link a memory project to a board that ALREADY EXISTS. Creates nothing.

        `bootstrap` is for a project with no board yet. This is for the far more
        common case once a workspace is set up: the boards exist - one per app in
        a monorepo, say - and the memory project needs to point at them. Running
        bootstrap there would add a duplicate board beside the real ones.

        One memory project attaches to MANY boards; `is_default` picks the one a
        task with no explicit target routes to, and promoting a link demotes the
        others (see upsert_project_link). Omitted, a board becomes the default
        only when the project has none yet (see _default_flag).

        `match_paths` binds the board to repo subtrees; `None` keeps what a
        re-attached link already holds. A bad entry is refused before the board
        is fetched.
        """
        if not work_package_id and not external_ref:
            raise ProviderError("give work_package_id or external_ref")
        _validate_match_paths(match_paths)

        # Resolve against the platform this link will belong to, not the default:
        # attaching a Trello board must not look for it in asoode.
        impl = self.provider_for({"provider": provider} if provider else None)
        if work_package_id:
            container = impl.fetch_container(work_package_id)
        else:
            found = impl.find_container(external_ref)
            if not found:
                raise ProviderError(
                    f"no board with externalRef {external_ref!r} is visible to this "
                    "credential. `memory-mcp asoode boards` lists what is."
                )
            container = impl.fetch_container(found.id)

        package_id = container.id
        project_id = container.space_id
        if not package_id or not project_id:
            raise ProviderError("the provider returned a container without ids")

        state_map, default_list = build_state_list_map(container)
        endpoints = get_endpoints()
        link = upsert_project_link(
            slug,
            base_url=endpoints.api_url,
            socket_url=endpoints.socket_url,
            remote_project_id=project_id,
            remote_work_package_id=package_id,
            label=label or container.title or package_id,
            is_default=self._default_flag(slug, package_id, is_default),
            default_list_id=default_list,
            state_list_map=state_map,
            match_paths=match_paths,
            provider=impl.name,
        )
        # Linking a board by hand settles whatever a manifest proposed for it.
        self._drop_proposal(slug, link)
        return {
            "link": link,
            "work_package": {"id": package_id, "title": container.title,
                             "external_ref": container.external_ref},
            "project": {"id": project_id},
            "lists": [{"id": g.id, "title": g.title} for g in container.groups],
            "url": f"{endpoints.app_url}/projects/{project_id}",
            "created": False,
            **self._backfill_offer(slug, backfill),
        }

    # ---------- routing ----------
    #
    # THE RULE, stated once: a task goes to the link named by its `link_id`; a
    # task with no link_id goes to the project's DEFAULT link. Defaulting rather
    # than refusing is deliberate - every task created before link_id existed has
    # None, and every single-board project would otherwise stop working. The one
    # case that refuses is a project that has links but no default, because there
    # is then nothing to guess with.

    def resolve_link(self, slug: str, target: str | None) -> int | None:
        """Turn a board name into a link id. None means "use the default".

        `target` may be a link label, a work package externalRef, or a work
        package id - whichever the caller happens to have. Matching is
        case-insensitive on the label because it is the human-typed one.
        """
        if not target or not target.strip():
            return None
        wanted = target.strip().lower()
        links = get_project_links(slug)
        if not links:
            raise RoutingError(
                f"'{slug}' is not linked to any asoode board, so it cannot target "
                f"{target!r}. Attach one with memory_asoode_attach (via memory_more)."
            )
        for link in links:
            if (link.get("label") or "").strip().lower() == wanted:
                return link["id"]
        for link in links:
            if (link.get("remote_work_package_id") or "").lower() == wanted:
                return link["id"]
        known = ", ".join(sorted(l.get("label") or "?" for l in links))
        raise RoutingError(
            f"no board named {target!r} is linked to '{slug}'. Linked boards: {known}."
        )

    # ---------- path routing ----------
    #
    # A path names where the work lives; the board that owns that subtree is
    # where the task belongs. It is resolved ONCE, at create (or an explicit
    # re-route before the first mirror), into `link_id` - never at flush time.
    # `route()` below runs at flush, and task_sync is keyed (task_id, link_id):
    # a path re-evaluated per flush after someone edited match_paths would send
    # the create to one board and the next update to another, which is a second
    # card. So `route()` keeps its two rules and this only ever feeds link_id.
    #
    # The path must come from the CALLER. The MCP server runs inside the daemon,
    # whose cwd says nothing about the session that called it.

    def _normalise_task_path(self, slug: str, path: str) -> str:
        """A caller's path as repo-relative POSIX segments joined by '/'.

        Relative paths are taken as relative to the repository root; an
        absolute one must sit under the project's registered folder. A path
        that leaves the root is refused, naming the root: it is how a task
        would cross into another repository's boards, and a default would hide
        that. `\\` is folded to `/`, a leading `./` and trailing `/` are
        insignificant, and a Claude Code worktree prefix
        (`.claude/worktrees/<name>/`) is stripped so an agent's checkout routes
        like the main one. "" is the root itself.
        """
        raw = os.path.expanduser(path.strip().replace("\\", "/"))
        root = self._projects.get(slug).project_path
        if raw.startswith("/"):
            if not root:
                raise RoutingError(
                    f"{path!r} is absolute, but '{slug}' has no registered folder "
                    "to make it relative to. Pass a repo-relative path, or "
                    "register the folder with memory_link_folder (via memory_more)."
                )
            rel = None
            for base, candidate in (
                (posixpath.normpath(root), posixpath.normpath(raw)),
                (os.path.realpath(root), os.path.realpath(raw)),
            ):
                if candidate == base:
                    rel = ""
                    break
                if candidate.startswith(base.rstrip("/") + "/"):
                    rel = candidate[len(base.rstrip("/")) + 1:]
                    break
            if rel is None:
                raise RoutingError(
                    f"{path!r} is outside the project root {root}. A task routes "
                    f"only to the boards of the repository it belongs to."
                )
        else:
            rel = posixpath.normpath(raw) if raw else "."
            if rel == ".." or rel.startswith("../"):
                where = f" {root}" if root else ""
                raise RoutingError(
                    f"{path!r} leaves the project root{where}. A task routes only "
                    "to the boards of the repository it belongs to."
                )
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if tuple(parts[:2]) == _WORKTREE_PREFIX and len(parts) >= 3:
            parts = parts[3:]
        return "/".join(parts)

    def resolve_path(self, slug: str, path: str | None) -> dict | None:
        """A routing DECISION for a path, or None when no path was given.

        The rules, in order:

        - an unlinked project routes nowhere and NEVER raises - a task store
          with no board keeps working;
        - matching is on whole path SEGMENTS: `apps/api` owns
          `apps/api/tests/x.py`, not `apps/api-old/x.py`. A file and a
          directory are treated alike;
        - matching is CASE-SENSITIVE, unlike resolve_link's label lookup: a
          label is human-typed, a path is a filesystem identifier, and
          `apps/API` is not `apps/api` on a case-sensitive checkout;
        - the LONGEST prefix wins, so `apps/api/internal` beats `apps/api`;
        - two different boards winning at the same depth is refused, naming
          both - a coin-flip nobody can see is worse than an error;
        - nothing matching falls back to the default board, and says so
          (`matched: false`, `board` = the default, `candidates` = every
          link). No default to fall back to is refused.

        Returns `{path, normalised, matched, matched_prefix, reason, link_id,
        board}` plus `candidates` on a fallback.
        """
        if path is None or not path.strip():
            return None
        links = get_project_links(slug)
        if not links:
            try:
                normalised = self._normalise_task_path(slug, path)
            except (ProviderError, MemoryMCPError):
                normalised = None
            return {
                "path": path, "normalised": normalised, "matched": False,
                "matched_prefix": None,
                "reason": f"'{slug}' is not linked to any board - the task stays local",
                "link_id": None, "board": None,
            }

        normalised = self._normalise_task_path(slug, path)
        parts = tuple(p for p in normalised.split("/") if p)
        best: dict[int, tuple[int, str]] = {}
        for link in links:
            for entry in link.get("match_paths") or []:
                try:
                    prefix = _normalise_match_path(entry)
                except MemoryMCPError:
                    continue  # stored before validation existed; cannot match
                pattern = tuple(prefix.split("/"))
                depth = len(pattern)
                if parts[:depth] == pattern and depth > best.get(link["id"], (0, ""))[0]:
                    best[link["id"]] = (depth, prefix)

        by_id = {link["id"]: link for link in links}
        if best:
            top = max(depth for depth, _ in best.values())
            winners = [lid for lid, (depth, _) in best.items() if depth == top]
            if len(winners) > 1:
                named = " and ".join(
                    f"{_board_name(by_id[lid])!r} ({best[lid][1]})" for lid in winners
                )
                raise RoutingError(
                    f"path {path!r} is claimed equally by {named}. Make one "
                    "board's match_paths more specific, or name the board with "
                    "target=."
                )
            link = by_id[winners[0]]
            return {
                "path": path, "normalised": normalised, "matched": True,
                "matched_prefix": best[link["id"]][1],
                "reason": "longest match_paths prefix",
                "link_id": link["id"], "board": _board_name(link),
            }

        default = next((l for l in links if l["is_default"]), None)
        if default is None:
            raise RoutingError(
                f"path {path!r} matches no board's match_paths, and '{slug}' has "
                f"{len(links)} linked boards and no default to fall back to. Bind "
                "the path to a board, or make one board the default."
            )
        return {
            "path": path, "normalised": normalised, "matched": False,
            "matched_prefix": None,
            "reason": (
                f"no match_paths prefix matched {normalised or '.'!r} - fell back "
                f"to the default board {_board_name(default)!r}"
            ),
            "link_id": default["id"], "board": _board_name(default),
            "candidates": [_candidate(l) for l in links],
        }

    def routing_for(
        self, slug: str, *, path: str | None = None, target: str | None = None,
        task=None,
    ) -> tuple[dict | None, dict | None]:
        """Decide where a task goes from a path and/or a board name.

        Returns `(routing, current_link)`. `routing` is the block a task write
        reports, or None when there was nothing to decide. `current_link` is the
        link `task` routes to TODAY (None without a task), so the caller can
        refuse to move a card that already exists.

        Precedence: `target` (the caller naming the answer) over `path` (the
        caller naming the evidence) over the default. When both are given and
        the path MATCHED a different board, it is refused - the caller
        contradicted itself and neither answer is safe to prefer. A path that
        matched nothing does not contradict a target.

        With neither given, a project with two or more boards still gets a
        block on create, saying the default was used and listing the boards:
        that silence is how every task ended up on one board.
        """
        current = None
        if task is not None:
            try:
                current = self.route(slug, task)
            except ProviderError:
                current = None

        has_path = path is not None and bool(path.strip())
        has_target = target is not None and bool(target.strip())
        if has_target:
            target_id = self.resolve_link(slug, target)  # raises on a wrong name
            decision = self.resolve_path(slug, path) if has_path else None
            link = next(l for l in get_project_links(slug) if l["id"] == target_id)
            if decision and decision["matched"] and decision["link_id"] != target_id:
                raise RoutingError(
                    f"path {path!r} belongs to board {decision['board']!r} (prefix "
                    f"{decision['matched_prefix']!r}), but target names board "
                    f"{_board_name(link)!r}. Pass one of them, or make them agree."
                )
            if decision is None:
                reason = "target named the board"
            elif decision["matched"]:
                reason = "target named the board, and the path agrees"
            else:
                reason = "target named the board; the path matched no prefix"
            return {
                "path": path if has_path else None,
                "normalised": decision["normalised"] if decision else None,
                "matched": True,
                "matched_prefix": decision["matched_prefix"] if decision else None,
                "reason": reason,
                "link_id": target_id, "board": _board_name(link),
            }, current

        if has_path:
            decision = self.resolve_path(slug, path)
            if task is not None and current is not None and not decision["matched"]:
                # On a re-route a path matching nothing is no evidence, so the
                # task stays where it is - report THAT board, not the default.
                decision = {
                    **decision,
                    "link_id": current["id"], "board": _board_name(current),
                    "reason": (
                        f"no match_paths prefix matched {decision['normalised'] or '.'!r}"
                        f" - the task stays on board {_board_name(current)!r}"
                    ),
                }
            return decision, current

        if task is not None:
            return None, current
        links = get_project_links(slug)
        if len(links) < 2:
            return None, current
        default = next((l for l in links if l["is_default"]), None)
        return {
            "path": None, "normalised": None, "matched": False,
            "matched_prefix": None,
            "reason": (
                f"no path given - used the default board "
                f"{_board_name(default)!r}. Pass path= (the repo subtree the work "
                "touches) so the task lands on the board that owns it."
                if default else
                f"no path given, and '{slug}' has {len(links)} boards and no "
                "default - this task cannot be mirrored until it names one"
            ),
            "link_id": default["id"] if default else None,
            "board": _board_name(default) if default else None,
            "candidates": [_candidate(l) for l in links],
        }, current

    def route(self, slug: str, task) -> dict | None:
        """The link a task belongs to, applying the rule above."""
        links = get_project_links(slug)
        if not links:
            return None
        link_id = getattr(task, "link_id", None)
        if link_id is not None:
            for link in links:
                if link["id"] == link_id:
                    return link
            # The link was deleted out from under the task. Fall through to the
            # default rather than dropping the task on the floor.
        default = next((l for l in links if l["is_default"]), None)
        if default is None:
            raise ProviderError(
                f"'{slug}' has {len(links)} linked boards and no default, so a task "
                "with no target cannot be routed. Re-attach one as the default."
            )
        return default

    # ---------- the flusher ----------

    def flush(self, slug: str, *, limit: int = 200, passes: int = _MAX_FLUSH_PASSES) -> dict:
        """Drain the outbox: mirror what changed locally, in order, per task.

        Incremental by design. `push` re-POSTs every task in the project, which
        is one network call per task on every mirror; this sends only what
        actually changed, which is what makes mirroring on every mutation
        affordable at all.

        A row that fails STAYS in the outbox with attempts incremented, so an
        unreachable asoode is a delay rather than a lost edit. Ordering is
        preserved per task because rows drain oldest-first.

        `passes` and `limit` bound one call; a resume drains in small steps so
        it can check its deadline between them.
        """
        if self._outbox is None:
            return {"flushed": 0, "failed": 0, "skipped": 0, "reason": "no outbox"}
        if self.is_paused(slug):
            return self._paused_flush_result(slug)
        with self._flush_lock(slug):
            # Keep going while there is more and progress is being made. A row
            # enqueued while a batch was in flight used to wait for the NEXT
            # mutation to nudge the flusher - done() queues two rows back to
            # back and hit that every time.
            total: dict = {"flushed": 0, "failed": 0, "skipped": 0, "abandoned": 0}
            for _ in range(passes):
                # Checked between passes as well, so a pause that lands while a
                # long resume is draining stops it at the next batch.
                if self.is_paused(slug):
                    total["paused"] = True
                    break
                result = self._flush_locked(slug, limit)
                for key in ("flushed", "failed", "skipped", "abandoned"):
                    total[key] += result.get(key, 0)
                if result.get("reason"):
                    total["reason"] = result["reason"]
                if result.get("failed") or not result.get("remaining"):
                    break
            total["remaining"] = self._outbox.depth(slug)
            return total

    # ---------- pausing ----------

    def is_paused(self, slug: str) -> bool:
        """Is board sync paused for this project? A local registry read."""
        return get_sync_pause(slug) is not None

    def _paused_flush_result(self, slug: str) -> dict:
        """What a flush reports while paused. No row is read, sent or touched:
        a paused queue keeps its attempts at zero however long the pause."""
        return {
            "flushed": 0, "failed": 0, "skipped": 0, "abandoned": 0,
            "remaining": self._outbox.depth(slug), "paused": True,
        }

    def _flush_locked(self, slug: str, limit: int) -> dict:
        pending = self._outbox.pending(slug, limit)
        if not pending:
            # An empty read of a non-empty outbox is not "nothing to do": the
            # read is broken, and treating it as idle is how the mirror once
            # stopped for three days without a single error.
            unreadable = self._outbox.unreadable(slug)
            if unreadable:
                logger.error(
                    "asoode mirror for %s is stalled: the outbox holds %d row(s) "
                    "but the pending read returned none", slug, unreadable,
                )
                return {"flushed": 0, "failed": 0, "skipped": 0,
                        "reason": f"outbox read returned no rows while {unreadable} are queued"}
            return {"flushed": 0, "failed": 0, "skipped": 0}
        if not get_project_links(slug):
            # Unlinked project: the rows describe work with nowhere to go. Drop
            # them rather than retrying forever against a board that is not there.
            for row in pending:
                self._outbox.resolve(slug, row["id"])
            return {"flushed": 0, "failed": 0, "skipped": len(pending),
                    "reason": "project is not linked"}

        tally = _FlushTally()
        batch = _ArchiveBatch()
        for row in pending:
            # An archive waiting in the batch must not be overtaken by a later
            # op for the same task, nor by a delete or a move, whose effects
            # reach beyond the one card: send what is held first.
            if batch.holds(row["task_id"]) or row["op"] in _BATCH_BARRIER_OPS:
                if not self._send_archive_batch(slug, batch, tally):
                    return tally.result(self._outbox.depth(slug))
            candidate = self._archive_candidate(slug, row)
            if candidate is not None:
                batch.add(row, candidate)
                continue
            if not self._flush_one(slug, row, tally):
                return tally.result(self._outbox.depth(slug))
        self._send_archive_batch(slug, batch, tally)
        return tally.result(self._outbox.depth(slug))

    def _flush_one(self, slug: str, row: dict, tally: "_FlushTally") -> bool:
        """Mirror one row and settle it. False means stop this pass."""
        try:
            if self._flush_row(slug, row):
                tally.flushed += 1
            else:
                tally.skipped += 1
            self._outbox.resolve(slug, row["id"])
            return True
        except OutboxDamagedError as e:
            # The call went out; only the local cleanup failed, and failing
            # the row would hit the same damage. Stop loudly - the state
            # guard in _apply_state keeps the retry from re-sending it.
            logger.error("asoode mirror for %s stopped: %s", slug, e)
            tally.failed += 1
            tally.reason = str(e)
            return False
        except TransientProviderError as e:
            # An outage is not the row's fault: keep it, note the error,
            # spend no attempt - up to a cap, past which it counts.
            self._fail_row(slug, row, str(e), tally, count=False)
            return False
        except ProviderError as e:
            # Stop at the first failure: the remote is unreachable or the
            # token is bad, and hammering it with the rest of the queue only
            # multiplies the wait. The rows are still there for next time.
            self._fail_row(slug, row, str(e), tally)
            return False
        except Exception as e:  # noqa: BLE001
            self._fail_row(slug, row, f"{type(e).__name__}: {e}", tally)
            return False

    def _fail_row(self, slug: str, row: dict, error: str, tally: "_FlushTally",
                  *, count: bool = True) -> None:
        if self._outbox.fail(slug, row["id"], error, count=count):
            tally.abandoned += 1
        tally.failed += 1

    def _archive_candidate(self, slug: str, row: dict) -> "_BatchedArchive | None":
        """The row as one entry of a bulk archive, or None to send it alone.

        Only an archive of a card that already exists, on a provider with the
        bulk API, of a task with NO sub-tasks: the bulk route archives every
        descendant of a card too, which the single-task route - and the local
        archive - do not, so a parent's archive goes alone and stays exact.
        """
        if row["op"] != "archive" or self._outbox is None:
            return None
        try:
            task = self._tasks.get(slug, row["task_id"])
            link = self.route(slug, task)
        except Exception:  # noqa: BLE001 - the single path reports it
            return None
        if link is None:
            return None
        provider = self.provider_for(link)
        caps = provider.capabilities
        if not (caps.supports_bulk and caps.supports_archive):
            return None
        remote_id = self._outbox.remote_id(slug, task.id, link["id"])
        if not remote_id or self._tasks.descendant_ids(slug, task.id):
            return None
        archived = bool((row.get("payload") or {}).get("archived", True))
        return _BatchedArchive(
            link_id=link["id"], archived=archived, remote_id=remote_id, provider=provider,
        )

    def _send_archive_batch(self, slug: str, batch: "_ArchiveBatch",
                            tally: "_FlushTally") -> bool:
        """Send the held archives, one bulk call per (link, archived) group.

        Each row settles on its OWN outcome: an id the platform reported in
        `failed` fails that row exactly like a single archive that failed, and
        every other row is acked. False means stop this pass - a call failed,
        or a row did - with the unsent groups still queued.
        """
        try:
            for group in batch.groups():
                if not self._send_archive_group(slug, group, tally):
                    return False
            return True
        finally:
            batch.clear()

    def _send_archive_group(self, slug: str, group: tuple, tally: "_FlushTally") -> bool:
        first = group[0][1]
        remote_ids = tuple(entry.remote_id for _, entry in group)
        for remote_id in remote_ids:
            self.echo.note(remote_id)
        try:
            result = first.provider.archive_many(remote_ids, first.archived)
        except TransientProviderError as e:
            for row, _ in group:
                self._fail_row(slug, row, str(e), tally, count=False)
            return False
        except Exception as e:  # noqa: BLE001 - every row of the call failed alike
            for row, _ in group:
                self._fail_row(slug, row, f"{type(e).__name__}: {e}", tally)
            return False
        skipped = frozenset(result.failed)
        try:
            for row, entry in group:
                if entry.remote_id in skipped:
                    self._fail_row(
                        slug, row,
                        f"the board did not archive card {entry.remote_id}: it is "
                        "gone, or the token lacks admin access to it", tally,
                    )
                    continue
                self._outbox.resolve(slug, row["id"])
                tally.flushed += 1
        except OutboxDamagedError as e:
            logger.error("asoode mirror for %s stopped: %s", slug, e)
            tally.failed += 1
            tally.reason = str(e)
            return False
        return not skipped

    def _flush_row(self, slug: str, row: dict) -> bool:
        """Mirror one outbox row. False when there is nothing to do."""
        op = row["op"]
        payload = row.get("payload") or {}
        if op == "delete":
            # The local row is gone; the payload carries where the card lives.
            return self._flush_delete(slug, payload)
        try:
            task = self._tasks.get(slug, row["task_id"])
        except Exception:  # noqa: BLE001 - deleted locally before the flush ran
            return False
        link = self.route(slug, task)
        if link is None:
            return False
        provider = self.provider_for(link)
        caps = provider.capabilities
        container_id = link["remote_work_package_id"]

        remote_id, created_here = self._ensure_remote(slug, task, link, provider)
        # Everything from here on is a write WE make, and asoode will broadcast
        # it straight back to us. Noted before the call so the echo cannot beat
        # the record home.
        self.echo.note(remote_id)

        if op == "move":
            # _ensure_remote above already moved the card if it was elsewhere;
            # this op only exists so the move happens with no other edit.
            return True
        if op == "role":
            if created_here or not caps.supports_labels:
                return created_here  # a new card already carries its role
            provider.set_role_label(remote_id, container_id, task.role)
            return True
        if op == "archive":
            if not caps.supports_archive:
                # Keep the local archive, send nothing. A platform without the
                # feature must not fail a local operation.
                return False
            provider.archive(remote_id, bool(payload.get("archived", True)))
            return True
        if op == "attachment":
            return self._flush_attachments(slug, task, link, remote_id)
        if op == "detach":
            if not caps.supports_attachments or not payload.get("filename"):
                return False
            provider.remove_attachment(remote_id, payload["filename"])
            return True
        if op == "time":
            return self._flush_time(slug, task, link, remote_id)
        if op == "comment":
            return self._flush_comments(slug, task, link, remote_id)
        if op == "parent":
            if not caps.supports_subtasks or created_here:
                return created_here
            if payload.get("parent_id") is None:
                try:
                    provider.promote(remote_id)
                except ProviderNotFoundError:
                    # The card is gone from the board: nothing to promote, and
                    # retrying would hold a parent's delete queued behind it.
                    return False
                return True
            return False  # re-parenting an existing card has no route yet
        if op == "update" and not created_here:
            changed = set(payload.get("changed") or [])
            self._apply_fields(task, link, provider, remote_id, changed, payload)
            if "state" in changed:
                self._apply_state(slug, task, link, provider, remote_id)
            return True
        # create / state, or an update on a card that was just created with
        # everything it has: reconcile the state and the column.
        if created_here:
            return True
        return self._apply_state(slug, task, link, provider, remote_id)

    def _ensure_remote(self, slug: str, task, link: dict, provider) -> tuple[str, bool]:
        """The remote id for a task, creating the card when there is none.

        Returns (remote_id, created_here). create_task with the task's
        externalRef is BOTH create and lookup: asoode returns the existing row
        for a repeated ref, so recovering a lost mapping costs one call and can
        never duplicate. A card created here is then brought up to date with
        EVERY field the local task has - priority, dates, estimate, labels,
        assignee, role, state - because the create route only carries a title
        and a description.

        A sub-task's parent is created first when the board has not seen it
        yet, so nesting survives even if the parent's own row was lost.
        """
        # No outbox (a bare bridge in a test, or a push before Phase 2 wired
        # one): create-by-externalRef is still a lookup, just without a cache.
        remote_id = (
            self._outbox.remote_id(slug, task.id, link["id"]) if self._outbox else None
        )
        if remote_id:
            return remote_id, False
        moved_id = self._move_from_other_board(slug, task, link, provider)
        if moved_id:
            return moved_id, False

        parent_remote = None
        if task.parent_id and provider.capabilities.supports_subtasks:
            try:
                parent = self._tasks.get(slug, task.parent_id)
                parent_remote, _ = self._ensure_remote(slug, parent, link, provider)
            except Exception:  # noqa: BLE001 - parent gone; create it flat
                parent_remote = None

        state_map = link.get("state_list_map") or {}
        list_id = state_map.get(task.state.value) or link.get("default_list_id")
        remote = provider.create_task(
            link["remote_work_package_id"], list_id, task.title,
            description=task.description or "",
            external_ref=f"memory-mcp:{task.id}",
            parent_id=parent_remote,
        )
        remote_id = remote.id
        if not remote_id:
            raise ProviderError("the provider returned a task without an id")
        self.echo.note(remote_id)
        # Fields first, mapping second. Remembered before the sync, a card
        # whose field sync failed was found on the retry, reported as "already
        # there", and never got its fields - the mirror looked healthy and the
        # priority, dates, labels and assignee were simply gone. Unremembered,
        # the retry creates-by-externalRef again (a lookup) and syncs again;
        # every call in the sync is idempotent, so landing twice is harmless.
        self._sync_new_card(slug, task, link, provider, remote_id)
        self._remember(slug, task.id, link["id"], remote_id, task.state.value)
        return remote_id, True

    def can_move_card(self, slug: str, from_link_id: int, to_link_id: int) -> bool:
        """Can a card on one of this project's boards be moved to another?

        Both links must belong to `slug` - a card never leaves its memory
        project - and reach the same platform on the same server, and that
        platform must carry a card between containers.
        """
        links = {link["id"]: link for link in get_project_links(slug)}
        source, target = links.get(from_link_id), links.get(to_link_id)
        if source is None or target is None or from_link_id == to_link_id:
            return False
        if (source.get("base_url") or "") != (target.get("base_url") or ""):
            return False
        source_provider = self.provider_for(source)
        target_provider = self.provider_for(target)
        if source_provider.name != target_provider.name:
            return False
        return bool(target_provider.capabilities.supports_cross_board_move)

    def _move_from_other_board(self, slug: str, task, link: dict, provider) -> str | None:
        """Move the task's card here from another of the project's boards.

        A task with no card on `link` but one on another link it can move from
        was RE-ROUTED (TaskService queues a `move` op). Any op of the task may
        get here first - one queued before the re-route included - and
        creating would put a SECOND card on this board, so every path through
        _ensure_remote moves instead. Returns the card's id, or None when there
        is nothing to move.

        A sub-task moves with its parent: the parent is brought here first,
        which carries this card along, and only a card still left behind is
        moved on its own. Every mapping the move carried follows it in
        task_sync.
        """
        if self._outbox is None or not provider.capabilities.supports_cross_board_move:
            return None
        elsewhere = self._outbox.remote_ids_for(slug, task.id)
        movable = next(
            (
                (link_id, remote_id) for link_id, remote_id in elsewhere.items()
                if link_id != link["id"] and self.can_move_card(slug, link_id, link["id"])
            ),
            None,
        )
        if movable is None:
            return None
        if task.parent_id:
            self._bring_parent(slug, task, link, provider)
            carried = self._outbox.remote_id(slug, task.id, link["id"])
            if carried:
                return carried
        from_link_id, remote_id = movable
        group_id = (
            (link.get("state_list_map") or {}).get(task.state.value)
            or link.get("default_list_id")
        )
        self.echo.note(remote_id)
        provider.move_to_board(remote_id, link["remote_work_package_id"], group_id)
        descendants = self._tasks.descendant_ids(slug, task.id)
        self._outbox.rebind_link(slug, (task.id, *descendants), from_link_id, link["id"])
        return remote_id

    def _bring_parent(self, slug: str, task, link: dict, provider) -> None:
        """Ensure the parent's card is on `link`, moving it if it is elsewhere."""
        try:
            parent = self._tasks.get(slug, task.parent_id)
        except Exception:  # noqa: BLE001 - parent gone; the child moves alone
            return
        self._ensure_remote(slug, parent, link, provider)

    def _remember(self, slug: str, task_id: str, link_id: int, remote_id: str,
                  state: str) -> None:
        if self._outbox is not None:
            self._outbox.remember(slug, task_id, link_id, remote_id, state)

    def _sync_new_card(self, slug: str, task, link: dict, provider, remote_id: str) -> None:
        """Send everything a freshly created card is missing."""
        caps = provider.capabilities
        container_id = link["remote_work_package_id"]
        fields = {}
        if task.priority:
            fields["priority"] = task.priority
        for key in ("due_at", "begin_at", "end_at"):
            if getattr(task, key) is not None:
                fields[key] = getattr(task, key)
        if task.estimated_minutes:
            fields["estimated_minutes"] = task.estimated_minutes
        if fields and caps.supports_fields:
            provider.update_fields(remote_id, fields)
        if task.labels and caps.supports_labels:
            provider.sync_labels(remote_id, container_id, list(task.labels), [])
        if task.assignee and caps.supports_assignees:
            provider.set_assignee(remote_id, container_id, task.assignee, None)
        if task.role and caps.supports_labels:
            provider.set_role_label(remote_id, container_id, task.role)
        if task.state.value != "todo":
            # A card just created sits in ToDo whatever task_sync last said.
            self._apply_state(slug, task, link, provider, remote_id, force=True)
        if task.archived_at is not None and caps.supports_archive:
            provider.archive(remote_id, True)

    def _apply_fields(
        self, task, link: dict, provider, remote_id: str, changed: set, payload: dict,
    ) -> None:
        """Send the fields an update changed, from the task's CURRENT values so
        several queued updates converge on what the local store holds now."""
        caps = provider.capabilities
        container_id = link["remote_work_package_id"]
        keys = _FIELD_KEYS & changed
        if keys and caps.supports_fields:
            provider.update_fields(remote_id, {k: getattr(task, k) for k in keys})
        if "labels" in changed and caps.supports_labels:
            before = set(payload.get("labels_before") or [])
            now = set(task.labels)
            add, remove = sorted(now - before), sorted(before - now)
            if add or remove:
                provider.sync_labels(remote_id, container_id, add, remove)
        if "assignee" in changed and caps.supports_assignees:
            provider.set_assignee(
                remote_id, container_id, task.assignee, payload.get("assignee_before"),
            )

    def _apply_state(
        self, slug: str, task, link: dict, provider, remote_id: str, *, force: bool = False,
    ) -> bool:
        """Make the remote state - and the column - match the local one.

        Returns False, sending nothing, when the board already holds this state
        by our own record: several queued state rows converge on one send, and
        a row that comes back - an outbox that could not delete it, a retry of a
        call that landed - cannot put the same change-state and reposition on
        the wire again. On 2026-09-16 that pair went out ~5,000 times per card.
        `force` is for `push`, the repair path that must resend regardless.
        """
        state = task.state.value
        if not force and self._outbox is not None and (
            self._outbox.last_pushed_state(slug, task.id, link["id"]) == state
        ):
            return False
        provider.set_state(remote_id, state)
        # asoode keeps state and column independent, so a Done card would sit in
        # To Do forever without this. Best-effort: the state is the truth, the
        # column is presentation, and failing to move it must not fail the flush.
        target_list = (link.get("state_list_map") or {}).get(task.state.value)
        if target_list and provider.capabilities.supports_groups:
            try:
                provider.move(remote_id, target_list)
            except ProviderError:
                pass
        self._remember(slug, task.id, link["id"], remote_id, state)
        return True

    def _flush_delete(self, slug: str, payload: dict) -> bool:
        """A task deleted locally: delete its card(s) - or, on a platform that
        cannot delete, close and archive them.

        A card that stays live for a task nobody has is the shape that
        re-imports itself.

        WITH `supports_delete` the card is removed for good. The platform takes
        the card's whole sub-task tree with it, while the local delete PROMOTED
        the children, so each child card is promoted first - the payload's
        `children` - and only then is the parent removed. A child already gone
        is fine; any other failure to promote stops the delete, because removing
        the parent then would destroy a task that still exists locally.

        WITHOUT it, the close-and-archive below.

        THE STATE MATTERS TOO, and used to be skipped. Archiving alone left the
        card at whatever state it held, so every task deleted while todo or
        in_progress became an archived card stuck claiming it was still waiting
        to be worked. An audit on 2026-09-08 found 22 of them on this project's
        board - all the scratch cards verification runs had created and removed.

        `cancelled`, not `done`: the task was deleted, not completed. Marking
        them done would make the board's counts tidy by putting something untrue
        in the record, which is worse than the stuck state it replaces.
        """
        remotes = payload.get("remote") or {}
        if not remotes:
            return False
        links = {link["id"]: link for link in get_project_links(slug)}
        sent = False
        for link_id, remote_id in remotes.items():
            link = links.get(int(link_id))
            if link is None or not remote_id:
                continue
            provider = self.provider_for(link)
            if provider.capabilities.supports_delete:
                children = (payload.get("children") or {}).get(str(link_id)) or ()
                self._delete_card(provider, remote_id, children)
                sent = True
                continue
            if not provider.capabilities.supports_archive:
                continue
            self.echo.note(remote_id)
            # State first: archiving may take the card out of reach of a later
            # state write, and a half-applied close is what stranded the 22.
            # Best-effort - a provider that refuses the state must still get
            # the archive, which is the half that stops the re-import.
            if TaskState.CANCELLED.value in (provider.capabilities.states or ()):
                with contextlib.suppress(Exception):
                    provider.set_state(remote_id, TaskState.CANCELLED.value)
            provider.archive(remote_id, True)
            sent = True
        return sent

    def _delete_card(self, provider, remote_id: str, child_ids: Sequence[str]) -> None:
        """Promote the card's children, then delete the card.

        Raises ProviderError when the platform skipped the card, so the row
        retries and its error surfaces like any other failed mirror: `failed`
        means gone OR not enough access, and the second must not be silent.
        """
        if provider.capabilities.supports_subtasks:
            for child_id in child_ids:
                self.echo.note(child_id)
                try:
                    provider.promote(child_id)
                except ProviderNotFoundError:
                    continue  # nothing left to protect
        self.echo.note(remote_id)
        result = provider.delete((remote_id,))
        if remote_id in result.failed:
            raise ProviderError(
                f"the board did not delete card {remote_id}: it is already gone, "
                "or the token lacks admin access to it"
            )

    # ---------- inbound ----------

    def import_board(
        self, slug: str, link: dict, *, limit: int = 500, update_existing: bool = True,
    ) -> dict:
        """Pull one board's tasks into the local store.

        IDENTITY IS THE REMOTE ID, held in task_sync - not the title, and not
        externalRef, because a task created in asoode by a human has no
        externalRef at all. That is why re-importing updates rather than
        duplicating.

        Import-only, deliberately: local edits are not pushed back from here and
        a remote change overwrites the local title/state/description. Two-way
        merge needs a conflict policy, which is its own (still blocked) decision.
        """
        if self.is_paused(slug):
            raise SyncPausedError(slug)
        # An import writes through TaskService, which queues a mirror for every
        # write - so importing 35 tasks would immediately push 35 of them back.
        # Suppress mirroring for the duration: these changes CAME FROM asoode.
        # Scoped to this context, never the shared service: blanking the
        # service's outbox dropped every concurrent tool call's mirror too.
        container = self.provider_for(link).fetch_container(
            link["remote_work_package_id"], with_tasks=True,
        )
        # The columns came back with the tasks, so keeping the state -> column
        # map current is free here. reconcile runs on every socket event and
        # after every mirror, which makes this the path that notices a column
        # somebody added or renamed in asoode by hand.
        with contextlib.suppress(Exception):
            self.refresh_state_map(slug, link, container)
        with self._tasks.suppress_mirroring():
            result = self._import_rows(slug, link, container, limit, update_existing)
            # After the rows, so a card created by this import already maps to
            # its local task and brings its time in on the same pass.
            result["time"] = self._import_time(slug, link, container, TIME_READS_PER_IMPORT)
            return result

    def _import_rows(self, slug, link, container, limit, update_existing=True) -> dict:
        created, updated, skipped = [], [], 0
        # Fallback identity, built once per board. See _resolve_local. Archived
        # tasks included: one whose mapping was lost must match by title too,
        # or it comes back as a new open task.
        existing_by_title: dict[str, str] = {}
        for task in self._tasks.list_tasks(
            slug,
            TaskFilter(include_done=True, include_subtasks=True, include_archived=True),
            limit=1000,
        ).tasks:
            existing_by_title.setdefault(task.title.strip().lower(), task.id)

        for remote in list(container.tasks)[:limit]:
            title = (remote.title or "").strip()
            if not remote.id or not title:
                skipped += 1
                continue
            state = remote.state
            local_id = self._resolve_local(slug, link, remote, existing_by_title)
            if local_id is _DELETED_HERE:
                # Our own card, for a task deleted locally. Its archive is on
                # its way (or landed); importing it would resurrect the task.
                skipped += 1
                continue

            if local_id:
                if not update_existing:
                    # Reconcile mode: a task that already exists locally is left
                    # alone. Overwriting needs a two-sided conflict policy, which
                    # is undecided - guessing would discard local edits silently.
                    continue
                current = self._tasks.get(slug, local_id)
                if current.title != title or current.state.value != state:
                    # The board's state, remembered first: the update queues a
                    # state row, and the board needs no copy of its own change.
                    self._outbox.remember(slug, local_id, link["id"], remote.id, state)
                    self._tasks.update(UpdateTaskRequest(
                        project=slug, task_id=local_id, title=title,
                        state=TaskState(state),
                    ))
                    updated.append({"task_id": local_id, "title": title})
                continue

            task = self._tasks.create(CreateTaskRequest(
                project=slug, title=title,
                description=remote.description or None,
                source=TaskSource.ASOODE,
            ))
            if state != "todo":
                self._tasks.update(UpdateTaskRequest(
                    project=slug, task_id=task.id, state=TaskState(state),
                ))
            self._tasks.set_link(slug, task.id, link["id"])
            self._outbox.remember(slug, task.id, link["id"], remote.id, state)
            existing_by_title.setdefault(title.lower(), task.id)
            created.append({"task_id": task.id, "title": title, "state": state})

        return {
            "board": link.get("label"),
            "work_package_id": link["remote_work_package_id"],
            "created": created, "updated": updated, "skipped": skipped,
            "counts": {"created": len(created), "updated": len(updated)},
        }

    def _resolve_local(self, slug: str, link: dict, remote, existing_by_title: dict):
        """Which local task a remote one is, if any.

        THREE identities, in descending order of trust, because relying on only
        the first one duplicated 54 tasks across two projects:

        1. The stored task_sync mapping. Exact, but ABSENT for anything mirrored
           before that mapping was reliably written - and a missing mapping used
           to mean "this is new", which is how the duplicates happened.
        2. The remote externalRef, which for anything pushed from here is
           "memory-mcp:<local task id>" - a perfect identity when the platform
           returns it. asoode's board fetch does (work-packages.service.ts maps
           it), and it leaves archived cards out, so this is live on asoode and
           the tombstone check below is what keeps a deleted task from coming
           back through it.
        3. The title, within this board. Imperfect - two tasks can share one -
           but far better than creating a duplicate, which is unrecoverable
           without a human reading both.

        A match found by 2 or 3 BACKFILLS the mapping, so the gap that caused
        this heals itself the first time a board is read.
        """
        remote_id = remote.id
        mapped = self._outbox.local_id_for_remote(slug, link["id"], remote_id)
        if mapped:
            return mapped

        candidate = None
        ref = (remote.external_ref or "")
        if ref.startswith("memory-mcp:"):
            candidate = ref.split(":", 1)[1]
            if self._tombstoned(slug, candidate):
                return _DELETED_HERE
        if candidate is None:
            candidate = existing_by_title.get((remote.title or "").strip().lower())
        if not candidate:
            return None
        try:
            self._tasks.get(slug, candidate)
        except Exception:  # noqa: BLE001 - the title matched a task since deleted
            return None
        self._outbox.remember(slug, candidate, link["id"], remote_id, remote.state)
        return candidate

    def _tombstoned(self, slug: str, task_id: str) -> bool:
        repo = getattr(self._tasks, "_task_repo", None)
        if repo is None or not hasattr(repo, "is_tombstoned"):
            return False
        try:
            return bool(repo.is_tombstoned(slug, task_id))
        except Exception:  # noqa: BLE001
            return False

    def reconcile(self, slug: str) -> dict:
        """Pull tasks that exist remotely but NOT locally. Never overwrites.

        The safe half of the inbound direction, and safe by construction: a task
        that is not in the local store cannot have local edits to lose. Someone
        adding a task on the board therefore sees it in the session, without any
        conflict policy being needed.

        Updating a task that exists on BOTH sides is the other half, and it stays
        behind `import_all` (explicit) until the two-sided conflict policy is
        decided - last-write-wins would silently discard local work.
        """
        if self.is_paused(slug):
            # Not an error: the socket and the mirror thread call this on their
            # own, and a paused project is an ordinary state for them. Resume
            # runs a full reconcile, which picks up whatever the board gained.
            return {"slug": slug, "imported": 0, "paused": True}
        links = get_project_links(slug)
        if not links:
            return {"slug": slug, "imported": 0, "reason": "not linked"}
        imported, time_imported, failed = 0, 0, []
        for link in links:
            try:
                result = self.import_board(slug, link, update_existing=False)
                imported += result["counts"]["created"]
                time_imported += result["time"]["entries"]
            except ProviderError as e:
                failed.append({"board": link.get("label"), "error": str(e)})
        return {
            "slug": slug, "imported": imported, "time_imported": time_imported,
            "failed": failed,
        }

    def _import_time(
        self, slug: str, link: dict, container: Container, max_reads: int,
    ) -> dict:
        """Bring the time logged on this board's cards in as local stretches.

        Safe in reconcile mode too, which never overwrites: a stretch is
        APPENDED, and one that is already here - imported before, or ours sent
        out - is recognised and left alone (`plan_time_import`). Each imported
        stretch carries `mirrored_at`, so nothing ever sends it back; it is
        written through the outbox repository, which queues no op.

        Reads only the cards that report more time than this side knows the
        board holds, at most `max_reads` of them, one network call each - the
        board fetch carries each card's total but not its stretches. The board
        is read BEFORE the local stretches: any stretch of ours on the board was
        closed here first, so the local read is guaranteed to contain it.
        """
        provider = self.provider_for(link)
        if self._outbox is None or not provider.capabilities.supports_time_readback:
            return {"entries": 0, "cards_read": 0, "remaining": 0, "failed": []}
        behind = self._cards_behind_on_time(slug, link, container)
        to_read = behind[:max_reads]
        remote_by_task, failed = self._read_time(provider, to_read)
        with self._time_lock(slug):
            local = self._outbox.closed_entries_for(slug, tuple(remote_by_task))
            plan = plan_time_import(remote_by_task, local)
            recorded = self._outbox.record_remote_time(slug, plan.imported, plan.matched)
        if recorded or plan.matched:
            logger.info(
                "time import %s/%s: %d stretch(es) imported, %d of ours matched",
                slug, link.get("label"), recorded, len(plan.matched),
            )
        return {
            "entries": recorded,
            "cards_read": len(remote_by_task),
            "remaining": len(behind) - len(to_read),
            "failed": failed,
        }

    def _cards_behind_on_time(
        self, slug: str, link: dict, container: Container,
    ) -> tuple[SyncedTimeTotal, ...]:
        """The board's cards, mapped to a local task, that report more time than
        this side knows the board holds."""
        reported = {
            task.id: task.minutes_spent
            for task in container.tasks
            if task.minutes_spent != 0
        }
        totals = self._outbox.synced_time_totals(slug, link["id"], tuple(reported))
        return tuple(
            total for total in totals
            if _is_behind(reported[total.remote_task_id], total.mirrored_milliseconds)
        )

    @staticmethod
    def _read_time(
        provider: TaskProvider, cards: Sequence[SyncedTimeTotal],
    ) -> tuple[dict[str, tuple[RemoteTimeEntry, ...]], list[dict]]:
        """Each card's stretches, keyed by LOCAL task id, and the cards that failed.

        A card that cannot be read is reported and skipped: the rest of the
        board's time is still worth having, and the card is still behind, so
        the next import reads it again. A refused credential is not a card's
        problem - it stops the read.
        """
        remote_by_task: dict[str, tuple[RemoteTimeEntry, ...]] = {}
        failed: list[dict] = []
        for card in cards:
            try:
                remote_by_task[card.task_id] = provider.time_entries(card.remote_task_id)
            except ProviderAuthError:
                raise
            except ProviderError as e:
                logger.warning("could not read time of card %s: %s", card.remote_task_id, e)
                failed.append({"card": card.remote_task_id, "error": str(e)})
        return remote_by_task, failed

    def backfill_remote_time(self, slug: str) -> dict:
        """Catch up the time of cards imported before time was, once per link.

        A board is only read here while its link is not yet marked caught up;
        after that the import that follows every mirror keeps it current. A
        link is marked only when every card behind was read without failure,
        so a truncated or failed catch-up is resumed by the next call.
        """
        if self.is_paused(slug):
            return {"slug": slug, "entries": 0, "failed": [], "paused": True}
        entries, failed = 0, []
        for link in get_project_links(slug):
            setting = f"{TIME_BACKFILL_SETTING_PREFIX}{link['id']}"
            if get_setting(setting):
                continue
            provider = self.provider_for(link)
            if not provider.capabilities.supports_time_readback:
                continue
            try:
                container = provider.fetch_container(
                    link["remote_work_package_id"], with_tasks=True,
                )
                with self._tasks.suppress_mirroring():
                    result = self._import_time(slug, link, container, TIME_READS_PER_BACKFILL)
            except ProviderError as e:
                failed.append({"board": link.get("label"), "error": str(e)})
                continue
            entries += result["entries"]
            failed.extend(result["failed"])
            if result["remaining"] or result["failed"]:
                continue
            caught_up_at = datetime.now(timezone.utc).isoformat()
            set_setting(setting, caught_up_at)
        return {"slug": slug, "entries": entries, "failed": failed}

    def import_all(self, slug: str) -> dict:
        """Pull every linked board into the local store."""
        if self.is_paused(slug):
            raise SyncPausedError(slug)
        links = get_project_links(slug)
        if not links:
            raise ProviderError(f"'{slug}' is not linked to any board.")
        boards, failed = [], []
        for link in links:
            try:
                boards.append(self.import_board(slug, link))
            except ProviderError as e:
                failed.append({"board": link.get("label"), "error": str(e)})
        return {
            "slug": slug, "boards": boards, "failed": failed,
            "counts": {
                "created": sum(b["counts"]["created"] for b in boards),
                "updated": sum(b["counts"]["updated"] for b in boards),
                "boards": len(boards),
            },
        }

    def _flush_attachments(self, slug: str, task, link: dict, remote_id: str) -> bool:
        """Upload every attachment on this task that has not been sent yet.

        Reads the LOCAL unmirrored rows and marks each as it lands - the same
        send-once discipline comments and time entries needed, and it matters
        more here: a repeated 5 MB screenshot costs storage on both sides, not
        just noise.
        """
        provider = self.provider_for(link)
        if not provider.capabilities.supports_attachments or self._attachments is None:
            return False
        pending = self._attachments.unmirrored(slug, task.id)
        if not pending:
            return False
        from pathlib import Path as _Path

        for row in pending:
            blob = _Path(row["path"])
            if not blob.is_file():
                # The blob is gone - a cleared data dir, a manual delete. Mark it
                # rather than retrying forever against a file that will not return.
                self._attachments.mark_mirrored(slug, row["id"])
                continue
            provider.attach(
                remote_id, row["filename"], blob.read_bytes(), row["content_type"],
            )
            self._attachments.mark_mirrored(slug, row["id"])
        return True

    def _flush_comments(self, slug: str, task, link: dict, remote_id: str) -> bool:
        """Send every comment on this task that has not been sent yet.

        Reads the LOCAL comments rather than the outbox row's payload. That is
        the whole fix: a payload is re-sent on every retry, and since no platform
        gives a comment an idempotency key - and asoode has no delete endpoint -
        a retry loop left the same comment on a task nine times. Marked one at a
        time as each lands, so a failure partway through cannot re-post what
        already went.
        """
        provider = self.provider_for(link)
        if not provider.capabilities.supports_comments:
            return False
        pending = self._outbox.unmirrored_comments(slug, task.id)
        if not pending:
            return False
        for comment in pending:
            provider.comment(remote_id, _comment_text(comment))
            self._outbox.mark_comment_mirrored(slug, comment["id"])
        return True

    def _flush_time(self, slug: str, task, link: dict, remote_id: str) -> bool:
        """Send every closed, unsent stretch of work for this task.

        Marked one at a time rather than in a batch: if the third of five fails,
        the first two must stay marked or the retry sends them again and the
        remote total drifts upward. Over-reporting time is worse than a delay.
        """
        provider = self.provider_for(link)
        if not provider.capabilities.supports_time_tracking:
            return False
        entries = self._outbox.unmirrored_time(slug, task.id)
        if not entries:
            return False
        for entry in entries:
            provider.log_time(remote_id, entry["begin_at"], entry["end_at"])
            self._outbox.mark_time_mirrored(slug, entry["id"])
        return True

    def queue_unsent_time(self, slug: str) -> tuple[str, ...]:
        """Queue the closed time entries that nothing is going to send.

        Queued, not sent from here: the flusher then goes through `_flush_time`,
        whose mark-one-at-a-time rule is what keeps a partial failure from
        reporting the same stretch twice. Returns the task ids queued.
        """
        if self._outbox is None:
            return ()
        if not get_project_links(slug):
            return ()
        queued = self._outbox.queue_unsent_time(slug)
        if queued:
            logger.info(
                "queued unsent time for %d task(s) in %s: %s",
                len(queued), slug, ", ".join(queued),
            )
        return queued

    def _backfill_offer(self, slug: str, backfill: bool) -> dict:
        """What linking would move, and optionally move it.

        OFFERED, NOT AUTOMATIC. Linking a project that already has a long task
        history would otherwise push everything to a board someone just created,
        which is occasionally what is wanted and usually a surprise - and there
        is no bulk undo on the other side. So the default reports the count and
        waits to be asked.
        """
        link = get_default_project_link(slug)
        every = self._tasks.list_tasks(
            slug, TaskFilter(include_done=True, include_subtasks=True), limit=1000,
        ).tasks
        # Only what is genuinely NOT on the board. Counting every local task
        # would report "27 not mirrored" for a project whose 27 tasks are all
        # already there, which is worse than saying nothing.
        pending = [
            t for t in every
            if link is None
            or not self._outbox.remote_id(slug, t.id, link["id"])
        ] if self._outbox else every
        if not backfill:
            return {
                "backfill_available": len(pending),
                "backfill_hint": (
                    f"{len(pending)} existing task(s) are not on this board yet. "
                    "Re-run with backfill=True, or call memory_asoode_push (via "
                    "memory_more), to "
                    "mirror them."
                ) if pending else None,
            }
        result = self.push(slug)
        return {
            "backfill_available": len(pending),
            "backfilled": result["counts"],
        }

    def boards(
        self, project_id: str | None = None, provider: str | None = None,
    ) -> list[dict]:
        """Every board a platform's credential can see - what to attach to."""
        impl = self.provider_for({"provider": provider} if provider else None)
        return [
            {"id": c.id, "title": c.title, "external_ref": c.external_ref,
             "project_id": c.space_id, "project_title": c.space_title,
             "provider": impl.name}
            for c in impl.list_containers(project_id)
        ]

    def links(self, slug: str) -> list[dict]:
        return get_project_links(slug)

    # ---------- editing links in place (no network) ----------

    def _own_link(self, slug: str, link_id: int) -> dict:
        """The link, if it is one of THIS project's. An id from a request is a
        claim, and editing another project's link through this one's URL would
        cross-link two projects."""
        for link in get_project_links(slug, active_only=False):
            if link["id"] == link_id:
                return link
        raise LinkNotFoundError(f"'{slug}' has no linked board with id {link_id}")

    def update_link(
        self, slug: str, link_id: int, *, match_paths: object = _UNSET,
        label: object = _UNSET, is_default: bool | None = None,
    ) -> dict:
        """Change a link's paths, label or default flag. No network call.

        attach can also set match_paths, but it re-fetches the board to do so;
        this is the cheap path the UI and memory_asoode_link_update use. A bad
        match_paths entry is refused naming it; clearing the default is refused
        (promote another board instead). Changing the paths settles a manifest
        proposal for the board - it was reviewed.
        """
        self._own_link(slug, link_id)
        link = update_project_link(
            link_id, match_paths=match_paths, label=label, is_default=is_default,
        )
        if link is None:  # deleted between the two reads
            raise LinkNotFoundError(f"'{slug}' has no linked board with id {link_id}")
        if match_paths is not _UNSET:
            self._drop_proposal(slug, link)
        return link

    def delete_link(self, slug: str, link_id: int) -> dict:
        """Forget a link. The board itself is left alone.

        Tasks that named it fall back to the default at their next mirror (see
        route). Deleting the DEFAULT while other boards remain is refused: every
        task with no link of its own would stop routing.
        """
        link = self._own_link(slug, link_id)
        if link["is_default"] and len(get_project_links(slug, active_only=False)) > 1:
            raise RoutingError(
                f"board {_board_name(link)!r} is the default for '{slug}'. Make "
                "another board the default first, then unlink this one."
            )
        delete_project_link(link_id)
        self._drop_proposal(slug, link)
        return {"deleted": True}

    # ---------- bindings proposed by a committed manifest ----------
    #
    # `.agent-memory/manifest.json` carries the project's path->board bindings
    # so a clone knows where tasks land. Importing it NEVER links anything: the
    # standing rule is that linking is explicit, so a private project cannot
    # leak onto a server by a hook running. The manifest's bindings are stored
    # here as proposals and diffed against the live links; a person applies one
    # with memory_asoode_attach (unlinked - which checks the board exists) or
    # memory_asoode_link_update (differs). There is no "apply all".
    #
    # `base_url` in a proposal is informational. Applying goes through the
    # configured endpoints, never through a URL a committed file supplied.

    def _stored_proposals(self, slug: str) -> list[dict]:
        raw = get_setting(_PROPOSALS_KEY.format(slug=slug))
        try:
            entries = json.loads(raw) if raw else []
        except ValueError:
            return []
        return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []

    def set_link_proposals(self, slug: str, entries: list[dict]) -> list[dict]:
        """Replace what the manifest proposes for this project; return the diff.

        `entries` are manifest objects already projected by
        sync_cli._manifest_links. Nothing in project_links is touched.
        """
        self._projects.get(slug)
        set_setting(
            _PROPOSALS_KEY.format(slug=slug), json.dumps(list(entries)[:_MAX_PROPOSALS]),
        )
        return self.link_proposals(slug)

    def link_proposals(self, slug: str) -> list[dict]:
        """Each stored proposal against the live links, re-diffed on every read.

        `matches` - a live link to that board has the same match_paths (compared
        as a set, normalised); `differs` - the link exists with other paths,
        both sides returned; `unlinked` - no link to that board here. `link_id`
        is set for the first two.
        """
        live = get_project_links(slug)
        out = []
        for entry in self._stored_proposals(slug):
            link = next((l for l in live if _same_board(l, entry)), None)
            proposed = list(entry.get("match_paths") or [])
            if link is None:
                status, link_id, current = "unlinked", None, None
            else:
                current = list(link.get("match_paths") or [])
                status = "matches" if _paths_key(proposed) == _paths_key(current) else "differs"
                link_id = link["id"]
            out.append({
                "label": entry.get("label"),
                "remote_work_package_id": entry.get("remote_work_package_id"),
                "base_url": entry.get("base_url"),
                "is_default": bool(entry.get("is_default")),
                "match_paths": proposed,
                "status": status,
                "link_id": link_id,
                "current_match_paths": current,
            })
        return out

    def _drop_proposal(self, slug: str, link: dict) -> None:
        """A person acted on this board, so the manifest's proposal is settled.

        Best-effort: a proposal left behind is a line of noise in the UI, never
        a reason to fail the link change that just succeeded.
        """
        try:
            stored = self._stored_proposals(slug)
            kept = [e for e in stored if not _same_board(link, e)]
            if len(kept) != len(stored):
                set_setting(_PROPOSALS_KEY.format(slug=slug), json.dumps(kept))
        except Exception:  # noqa: BLE001
            logger.debug("could not settle the link proposal", exc_info=True)

    def manifest_links(self, slug: str) -> list[dict]:
        """The bindings `.agent-memory/manifest.json` should carry after export.

        This machine's live links - plus what the committed manifest proposed and
        nobody here has acted on yet. Without the second half, a teammate who
        never linked a board (the default: linking is opt-in) would erase the
        repository's bindings at the end of every session, and an unreviewed
        `differs` would revert the committed paths the same way. An explicit act
        on a board - attach, a paths change, an unlink - drops its proposal, and
        from then on this machine's own link is what gets written.

        Known limit, stated so it is not rediscovered: REMOVING a binding from the
        manifest does not propagate to a machine that still has that board
        linked - its next export writes it back. Unlink it there.
        """
        live = get_project_links(slug)
        pending = self._stored_proposals(slug)
        out: list[dict] = []
        for link in live:
            entry = dict(link)
            proposal = next((p for p in pending if _same_board(link, p)), None)
            if proposal is not None and (
                _paths_key(proposal.get("match_paths")) != _paths_key(link.get("match_paths"))
            ):
                entry["match_paths"] = list(proposal.get("match_paths") or [])
            out.append(entry)
        for proposal in pending:
            if not any(_same_board(link, proposal) for link in live):
                out.append(dict(proposal))
        return out

    def queue_status(self, slug: str, *, timeout: float = 6.0) -> dict | None:
        """What the bound board currently holds. None when the project is unbound.

        Called on the session-start path, so it must never raise and never hang:
        an unreachable asoode, a revoked PAT and a project with no link are all
        ordinary outcomes reported in the return value. The short timeout is
        deliberate - a session opening is not the place to wait on a network.

        `remote_only` is the interesting half: tasks that exist on the board but
        not in the local list, i.e. requirements someone added in asoode. Matched
        by title today, because asoode's board fetch drops externalRef (see the
        queued task about it) - good enough to report, not good enough to import,
        which is why this reports rather than writing.
        """
        link = get_default_project_link(slug)
        if link is None:
            return None

        endpoints = get_endpoints()
        board_url = (
            f"{endpoints.app_url}/projects/{link['remote_project_id']}"
            if link.get("remote_project_id") else endpoints.app_url
        )
        status = {
            "bound": True,
            "board_url": board_url,
            "work_package_id": link["remote_work_package_id"],
            "reachable": False,
            "error": None,
            "remote_open": [],
            "remote_only": [],
        }
        pause = get_sync_pause(slug)
        if pause is not None:
            # Paused means no inbound reads either, the board fetch included.
            status["paused"] = {
                **pause,
                "queued_ops": self._outbox.depth(slug) if self._outbox is not None else 0,
            }
            return status
        try:
            container = self.provider_for(link).fetch_container(
                link["remote_work_package_id"], with_tasks=True,
            )
        except ProviderError as e:
            status["error"] = str(e)
            return status
        except Exception as e:  # noqa: BLE001 - session start must survive anything
            status["error"] = f"{type(e).__name__}: {e}"
            return status

        status["reachable"] = True
        # Closed work, in the shared vocabulary rather than one platform's ordinals.
        closed = {"done", "cancelled", "duplicate"}
        remote_open = [
            {"id": t.id, "title": t.title, "state": t.state}
            for t in container.tasks if t.state not in closed
        ]
        status["remote_open"] = remote_open

        local_titles = {
            task.title.strip().lower()
            for task in self._tasks.list_tasks(
                slug, TaskFilter(include_done=True, include_subtasks=True), limit=500,
            ).tasks
        }
        status["remote_only"] = [
            task["title"] for task in remote_open
            if (task["title"] or "").strip().lower() not in local_titles
        ]
        return status

    # ---------- pushing ----------

    def push(self, slug: str, *, limit: int = 500, include_done: bool = True) -> dict:
        """Mirror the local task list onto the linked board.

        Idempotent by `externalRef`, so this is the same call whether it is the
        first push or the fifth. Each task's state is applied after creation:
        asoode creates every task in ToDo, and the column a task sits in is
        cosmetic next to `state`, which is what the local store actually holds.
        """
        if not get_project_links(slug):
            raise ProviderError(
                f"'{slug}' is not linked to an asoode board yet - attach one with "
                "memory_asoode_attach, or create one with memory_asoode_link (both "
                "via memory_more)."
            )
        if self.is_paused(slug):
            raise SyncPausedError(slug)

        listing = self._tasks.list_tasks(
            slug,
            TaskFilter(include_done=include_done, include_subtasks=True),
            limit=limit,
        )
        pushed, failed = [], []
        for task in listing.tasks:
            # Each task goes to ITS OWN board: a monorepo's tasks are spread
            # across per-app boards, so one default for all of them is wrong.
            try:
                link = self.route(slug, task)
            except ProviderError as e:
                failed.append({"task_id": task.id, "title": task.title, "error": str(e)})
                continue
            try:
                provider = self.provider_for(link)
                # The flusher's own path: create-or-look-up by externalRef, a
                # new card gets every field, and the mapping is remembered.
                # Without the mapping a pushed task looks unmirrored to the
                # backfill count and NEW to reconcile - the 54-duplicate shape.
                remote_id, created = self._ensure_remote(slug, task, link, provider)
                self.echo.note(remote_id)
                # An existing card: carry the real state and column over.
                # Skipped for todo so a re-push of an unchanged list is cheap.
                if not created and task.state.value != "todo":
                    self._apply_state(slug, task, link, provider, remote_id, force=True)
                pushed.append({
                    "task_id": task.id, "remote_id": remote_id,
                    "title": task.title, "state": task.state.value,
                    "board": link.get("label"),
                    "work_package_id": link["remote_work_package_id"],
                })
            except ProviderError as e:
                failed.append({"task_id": task.id, "title": task.title, "error": str(e)})

        return {
            "slug": slug,
            "boards": sorted({p["board"] for p in pushed if p["board"]}),
            "pushed": pushed,
            "failed": failed,
            "counts": {"pushed": len(pushed), "failed": len(failed),
                       "considered": len(listing.tasks)},
        }

    # ---------- bulk import ----------

    def bulk_sync(
        self, slug: str, *, link_id: int | None = None,
        task_ids: Sequence[str] | None = None, apply: bool = False,
    ) -> dict:
        """Sync one linked board in ONE asoode import, with the real dates.

        Dry run by default: the bundle is built from the board as it is now
        plus what this project owns, and asoode's `/import/validate` judges it
        without writing anything. `apply=True` validates again, refuses on any
        error, imports, waits for the job, and then records locally what the
        import carried - comments and time as mirrored, the cards' states as
        pushed, and the outbox rows whose effect it wrote as resolved - so the
        live mirror sends none of it a second time.

        `task_ids` narrows it to some tasks, for trying one card first. See
        services/asoode_bulk.py for what is adopted, what is refused and what
        is left to the outbox.
        """
        if self.is_paused(slug):
            raise SyncPausedError(slug)
        link = self._bulk_link(slug, link_id)
        client = self._bulk_client(link)
        if not apply:
            plan, validation = self._bulk_plan(slug, link, client, task_ids)
            return self._bulk_report(slug, link, plan, validation)
        # The flusher must not send a comment, a stretch or a state while the
        # bundle carrying it is in flight, or the board gets it twice.
        with self._flush_lock(slug):
            if self.is_paused(slug):
                raise SyncPausedError(slug)
            plan, validation = self._bulk_plan(slug, link, client, task_ids)
            report = self._bulk_report(slug, link, plan, validation)
            if report["errors"] or not report["valid"]:
                return {**report, "reason": "asoode's validation reported errors; "
                        "nothing was imported"}
            if not plan.counts["tasks"]:
                return {**report, "reason": "no card on this board to sync"}
            for card_id in plan.remote_card_ids:
                self.echo.note(card_id)
            job = self._bulk_run(client, plan.bundle)
            return self._bulk_settle(slug, link, plan, report, job)

    def _bulk_link(self, slug: str, link_id: int | None) -> dict:
        if link_id is not None:
            return self._own_link(slug, link_id)
        link = get_default_project_link(slug)
        if link is None:
            raise LinkNotFoundError(f"'{slug}' has no default linked board")
        return link

    def _bulk_client(self, link: dict):
        """The asoode client behind a link. The import route is asoode's own."""
        provider = self.provider_for(link)
        if provider.name != "asoode":
            raise ProviderError(
                f"bulk sync is an asoode import; this board is on {provider.name}"
            )
        return provider.client

    def _bulk_plan(self, slug: str, link: dict, client, task_ids) -> tuple:
        from memory_mcp.services import asoode_bulk

        local = self._bulk_local(slug, link, task_ids)
        workflows = client.list_workflows()
        asoode_bulk.refuse_unreadable_sets(workflows, link["remote_project_id"])
        card_ids = [local.remote_ids[task.id] for task in local.tasks]
        remote = asoode_bulk.read_remote_board(client, link, card_ids)
        plan = asoode_bulk.build_plan(local, remote)
        validation = client.import_validate(plan.bundle)
        return plan, validation

    def _bulk_local(self, slug: str, link: dict, task_ids):
        """Everything local one bulk sync of this board may carry."""
        from memory_mcp.services.asoode_bulk import BulkSyncRefused, LocalBoard

        if self._outbox is None:
            raise ProviderError("bulk sync needs the outbox, and this bridge has none")
        listing = self._tasks.list_tasks(
            slug,
            TaskFilter(include_done=True, include_archived=True, include_subtasks=True),
            limit=BULK_TASK_LIMIT,
        )
        if listing.total > BULK_TASK_LIMIT:
            raise BulkSyncRefused(
                f"'{slug}' has {listing.total} tasks, more than one bulk sync reads "
                f"({BULK_TASK_LIMIT}); pass task_ids to sync part of it"
            )
        wanted = set(task_ids) if task_ids else None
        in_scope = [t for t in listing.tasks if wanted is None or t.id in wanted]
        remote_ids = self._outbox.link_remote_ids(slug, link["id"])
        adopted = tuple(t for t in in_scope if t.id in remote_ids)
        new_ids = tuple(
            t.id for t in in_scope
            if t.id not in remote_ids and (self._route_or_none(slug, t) or {}).get("id")
            == link["id"]
        )
        ids = [t.id for t in adopted]
        depth = self._outbox.depth(slug)
        if depth > BULK_OUTBOX_LIMIT:
            raise BulkSyncRefused(
                f"the outbox holds {depth} rows; let the mirror drain it below "
                f"{BULK_OUTBOX_LIMIT} first"
            )
        rows = self._outbox.pending(slug, BULK_OUTBOX_LIMIT)
        if depth and not rows:
            raise BulkSyncRefused("the outbox holds rows its read cannot return")
        adopted_ids = set(ids)
        try:
            comments = self._outbox.comments_for_tasks(slug, ids, BULK_ROW_LIMIT)
            time_entries = self._outbox.time_entries_for_tasks(slug, ids, BULK_ROW_LIMIT)
        except RuntimeError as e:
            raise BulkSyncRefused(str(e)) from e
        return LocalBoard(
            link=link,
            tasks=adopted,
            remote_ids={t.id: remote_ids[t.id] for t in adopted},
            comments=comments,
            time_entries=time_entries,
            outbox_rows=tuple(row for row in rows if row["task_id"] in adopted_ids),
            new_task_ids=new_ids,
        )

    def _route_or_none(self, slug: str, task) -> dict | None:
        try:
            return self.route(slug, task)
        except ProviderError:
            return None

    def _bulk_report(self, slug: str, link: dict, plan, validation: dict) -> dict:
        from memory_mcp.services.asoode_bulk import issue_summary

        return {
            "slug": slug,
            "link_id": link["id"],
            "board": link.get("label"),
            "work_package_id": link["remote_work_package_id"],
            "applied": False,
            "bundle_counts": plan.counts,
            "valid": bool(validation.get("valid")),
            "counts": validation.get("counts") or {},
            "adopted_refs": validation.get("adoptedRefs", 0),
            "existing_refs": validation.get("existingRefs", 0),
            "unknown_users": list(validation.get("unknownUsers") or ()),
            "errors": issue_summary(validation.get("errors") or ()),
            "warnings": issue_summary(validation.get("warnings") or ()),
            "skipped": {key: len(value) for key, value in plan.skipped.items()},
            "card_changes": dict(plan.changes),
            "new_tasks_note": (
                "Tasks with no card yet are left to the live mirror: an import "
                "cannot set the externalRef it finds cards by."
            ),
        }

    def _bulk_run(self, client, bundle: dict) -> dict:
        """Start the import and wait for it to finish or the deadline to pass."""
        import time

        from memory_mcp.services.asoode_bulk import JOB_FAILED, JOB_SUCCEEDED

        job = client.import_start(bundle)
        deadline = time.monotonic() + BULK_JOB_DEADLINE_SECONDS
        while job.get("status") not in (JOB_SUCCEEDED, JOB_FAILED):
            if time.monotonic() >= deadline:
                return job
            time.sleep(self.bulk_poll_seconds)
            job = client.import_job(job["id"])
        return job

    def _bulk_settle(self, slug: str, link: dict, plan, report: dict, job: dict) -> dict:
        """Record what a finished job wrote; report a failed or unfinished one."""
        from memory_mcp.repositories.task_repository import BulkImportStamp
        from memory_mcp.services.asoode_bulk import JOB_FAILED, JOB_SUCCEEDED, issue_summary

        job_view = {key: job.get(key) for key in ("id", "status", "phase", "processed", "total")}
        status = job.get("status")
        if status == JOB_FAILED:
            return {**report, "job": job_view, "reason": job.get("error") or "the import failed"}
        if status != JOB_SUCCEEDED:
            # Nothing is stamped: the job may still land. A re-run is safe -
            # every ref is stable, so asoode updates what it already wrote.
            return {**report, "job": job_view, "reason": (
                f"the import had not finished after {BULK_JOB_DEADLINE_SECONDS}s; "
                "nothing was recorded locally. Re-run the bulk sync once asoode "
                "reports the job finished."
            )}
        result = job.get("result") or {}
        refs = result.get("refs") or {}
        task_refs = refs.get("task") or {}
        time_refs = refs.get("timeSpent") or {}
        mismatched = [
            task_id for task_id, card_id in plan.adopted_cards
            if task_refs.get(task_id, card_id) != card_id
        ]
        if mismatched:
            logger.warning("bulk import mapped %d task ref(s) to other cards: %s",
                           len(mismatched), ", ".join(mismatched))
        stamp = BulkImportStamp(
            link_id=link["id"],
            comment_ids=plan.comment_ids,
            time_entries=tuple((entry_id, time_refs.get(entry_id)) for entry_id in plan.new_time_ids),
            task_states=plan.task_states,
        )
        self._outbox.stamp_bulk_import(slug, stamp)
        dropped = self._outbox.resolve_many(slug, plan.outbox_row_ids)
        return {
            **report,
            "applied": True,
            "job": job_view,
            "result_counts": result.get("counts") or {},
            "result_warnings": issue_summary(result.get("warnings") or ()),
            "invited_users": list(result.get("invitedUsers") or ()),
            "stamped": {
                "tasks": len(plan.task_states),
                "comments": len(plan.comment_ids),
                "time_entries": len(plan.new_time_ids),
                "outbox_rows_resolved": dropped,
            },
            "ref_mismatches": mismatched,
        }
