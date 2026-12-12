"""Task service - a standalone task store: capture, lifecycle, comments, time.

The point of this store is capture without interruption: the user drops a
requirement into the list at any moment, and it waits there until they ask for
it. A task is therefore a QUEUED REQUIREMENT, never an instruction - session
start surfaces the list, and nothing in it is picked up unless the user says so.
That prompt-contract is the feature; the storage is the easy part.

Everything here works with no external system attached. Phase 2 mirrors tasks to
an asoode board through an outbox, but a missing or unreachable asoode may only
ever mean "mirroring is paused" - never a degraded local task store.

THE MIRROR CONTRACT, stated once because it was missed one layer at a time: the
local write happens first and always; then, when the project is bound, EVERY
mutation the platform can represent enqueues an outbox op - state, fields,
labels, assignee, parent, comments, attachments, time, archive, delete. A
mutation that the board cannot see is a gap, not a simplification.

THE CLOCK CONTRACT, same reason: every path that ends a stretch of work closes
the open time entry and queues it for mirroring - stop, done, any state change
away from in_progress, release, session end, archive. A clock that only the
explicit `stop` could close was how a finished task kept ticking for hours.
"""

import contextlib
import contextvars
import logging
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from memory_mcp.config import settings
from memory_mcp.context import current_user
from memory_mcp.db.connection import after_commit
from memory_mcp.exceptions import MemoryMCPError, TaskNotFoundError, ValidationError
from memory_mcp.models import (
    CreateTaskRequest, Task, TaskComment, TaskCommentKind, TaskDetail, TaskFilter,
    TaskListResponse, TaskRowMeta, TaskState, TaskTimeEntry, UpdateTaskRequest,
)
from memory_mcp.repositories import (
    ProjectRepository, ProvenanceRepository, SessionRepository, TaskRepository,
)

# States a task can be resumed from. Starting work on a finished task reopens it.
_CLOSED_STATES = {TaskState.DONE, TaskState.CANCELLED, TaskState.DUPLICATE}

# How long a claim survives without the holding session touching the task. Long
# enough for a real stretch of work, short enough that a crashed session's task
# comes back on its own. Checked lazily on the next claim attempt - no sweeper.
CLAIM_LEASE_MINUTES = 30

# How many candidates claim_next will try before giving up for this call.
_CLAIM_ATTEMPTS = 10

# How recent an identical memory_task_add must be to count as a retry of it. A
# minute covers a lost response and an immediate re-send; a deliberate second
# copy asked for after that is created as asked.
ADD_RETRY_WINDOW_SECONDS = 60

# How many recorded plans with one fingerprint recorded_plan weighs. More than
# one only matters when the newest has since lost a task; the bound keeps the
# read small whatever the table holds.
_PLAN_CANDIDATES = 5

# Fields a change to which is worth a remote call. Position, claim and lease are
# local bookkeeping; everything else here has a field on the board.
_MIRRORED_FIELDS = frozenset({
    "state", "title", "description", "priority", "assignee", "labels",
    "due_at", "begin_at", "end_at", "estimated_minutes",
})

# The longest stretch _reconstruct_time will credit to a task closed with no
# clock. A card left in In Progress overnight must not claim the whole night.
_MAX_RECONSTRUCTED_MINUTES = 240

# The closed states as the provenance log spells them, for the evidence lookup.
_CLOSED_STATE_VALUES = tuple(sorted(state.value for state in _CLOSED_STATES))

logger = logging.getLogger(__name__)

# What a role check says when no team exists on this machine at all, so every
# role is accepted rather than every role refused.
NO_TEAM_ROLE_WARNING = (
    "No agent team was found on this machine (no installed agents and no "
    "shipped agents/ folder), so role {role!r} was accepted unchecked."
)


def _installed_roles() -> frozenset[str] | None:
    # Imported here: enforcement pulls in the container, which builds this
    # service, so a module-level import would be circular.
    from memory_mcp.enforcement import known_roles

    return known_roles()


class UnknownRoleError(ValidationError):
    """A task write named a role no installed or shipped agent carries."""


# How memory_task_plan opens the comment that copies the request onto every task
# it creates. That comment is written in the plan's own transaction, so it is no
# evidence that anyone started working the task. The planner builds the body
# from this same text; the two must stay in step.
PLAN_REQUEST_COMMENT_PREFIX = "Decomposed from this request:"


class EstimateEvidence(StrEnum):
    """Where an estimated stretch for a never-started task begins - the `from`
    on its time note, so the number always says what it rests on."""

    CLAIM = "claim"
    FIRST_COMMENT = "first-comment"
    PREVIOUS_CLOSE = "session-previous-close"
    SESSION_START = "session-start"
    # Not evidence of work on its own: the floor every other source is raised
    # to, because nobody works a task before it exists.
    TASK_CREATED = "task-created"


def _is_close(operation: str, details: dict) -> bool:
    """Whether a provenance row records a task being closed: a `task_done`, or a
    `task_update` that moved the state into a closed one."""
    if operation == "task_done":
        return True
    if operation != "task_update":
        return False
    state_to = details.get("state_to")
    return state_to in _CLOSED_STATE_VALUES and details.get("state_from") != state_to


# Set while an INBOUND write is being applied, so it is not mirrored straight
# back out. A contextvar rather than an attribute on the service: the service is
# a process-wide singleton, and blanking its outbox for the duration of an
# import silently dropped the mirror of every concurrent tool call on every
# project - and, when two imports interleaved, left mirroring dead until the
# daemon restarted.
_MIRROR_SUPPRESSED: contextvars.ContextVar[int] = contextvars.ContextVar(
    "mirror_suppressed", default=0,
)


@dataclass(frozen=True)
class AddedTask:
    """What `add_routed` did: the task, where it routes, and whether it is an
    earlier identical task returned instead of a new one."""

    task: Task
    routing: dict | None
    is_deduplicated: bool


class MirroredRerouteError(ValidationError):
    """A re-route refused because the task already has a card where it is.

    task_sync is keyed (task_id, link_id), so changing link_id after the first
    mirror would create a SECOND card on the new board - unless the platform
    can move the card (supports_cross_board_move), in which case the re-route
    is a move and this is not raised. The HTTP layer answers 409.
    """


class BulkAction(StrEnum):
    """What memory_task_bulk can do to many tasks at once."""

    ARCHIVE = "archive"
    UNARCHIVE = "unarchive"
    SET_STATE = "set_state"
    MOVE = "move"
    DELETE = "delete"


#: The most ids one bulk call takes - the same cap asoode's POST /tasks/bulk
#: puts on an explicit selector, so one local bulk is at most one remote call.
BULK_MAX_IDS = 500



#: Title-similarity duplicate warning (similar_tasks). Tuned on this repo's own
#: board: a reworded copy of a task scores >= 0.5, unrelated work < 0.3.
_SIMILAR_THRESHOLD = 0.5
_SIMILAR_MIN_WORDS = 2
_SIMILAR_MAX = 3
_SIMILAR_CLOSED_DAYS = 14
_SIMILAR_SCAN_LIMIT = 500
_TITLE_STOPWORDS = frozenset(
    "the a an and or of to for in on at by with from into is are be it its this "
    "that not no when then than as via per one all any each".split()
)


def _title_words(title: str) -> frozenset[str]:
    import re

    tokens = re.findall(r"[a-z0-9_]+", (title or "").lower())
    return frozenset(
        _stem(t) for t in tokens if len(t) >= 3 and t not in _TITLE_STOPWORDS
    )


def _stem(word: str) -> str:
    """Crude suffix strip so 'reopens' / 'reopening' / 'reopened' meet."""
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            return word[: -len(suffix)]
    return word


def _title_similarity(a: frozenset[str], b: frozenset[str]) -> float:
    """Jaccard, lifted for a short title wholly inside a longer one."""
    if not a or not b:
        return 0.0
    shared = len(a & b)
    jaccard = shared / len(a | b)
    contained = shared / min(len(a), len(b))
    return max(jaccard, contained * 0.75) if shared >= 3 else jaccard

@dataclass(frozen=True)
class _Reroute:
    """What an update's path/target decided about the task's board."""

    routing: dict | None = None
    link_id: int | None = None
    #: The task's link_id changes.
    changes_link: bool = False
    #: The link the task's existing card moves FROM, when it moves at all.
    moves_card_from: int | None = None


class TaskService:
    """Business logic for the task store."""

    def __init__(
        self,
        task_repo: TaskRepository,
        provenance_repo: ProvenanceRepository,
        project_repo: ProjectRepository,
        session_repo: SessionRepository,
        link_resolver=None,
        outbox_repo=None,
        mirror=None,
        attachment_repo=None,
        path_resolver=None,
        board_mover=None,
        role_roster: Callable[[], frozenset[str] | None] | None = None,
        staging_fold: Callable[[str, str, Callable[[str], object]], object] | None = None,
    ):
        self._task_repo = task_repo
        # `(project, task_id, add_comment)`: folds the task's staging notes into
        # one comment and removes them (StagingService.fold). Injected so the
        # task store never imports the memory side; absent, a close does what
        # it always did.
        self._staging_fold = staging_fold
        # The roles a task may be routed to, read at write time so an agent
        # installed mid-session is accepted at once. Injected for tests; the
        # default is enforcement.known_roles. None from it means "no team".
        self._role_roster = role_roster or _installed_roles
        self._provenance_repo = provenance_repo
        self._project_repo = project_repo
        self._session_repo = session_repo
        # Turns a task's `target` (a board name) into a link id. Injected so
        # this service never imports the bridge: a task store must work with
        # no asoode configured at all.
        self._link_resolver = link_resolver
        # The full routing decision - path and target together - as
        # `(project, *, path, target, task) -> (routing, current_link)`
        # (TaskBridge.routing_for). Injected for the same reason. Without it,
        # only `target` routes, exactly as before path routing existed.
        self._path_resolver = path_resolver
        # `(project, from_link_id, to_link_id) -> bool`: can a card that already
        # exists on one linked board be MOVED to the other (TaskBridge.
        # can_move_card)? Injected for the same reason. Without it, or when it
        # says no, re-routing a mirrored task is refused as it always was.
        self._board_mover = board_mover
        # The bridge's durable half. Both optional: a task store with no asoode
        # configured must behave exactly as it always has.
        self._outbox = outbox_repo
        self._mirror = mirror
        self._attachments = attachment_repo
        # One lock per project, guarding the read-modify-write in claim_next.
        # DuckDB is single-writer and this repo opens a connection per
        # operation, so the "pick a task, then claim it" pair needs serializing.
        # A plain lock is a COMPLETE fix here and nothing heavier is warranted:
        # there is exactly one daemon (the 127.0.0.1:8765 bind plus launchd
        # KeepAlive make a second impossible) and _api runs handlers in that one
        # process's worker threads. If MEMORY_MCP_MODE=server ever runs several
        # daemons, this lock stops being enough and the claim must move to the
        # SQLite registry, where a cross-process UPDATE ... WHERE is atomic.
        self._claim_locks: dict[str, threading.Lock] = {}
        # The same shape for add_routed's "look for an identical task, else
        # create" pair: two identical adds racing must not both miss.
        self._add_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _claim_lock(self, project: str) -> threading.Lock:
        return self._project_lock(self._claim_locks, project)

    def _project_lock(self, locks: dict[str, threading.Lock], project: str) -> threading.Lock:
        with self._locks_guard:
            lock = locks.get(project)
            if lock is None:
                lock = threading.Lock()
                locks[project] = lock
            return lock

    # ---------- helpers ----------

    def _actor(self) -> str | None:
        """Who performed this, for the audit trail. Unattributed in local mode,
        exactly like memory provenance."""
        if not settings.server_mode:
            return None
        return current_user().id

    def _record(self, project: str, task_id: str, operation: str, details: dict) -> None:
        """Audit every task mutation, the way MemoryService does for memories.

        The provenance table has no FK and its `memory_id` column is just an
        entity id, so task rows sit alongside memory rows and stay readable
        through the same repository.
        """
        self._provenance_repo.record(
            project, task_id, operation, details, actor=self._actor(),
        )

    def _require(self, project: str, task_id: str) -> Task:
        task = self._task_repo.get(project, task_id)
        if task is None:
            raise TaskNotFoundError(f"Task not found: {task_id}")
        return task

    def _check_parentable(self, project: str, parent_id: str) -> Task:
        """A sub-task's parent must exist, and must not be a sub-task itself.

        ONE LEVEL, stated by the user: "a task with a parentId can not have sub
        tasks". Two reasons it is enforced here rather than left to callers:

        - asoode nests one level too (`parentId` on create, `convert-to-task` to
          promote), so a grandchild is a local shape the board cannot hold - it
          would mirror as a sibling of its own parent and the hierarchy would be
          a lie on one side or the other.
        - Every write path goes through this method: memory_task_add, the
          daemon's POST /tasks route, and memory_task_plan's parent_index (which
          checks the shape of the plan first, so it can name the offending item
          before anything is created). A guard in the tool layer would have left
          the HTTP route as the hole in the fence.

        The missing-parent check rides along because it was missing entirely: a
        typo'd parent_id used to create a top-level task that quietly claimed to
        be a child of nothing.
        """
        parent = self._task_repo.get(project, parent_id)
        if parent is None:
            raise TaskNotFoundError(f"No such parent task: {parent_id}")
        if parent.parent_id:
            raise ValidationError(
                f"{parent.title!r} ({parent_id}) is itself a sub-task of "
                f"{parent.parent_id}, and sub-tasks cannot have sub-tasks. Hang "
                f"this under {parent.parent_id} instead, or promote the parent "
                f"first with memory_task_convert (via memory_more)."
            )
        return parent

    # ---------- create ----------

    def check_role(self, role: str | None) -> str | None:
        """Refuse a role no agent on this machine carries.

        Every task write goes through here - MCP tools, the CLI, the web routes
        and the planner - because a misspelled role is accepted silently
        otherwise, is claimable by nobody, and reaches the board as a label for
        an agent that does not exist. None and "" pass (no role, or clearing
        it). Returns a warning when no team exists anywhere and the role was
        accepted unchecked; raises UnknownRoleError naming the valid roles.
        """
        if not role:
            return None
        roster = self._role_roster()
        if roster is None:
            warning = NO_TEAM_ROLE_WARNING.format(role=role)
            logger.warning(warning)
            return warning
        if role in roster:
            return None
        valid = ", ".join(sorted(roster))
        raise UnknownRoleError(
            f"Unknown role {role!r}: no agent on this machine has that name. "
            f"Valid roles: {valid}. Pass an empty string to clear the role."
        )

    def create(self, request: CreateTaskRequest) -> Task:
        return self.create_routed(request)[0]

    def add_routed(self, request: CreateTaskRequest) -> AddedTask:
        """memory_task_add's create, safe to retry.

        A call whose response was lost is re-sent by its caller, and without
        this a daemon restart turns one requirement into two local tasks and two
        board cards. So an add whose title, description and parent exactly match
        a live task created in this project within ADD_RETRY_WINDOW_SECONDS
        returns THAT task, flagged, and creates nothing.

        Deliberately narrow, and deliberately not in `create_routed`: the board
        import and the UI's POST /tasks also create through that, and two
        identical cards arriving from the board are two cards. Past the window
        an identical add is a deliberate second copy and is created.
        """
        title = request.title.strip()
        description = request.description.strip() if request.description is not None else None
        with self._project_lock(self._add_locks, request.project):
            existing = self._task_repo.recent_identical(
                request.project, title, description, request.parent_id,
                ADD_RETRY_WINDOW_SECONDS,
            )
            if existing is not None:
                return AddedTask(task=existing, routing=None, is_deduplicated=True)
            task, routing = self.create_routed(request)
        return AddedTask(task=task, routing=routing, is_deduplicated=False)

    # ---------- plans ----------

    def recorded_plan(
        self, project: str, request_hash: str, window_seconds: int,
    ) -> tuple[Task, ...] | None:
        """The tasks of the newest plan recorded under `request_hash` within
        `window_seconds` whose tasks all still exist unarchived, in plan order;
        None when there is no such plan.

        A plan that has lost a task - deleted, or archived - no longer counts:
        returning the survivors would answer a retry with part of a plan and
        call it the whole.
        """
        plans = self._task_repo.recent_plans(
            project, request_hash, window_seconds, _PLAN_CANDIDATES,
        )
        if not plans:
            return None
        candidate_ids = tuple(task_id for plan in plans for task_id in plan)
        live = self._task_repo.live_tasks(project, candidate_ids)
        by_id = {task.id: task for task in live}
        for plan in plans:
            if all(task_id in by_id for task_id in plan):
                return tuple(by_id[task_id] for task_id in plan)
        return None

    def record_plan(
        self, project: str, request_hash: str, task_ids: Sequence[str], retain_seconds: int,
    ) -> None:
        """Remember the tasks one plan created, so a retry can find them, and
        drop records older than `retain_seconds`. Joins an open transaction, so
        it rolls back with the plan it describes."""
        plan_uuid = uuid.uuid4()
        plan_id = str(plan_uuid)
        self._task_repo.record_plan(project, plan_id, request_hash, task_ids, retain_seconds)

    def create_routed(self, request: CreateTaskRequest) -> tuple[Task, dict | None]:
        """Create a task and say where it routes: `(task, routing)`.

        `routing` is None when there was nothing to decide - no path, no target,
        and fewer than two boards. Resolution happens BEFORE the insert, so a
        refused route (wrong board name, a path outside the repo, a tie, a path
        and a target that disagree) creates nothing.
        """
        task_id = str(uuid.uuid4())
        self.check_role(request.role)
        if request.parent_id:
            self._check_parentable(request.project, request.parent_id)
        routing, _ = self._resolve_path(request.project, request.path, request.target)
        if self._path_resolver is None:
            link_id = self._resolve_target(request.project, request.target)
        else:
            # Only a DECIDED board is frozen into link_id. A path that matched
            # nothing, or no path at all, leaves it None, which follows the
            # project default - the rule every pre-routing task already lives by.
            link_id = routing["link_id"] if routing and routing["matched"] else None
        position = self._task_repo.next_position(request.project, request.parent_id)

        task = self._task_repo.insert(
            project=request.project,
            task_id=task_id,
            title=request.title.strip(),
            description=request.description,
            state=TaskState.TODO.value,
            priority=request.priority,
            assignee=request.assignee,
            labels=request.labels,
            due_at=request.due_at,
            begin_at=request.begin_at,
            end_at=request.end_at,
            estimated_minutes=request.estimated_minutes,
            parent_id=request.parent_id,
            position=position,
            source=request.source.value,
            link_id=link_id,
            role=request.role,
        )

        self._project_repo.touch(request.project)
        self._record(
            request.project, task_id, "task_create",
            {"title": task.title, "source": task.source, "priority": task.priority},
        )
        if routing is not None:
            self._record_route(request.project, task_id, routing)
        self._enqueue(request.project, task_id, "create", {"title": task.title})
        if task.role:
            # So the board says which agent the card is for. Queued, never
            # blocking: creating a task must not wait on the network.
            self._enqueue(request.project, task_id, "role", {"role": task.role})
        return task, routing

    # ---------- read ----------

    def _enqueue(self, project: str, task_id: str, op: str, payload: dict | None = None) -> None:
        """Record that a task changed, and nudge a mirror.

        Both halves are best-effort by design: the local write has already
        happened and is the source of truth. An unreachable asoode, a missing
        credential and an unlinked project are all ordinary outcomes here, never
        a reason to fail the edit that just succeeded.

        Inside a transaction the two halves part company. The outbox row is
        local, so it stays IN the transaction and rolls back with everything
        else. The mirror nudge is not: it spawns a thread that POSTs to asoode,
        and a ROLLBACK cannot un-POST. A plan that fails on task 4 would
        otherwise leave three cards on the board with no local rows behind them
        - the exact shape that produced 54 duplicates once already. So the nudge
        waits for the commit.
        """
        if self._outbox is None or _MIRROR_SUPPRESSED.get():
            return
        try:
            self._outbox.enqueue(project, task_id, op, payload)
        except Exception:  # noqa: BLE001
            return
        if self._mirror is None:
            return

        def _nudge() -> None:
            try:
                self._mirror(project)
            except Exception:  # noqa: BLE001
                pass

        # False means there is no transaction to wait for - mirror now, as ever.
        if not after_commit(_nudge, key=("mirror", project)):
            _nudge()

    @contextlib.contextmanager
    def suppress_mirroring(self):
        """Apply inbound writes without mirroring them back out.

        Scoped to the calling context - the importer's own thread - so a tool
        call landing on another thread meanwhile keeps its mirror. Re-entrant.
        """
        token = _MIRROR_SUPPRESSED.set(_MIRROR_SUPPRESSED.get() + 1)
        try:
            yield
        finally:
            _MIRROR_SUPPRESSED.reset(token)

    def _resolve_target(self, project: str, target: str | None) -> int | None:
        """A task's board, or None for the project's default. Raises if the name
        is wrong - a task silently landing on the wrong board is worse than a
        rejected create."""
        if not target or self._link_resolver is None:
            return None
        return self._link_resolver(project, target)

    def _resolve_path(
        self, project: str, path: str | None, target: str | None, task: Task | None = None,
    ) -> tuple[dict | None, dict | None]:
        """`(routing, current_link)` from the injected resolver; `(None, None)`
        when none is wired. Raises what the resolver refuses."""
        if self._path_resolver is None:
            return None, None
        return self._path_resolver(project, path=path, target=target, task=task)

    def _record_route(self, project: str, task_id: str, routing: dict) -> None:
        """Why the task landed where it did. The tool reply that says so is
        gone once the session is, and route() runs later, at flush time."""
        self._record(project, task_id, "task_route", {
            key: routing.get(key)
            for key in (
                "path", "normalised", "matched", "matched_prefix", "link_id",
                "board", "reason",
            )
        })

    def get(self, project: str, task_id: str) -> Task:
        return self._require(project, task_id)

    def detail(self, project: str, task_id: str) -> TaskDetail:
        task = self._require(project, task_id)
        entries = self._task_repo.entries_for(project, task_id)
        children = self._task_repo.children_of(project, task_id)
        own_minutes = self._task_repo.seconds_spent(project, task_id) // 60
        return TaskDetail(
            attachments=self.attachments(project, task_id),
            task=task,
            comments=self._task_repo.comments_for(project, task_id),
            time_entries=entries,
            subtasks=children,
            minutes_spent=own_minutes,
            minutes_spent_total=own_minutes + sum(
                self._task_repo.seconds_spent(project, c.id) // 60 for c in children
            ),
            running=any(e.end_at is None for e in entries),
        )

    def activity(self, project: str, task_id: str) -> list:
        """The task's audit trail. Every mutation writes a provenance row, so
        this is a real history rather than a reconstruction."""
        self._require(project, task_id)
        return self._provenance_repo.for_memory(project, task_id)

    def similar_tasks(
        self,
        project: str,
        title: str,
        *,
        exclude_ids: Sequence[str] = (),
    ) -> list[dict]:
        """Tasks whose titles look like `title`: open, or closed recently.

        A WARNING for the caller, never a refusal - the lead now creates tasks
        before every dispatch, and without a look at the board it re-creates
        work that is already there. Title words only: deterministic, no model
        call on the write path, and a near-identical title is the duplicate that
        actually happens. Exact retries are deduplicated elsewhere.
        """
        words = _title_words(title)
        if len(words) < _SIMILAR_MIN_WORDS:
            return []
        listed = self._task_repo.list_tasks(
            project,
            TaskFilter(include_done=True, include_subtasks=True),
            _SIMILAR_SCAN_LIMIT,
            0,
        )[0]
        cutoff = datetime.now() - timedelta(days=_SIMILAR_CLOSED_DAYS)
        skip = set(exclude_ids)
        found: list[tuple[float, Task]] = []
        for task in listed:
            if task.id in skip or task.state in (TaskState.CANCELLED, TaskState.DUPLICATE):
                continue
            if task.done_at is not None and task.done_at < cutoff:
                continue
            score = _title_similarity(words, _title_words(task.title))
            if score >= _SIMILAR_THRESHOLD:
                found.append((score, task))
        found.sort(key=lambda pair: pair[0], reverse=True)
        return [
            {"id": t.id, "title": t.title, "state": str(t.state),
             "parent_id": t.parent_id, "similarity": round(score, 2)}
            for score, t in found[:_SIMILAR_MAX]
        ]

    def list_tasks(
        self,
        project: str,
        filters: TaskFilter | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> TaskListResponse:
        tasks, total, open_count = self._task_repo.list_tasks(
            project, filters or TaskFilter(), limit, offset,
        )
        counts = self._task_repo.list_meta(project)
        # Every returned task gets an entry, even an all-zero one: a caller
        # reading meta[task.id] should never have to guess whether a missing key
        # means "none" or "not loaded".
        meta = {
            task.id: TaskRowMeta(**counts.get(task.id, {})) for task in tasks
        }
        return TaskListResponse(
            tasks=tasks, total=total, open_count=open_count,
            running_ids=[tid for tid, row in meta.items() if row.running],
            meta=meta,
        )

    def queued(self, project: str) -> list[Task]:
        """Everything still waiting, for session start. Uncapped on purpose: a
        requirement the user parked must never be silently dropped from the
        brief because it fell outside a top-N."""
        return self._task_repo.open_tasks(project)

    def count_open(self, project: str) -> int:
        return self._task_repo.count_open(project)

    # ---------- update ----------

    def update(self, request: UpdateTaskRequest) -> tuple[Task, list[str]]:
        """Apply the given fields. Returns (task, names of fields that changed)."""
        task, changed, _ = self.update_routed(request)
        return task, changed

    def _reroute(self, request: UpdateTaskRequest, before: Task) -> _Reroute:
        """Resolve an update's path/target into a _Reroute.

        A task that already has a card on the board it would leave is MOVED
        there when the platform can carry a card between the two boards
        (`board_mover`), and refused otherwise - before anything is written
        (MirroredRerouteError). A path matching no board is no evidence, so
        the task keeps the board it has.
        """
        current: dict | None = None
        if self._path_resolver is None:
            if not request.target:
                return _Reroute()
            new_id = self._resolve_target(request.project, request.target)
            current_id = before.link_id
            routing = None
        else:
            routing, current = self._resolve_path(
                request.project, request.path, request.target, before,
            )
            if routing is None or not routing["matched"]:
                return _Reroute(routing=routing)
            new_id = routing["link_id"]
            current_id = current["id"] if current else None

        has_card_elsewhere = (
            current_id is not None and new_id != current_id and self._outbox is not None
            and self._outbox.remote_id(request.project, before.id, current_id)
        )
        if has_card_elsewhere and self._can_move_card(request.project, current_id, new_id):
            return _Reroute(
                routing=routing, link_id=new_id, changes_link=True,
                moves_card_from=current_id,
            )
        if has_card_elsewhere:
            here = (
                (current or {}).get("label")
                or (current or {}).get("remote_work_package_id")
                or f"link {current_id}"
            )
            there = (routing or {}).get("board") or f"link {new_id}"
            raise MirroredRerouteError(
                f"{before.title!r} already has a card on board {here!r}. Moving it "
                f"to {there!r} would create a SECOND card - this board cannot move a card to that one. "
                f"Move or close the card on {here!r} by hand, then re-create the "
                "task with the right path."
            )
        return _Reroute(
            routing=routing, link_id=new_id, changes_link=new_id != before.link_id,
        )

    def _can_move_card(self, project: str, from_link: int, to_link: int | None) -> bool:
        if self._board_mover is None or to_link is None:
            return False
        return bool(self._board_mover(project, from_link, to_link))

    def update_routed(
        self, request: UpdateTaskRequest, session_id: str | None = None,
    ) -> tuple[Task, list[str], dict | None]:
        """update() plus the routing decision when `path` or `target` was passed.

        Returns (task, changed, routing). A link change shows in `changed` as
        `link_id`. For a task with no card yet it queues no mirror op of its
        own: the pending create routes by link_id when it flushes. For a task
        whose card the platform can move, it queues a `move` op, re-points the
        task's sub-tasks at the new board too (their cards travel with it), and
        `routing` gains `board_move: true`.

        `session_id` is the memory session making the change. A close splits a
        never-started task's estimate by it; a move to in_progress makes it the
        owner of the clock it starts, so memory_session_end can stop it.
        """
        before = self._require(request.project, request.task_id)
        self.check_role(request.role)

        reroute = _Reroute()
        if request.path is not None or request.target is not None:
            reroute = self._reroute(request, before)
        routing, new_link_id, link_changes = (
            reroute.routing, reroute.link_id, reroute.changes_link,
        )
        if reroute.moves_card_from is not None and routing is not None:
            routing = {**routing, "board_move": True}

        role_changed = False
        fields: dict = {}
        if link_changes:
            fields["link_id"] = new_link_id
        if request.title is not None:
            fields["title"] = request.title.strip()
        if request.description is not None:
            fields["description"] = request.description
        if request.state is not None:
            fields["state"] = request.state.value
        if request.priority is not None:
            fields["priority"] = request.priority
        if request.assignee is not None:
            fields["assignee"] = request.assignee
        if request.labels is not None:
            fields["labels"] = request.labels
        if request.due_at is not None:
            fields["due_at"] = request.due_at
        if request.begin_at is not None:
            fields["begin_at"] = request.begin_at
        if request.end_at is not None:
            fields["end_at"] = request.end_at
        if request.estimated_minutes is not None:
            fields["estimated_minutes"] = request.estimated_minutes
        if request.position is not None:
            fields["position"] = request.position
        if request.role is not None:
            # "" clears it: a task re-opened to any agent has to be expressible,
            # and None already means "leave this field alone".
            fields["role"] = request.role or None
            role_changed = True

        if not fields:
            if routing is not None:
                self._record_route(request.project, request.task_id, routing)
            return before, [], routing

        # update(state='done') is the other way to finish a task, so it folds
        # the staging notes exactly as done() does - before the state is written.
        if request.state == TaskState.DONE and before.state != TaskState.DONE:
            self._fold_staging(request.project, request.task_id)
        task = self._task_repo.update(request.project, request.task_id, fields)
        if routing is not None:
            self._record_route(request.project, request.task_id, routing)
        if reroute.moves_card_from is not None:
            self._queue_board_move(
                request.project, request.task_id, reroute.moves_card_from, new_link_id,
            )

        state_changed = request.state is not None and request.state != before.state
        closed: list = []
        recovered: dict | None = None
        # done_at follows the state, and is stamped from the DB clock so every
        # timestamp in the file comes from one source.
        if state_changed:
            if request.state == TaskState.DONE and task.done_at is None:
                task = self._task_repo.mark_done(
                    request.project, request.task_id, TaskState.DONE.value,
                )
            elif request.state != TaskState.DONE and task.done_at is not None:
                task = self._task_repo.update(
                    request.project, request.task_id, {"done_at": None},
                )
            # Leaving in_progress - to done, paused, blocked, anything - is the
            # work stopping, so the clock stops with it. This was the reported
            # bug: a task moved to done through update kept clocking forever,
            # because only `stop` and `done` knew about the clock.
            if before.state == TaskState.IN_PROGRESS:
                closed = self._stop_running(request.project, request.task_id)
            # ...and entering it STARTS one, which is the other half of the same
            # rule and was missing. `update(state='in_progress')` moved the card
            # to In Progress on the board and started no clock, so every task
            # closed that way recorded zero minutes: 39% of done tasks had no
            # time entry at all. "Move the task" is the natural call for an
            # agent not thinking about the clock, which is what made it the
            # biggest single source of lost time.
            #
            # NOT for an inbound apply. The importer holds suppress_mirroring
            # while it writes what the board already says; opening an entry
            # there would invent local time for a card a person dragged, and
            # then mirror it straight back as a time entry nobody worked.
            elif (
                request.state == TaskState.IN_PROGRESS
                and not _MIRROR_SUPPRESSED.get()
                and self._task_repo.running_entry(
                    request.project, request.task_id,
                ) is None
            ):
                # Owned by the caller's session, so memory_session_end stops it.
                self._task_repo.start_entry(
                    request.project, str(uuid.uuid4()), request.task_id, session_id,
                )
            # A finished task is nobody's work any more, whichever verb finished it.
            if request.state == TaskState.DONE:
                self._task_repo.release(request.project, request.task_id, None)
            # Closed with nothing ever clocked: recover the stretch if the state
            # history evidences one. Same rule as done(), because `update(state=
            # 'done')` is the other way to finish a task and must not be the
            # cheap way to finish it at zero minutes.
            # `before`, not the row as it is now: the release above has already
            # cleared the claim, and the claim is part of the evidence.
            if (
                request.state in _CLOSED_STATES and not closed
                and before.state not in _CLOSED_STATES
            ):
                recovered = self._reconstruct_time(
                    request.project, before, session_id,
                )

        changed = sorted(fields.keys())
        self._touch_lease(request.project, request.task_id)
        self._record(
            request.project, request.task_id, "task_update",
            {
                "changed": changed,
                "state_from": before.state.value,
                "state_to": task.state.value,
                "clock_stopped": bool(closed),
                "time_recovered": recovered,
                "session_id": session_id,
            },
        )
        # Every field the board can hold. A local-only edit (position, claim,
        # lease) must not queue a mirror that would be a no-op round trip. The
        # payload carries the previous labels and assignee so the flusher can
        # take off what was removed without touching what a human added.
        if _MIRRORED_FIELDS & set(changed):
            payload: dict = {"state": task.state.value, "changed": changed}
            if "labels" in changed:
                payload["labels_before"] = list(before.labels)
            if "assignee" in changed:
                payload["assignee_before"] = before.assignee
            self._enqueue(request.project, request.task_id, "update", payload)
        if closed or (recovered or {}).get("recorded"):
            self._enqueue(request.project, request.task_id, "time", {})
        if role_changed:
            # Its own op: the update op reconciles state, and the role label is a
            # separate remote call that must retry on its own if it fails.
            self._enqueue(request.project, request.task_id, "role", {
                "role": task.role,
            })
        return task, changed, routing

    def _queue_board_move(
        self, project: str, task_id: str, from_link: int, to_link: int | None,
    ) -> None:
        """The task's card is moving boards: its sub-tasks go with it.

        The platform carries the sub-task cards, so locally they follow the
        parent to the new board - otherwise their next edit would route to the
        old one and find no card there. Queued as its own op so the move
        happens even when nothing else about the task changes.
        """
        descendants = self._task_repo.descendant_ids(project, task_id)
        self._task_repo.set_link_many(project, descendants, to_link)
        self._record(project, task_id, "task_board_move", {
            "from_link": from_link, "to_link": to_link,
            "sub_tasks": len(descendants),
        })
        self._enqueue(project, task_id, "move", {
            "from_link": from_link, "to_link": to_link,
        })

    def reorder(self, project: str, ordered_ids: list[str]) -> int:
        """Apply a manual order to the given tasks, in the order supplied."""
        known = [tid for tid in ordered_ids if self._task_repo.get(project, tid)]
        count = self._task_repo.set_positions(project, known)
        for index, task_id in enumerate(known):
            self._touch_lease(project, task_id)
            self._record(project, task_id, "task_reorder", {"position": index})
        return count

    # ---------- attachments ----------
    #
    # A file the work produced - a screenshot proving a fix, a log, a diff -
    # belongs on the task, and on the remote task too. Bytes are copied into a
    # content-addressed store rather than referenced in place: the source is
    # usually a scratch file that will be gone by the time anyone looks.

    #: Above this a mirror would make the flusher look hung, and no task platform
    #: wants a 100 MB attachment anyway. Refused with the size named.
    MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024

    def attach(
        self, project: str, task_id: str, source_path: str,
        filename: str | None = None, content_type: str | None = None,
    ) -> "TaskAttachment":
        """Attach a file that exists on disk to a task.

        Idempotent per (task, bytes): attaching a file this task already holds
        returns the existing attachment unchanged - no second row, no audit
        entry, no outbox op - so the board never gets the same file twice. The
        blob is still restored first if it went missing from the store.
        """
        import hashlib
        import mimetypes
        import shutil
        import uuid
        from pathlib import Path as _Path

        from memory_mcp.config import settings
        from memory_mcp.models import TaskAttachment

        self._require(project, task_id)
        src = _Path(source_path).expanduser()
        if not src.is_file():
            raise MemoryMCPError(f"no file at {source_path}")
        size = src.stat().st_size
        if size > self.MAX_ATTACHMENT_BYTES:
            raise MemoryMCPError(
                f"{src.name} is {size / 1_048_576:.1f} MB, over the "
                f"{self.MAX_ATTACHMENT_BYTES // 1_048_576} MB attachment limit"
            )
        if size == 0:
            raise MemoryMCPError(f"{src.name} is empty")

        digest = hashlib.sha256()
        with src.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        sha = digest.hexdigest()

        # Content-addressed, so the same screenshot on two tasks is one blob.
        store = _Path(settings.data_dir) / "attachments" / project / sha[:2]
        store.mkdir(parents=True, exist_ok=True)
        blob = store / sha
        if not blob.exists():
            shutil.copyfile(src, blob)

        name = filename or src.name
        attachment = TaskAttachment(
            id=str(uuid.uuid4()), task_id=task_id, filename=name,
            content_type=content_type or mimetypes.guess_type(name)[0]
            or "application/octet-stream",
            size_bytes=size, sha256=sha,
        )
        if self._attachments is not None:
            # Look-then-insert under the per-project lock: a compose-box bind
            # and a tool call attaching the same bytes to the same task can
            # arrive on two worker threads at once.
            with self._claim_lock(project):
                existing = self._attachments.find_by_hash(project, task_id, sha)
                if existing is not None:
                    return existing
                self._attachments.add(project, attachment, str(blob))
        self._record(project, task_id, "task_attach",
                     {"filename": name, "size_bytes": size})
        self._enqueue(project, task_id, "attachment", {"attachment_id": attachment.id})
        return attachment

    def attachments(self, project: str, task_id: str) -> list:
        if self._attachments is None:
            return []
        return self._attachments.list_for(project, task_id)

    def detach(self, project: str, attachment_id: str) -> bool:
        """Remove an attachment. The blob goes only when nothing else uses it.

        The remote copy goes too: an attachment removed here and still on the
        board is the same divergence as one never sent.
        """
        if self._attachments is None:
            return False
        found = self._attachments.get(project, attachment_id)
        orphan = self._attachments.delete(project, attachment_id)
        if orphan:
            from pathlib import Path as _Path

            try:
                _Path(orphan).unlink(missing_ok=True)
            except OSError:
                pass
        if found is not None:
            attachment = found[0]
            self._record(project, attachment.task_id, "task_detach",
                         {"filename": attachment.filename})
            self._enqueue(project, attachment.task_id, "detach", {
                "filename": attachment.filename, "attachment_id": attachment.id,
            })
        return True

    def set_link(self, project: str, task_id: str, link_id: int | None) -> Task:
        """Point a task at a linked board. Used by the importer, which knows the
        board a task came from, and by a later re-route."""
        task = self._task_repo.update(project, task_id, {"link_id": link_id})
        self._record(project, task_id, "task_link", {"link_id": link_id})
        return task

    def set_state(self, project: str, task_id: str, state: TaskState) -> Task:
        task, _ = self.update(
            UpdateTaskRequest(project=project, task_id=task_id, state=state)
        )
        return task

    # ---------- claims ----------
    #
    # Several Claude Code sessions run against one project at once. A task must
    # be picked up by exactly one of them, and never by a session that is busy.
    #
    # The rule is PULL, NOT PUSH. The daemon cannot push to a session - sessions
    # only speak when they call a tool - so work is never routed TO a session;
    # a session asks FOR work when it has finished what it was doing. Only the
    # session knows whether it is mid-task, which makes "idle" definitionally
    # correct with no heartbeat protocol: a busy session simply never asks.

    def claim_next(
        self, project: str, session_id: str, ttl_minutes: int = CLAIM_LEASE_MINUTES,
        role: str | None = None,
    ) -> Task | None:
        """Take the next available task for this session, or None if there is none.

        Serialized per project: picking a candidate and claiming it is a
        read-modify-write, and the conditional UPDATE inside `claim` is what
        makes the race safe even if two callers slip past the lock - its
        rowcount decides the winner, so a loser simply moves to the next task.
        """
        self._session_repo.touch(project, session_id)
        with self._claim_lock(project):
            # Bounded rather than `while True`: losing the conditional UPDATE
            # means the row is now held, so the next pass sees a different
            # candidate and this terminates in one or two passes. The cap only
            # rules out a spin if that assumption is ever broken.
            for _ in range(_CLAIM_ATTEMPTS):
                candidate = self._task_repo.next_claimable(project, role)
                if candidate is None:
                    return None
                if self._task_repo.claim(
                    project, candidate.id, session_id, ttl_minutes, role,
                ):
                    self._record(
                        project, candidate.id, "task_claim",
                        {
                            "session_id": session_id,
                            "lease_minutes": ttl_minutes,
                            "role": role,
                        },
                    )
                    return self._task_repo.get(project, candidate.id)
            return None

    def release(self, project: str, task_id: str, session_id: str | None = None) -> Task:
        """Give a claim back so another session can take the task.

        Handing a task back means not working on it, so its clock stops and the
        stretch is mirrored. The state is left alone: an in_progress task with
        no holder and no running clock is exactly what "abandoned mid-way" looks
        like, and the next session picks it up as actionable.
        """
        self._require(project, task_id)
        if session_id:
            self._session_repo.touch(project, session_id)
        released = self._task_repo.release(project, task_id, session_id)
        if released:
            closed = self._stop_running(project, task_id)
            self._record(project, task_id, "task_release",
                         {"session_id": session_id, "clock_stopped": bool(closed)})
            if closed:
                self._enqueue(project, task_id, "time", {})
        return self._require(project, task_id)

    def release_session(self, project: str, session_id: str) -> int:
        """Release everything a session holds. Called when the session ends, so a
        session that stops without releasing does not park its tasks until the
        lease runs out.

        Stops that session's clocks too - the ones on tasks it holds AND the ones
        it started without claiming - so ending a session can never leave a task
        clocking. Each closed stretch is mirrored like any other."""
        return self.end_session(project, session_id)["released"]

    def end_session(self, project: str, session_id: str) -> dict:
        """release_session, reporting both halves: claims released and the task
        ids whose clocks were stopped."""
        held = self._task_repo.claimed_by_session(project, session_id)
        count = self._task_repo.release_session(project, session_id)
        for task in held:
            self._record(
                project, task.id, "task_release",
                {"session_id": session_id, "reason": "session_end"},
            )
        stopped = self.stop_session_clocks(project, session_id, extra=[t.id for t in held])
        return {"released": count, "clocks_stopped": stopped}

    def stop_session_clocks(
        self, project: str, session_id: str, extra: list[str] | None = None,
    ) -> list[str]:
        """Close every clock this session started. Returns the task ids stopped."""
        task_ids = list(dict.fromkeys(
            self._task_repo.running_task_ids_for_session(project, session_id)
            + list(extra or []),
        ))
        stopped = []
        for task_id in task_ids:
            closed = self._stop_running(project, task_id)
            if not closed:
                continue
            stopped.append(task_id)
            self._record(project, task_id, "task_stop",
                         {"session_id": session_id, "reason": "session_end",
                          "entries": [e.id for e in closed]})
            self._enqueue(project, task_id, "time", {})
        return stopped

    def sweep_expired(self, project: str) -> dict:
        """Clean up after sessions that never came back.

        A claim whose lease has run out is already ignored by the next claim,
        but the clock its holder left running was not - it kept counting, and
        was never mirrored because only a closed stretch is sent. Called at
        session start.

        Only leases expired by a full further lease period - an hour with no
        mutation at all, since any comment, update or start refreshes the lease.
        Expiry alone was too eager: an agent forty minutes into a build that
        comments nothing meanwhile would have had its clock closed and its task
        released by an unrelated session starting. An hour of silence is the
        signal that a session is gone, and an agent that works longer than that
        without a comment is violating its own brief.
        """
        released, clocks = [], []
        for task in self._task_repo.expired_claims(project, grace_minutes=CLAIM_LEASE_MINUTES):
            closed = self._stop_running(project, task.id)
            self._task_repo.release(project, task.id, None)
            self._record(project, task.id, "task_lease_expired",
                         {"session_id": task.claimed_by, "clock_stopped": bool(closed)})
            released.append(task.id)
            if closed:
                clocks.append(task.id)
                self._enqueue(project, task.id, "time", {})
        return {"released": released, "clocks_stopped": clocks}

    def _touch_lease(self, project: str, task_id: str) -> None:
        """Push out the lease of a claimed task whenever it is worked on.

        This is the lease refresh: any mutation of a task is proof the holder is
        alive, so no separate heartbeat is needed for the common case of a long
        stretch of work on one task.
        """
        try:
            self._task_repo.extend_lease(project, task_id, CLAIM_LEASE_MINUTES)
        except Exception:  # noqa: BLE001 - a lease refresh must never fail a write
            pass

    # ---------- comments ----------

    def comment(
        self,
        project: str,
        task_id: str,
        body: str,
        kind: str = "note",
        author: str | None = None,
    ) -> TaskComment:
        self._require(project, task_id)
        if not (body or "").strip():
            raise ValueError("Comment body cannot be empty")
        # Validate the kind: a rule or decision pinned to a task must be
        # distinguishable from chatter, which only works if the vocabulary holds.
        kind_value = TaskCommentKind(kind).value

        comment = self._task_repo.add_comment(
            project, str(uuid.uuid4()), task_id, body.strip(), kind_value, author,
        )
        self._touch_lease(project, task_id)
        self._record(project, task_id, "task_comment", {"kind": kind_value})
        self._enqueue(project, task_id, "comment", {"body": body, "kind": kind_value})
        return comment

    # ---------- time tracking ----------

    def start(
        self, project: str, task_id: str, session_id: str | None = None,
    ) -> TaskDetail:
        """Clock on. Moves the task to in_progress, reopening it if it was closed.

        Idempotent: a task that is already running keeps its existing entry
        rather than opening a second, overlapping one.

        With a `session_id`, starting IS claiming: the session that clocks on
        holds the task, so its end hands the task back and stops the clock.
        Never steals - a task held by another session on a live lease stays
        theirs, and this session's clock still runs against it.

        The state change is mirrored like any other. It was not, once: the board
        showed To Do for every task an agent was actively working, until done.
        """
        task = self._require(project, task_id)

        running = self._task_repo.running_entry(project, task_id)
        if running is None:
            self._task_repo.start_entry(project, str(uuid.uuid4()), task_id, session_id)

        if session_id:
            with contextlib.suppress(Exception):
                self._session_repo.touch(project, session_id)
            if task.claimed_by != session_id:
                self._task_repo.claim(project, task_id, session_id, CLAIM_LEASE_MINUTES)

        state_changed = task.state != TaskState.IN_PROGRESS
        if state_changed:
            fields: dict = {"state": TaskState.IN_PROGRESS.value}
            if task.state in _CLOSED_STATES:
                fields["done_at"] = None
            self._task_repo.update(project, task_id, fields)

        self._touch_lease(project, task_id)
        self._record(
            project, task_id, "task_start",
            {"state_from": task.state.value, "resumed": running is not None,
             "session_id": session_id},
        )
        if state_changed:
            self._enqueue(project, task_id, "state", {
                "state": TaskState.IN_PROGRESS.value,
            })
        return self.detail(project, task_id)

    def stop(self, project: str, task_id: str) -> TaskDetail:
        """Clock off. The state is left alone: stopping the timer says nothing
        about whether the work is finished, paused, or blocked - the caller sets
        that explicitly."""
        self._require(project, task_id)
        closed = self._stop_running(project, task_id)
        if closed:
            self._touch_lease(project, task_id)
            self._record(project, task_id, "task_stop",
                         {"entries": [e.id for e in closed]})
            # Inside the branch: stopping a clock that was never running closes
            # nothing, so there is no stretch to send. Only a CLOSED stretch is
            # worth sending - an open one has no duration and would have to be
            # corrected remotely later.
            self._enqueue(project, task_id, "time", {"entry_id": closed[0].id})
        return self.detail(project, task_id)

    def _reconstruct_time(
        self, project: str, task: Task, session_id: str | None,
    ) -> dict | None:
        """Recover the stretch for a task being closed with NO time entry at all.

        Measured on 2026-09-05: 29 of 74 done tasks (39%) had no time entry,
        because closing a task never objected to closing it at zero minutes.
        The clock is now started by every path that enters in_progress, so this
        covers what that cannot - a task closed straight out of todo, and rows
        that predate the fix.

        Two sources, in order of how much they can be trusted:

        1. STATE HISTORY. The task's move into in_progress is in the provenance
           log with a timestamp; the stretch between that and now is the
           interval the card demonstrably sat in In Progress.
        2. AN ESTIMATE, for a task that was never in_progress (measured
           2026-09-15: every local task with no time was closed straight from
           todo). See `_estimate_never_started`.

        Never for an inbound apply: a card closed on the board is not work done
        here, and a stretch recorded now would mirror straight back as time
        nobody worked. Its time is the board's to bring in.
        """
        if _MIRROR_SUPPRESSED.get():
            return None
        if self._task_repo.entries_for(project, task.id):
            return None
        began = self._entered_in_progress_at(project, task.id)
        if began is None:
            return self._estimate_never_started(project, task, session_id)
        return self._record_state_history(project, task.id, began)

    def _entered_in_progress_at(self, project: str, task_id: str) -> datetime | None:
        """When the task last moved into in_progress, from provenance; or None."""
        began: datetime | None = None
        try:
            for entry in self._provenance_repo.for_memory(project, task_id):
                details = entry.details or {}
                if entry.operation == "task_start" or (
                    details.get("state_to") == TaskState.IN_PROGRESS.value
                ):
                    began = entry.created_at
        except Exception:  # noqa: BLE001 - bookkeeping must never fail a close
            began = None
        return began

    def _record_state_history(self, project: str, task_id: str, began: datetime) -> dict:
        """Capped: a card left in In Progress overnight would otherwise claim the
        whole night. A capped entry says so, so the number is never silently
        wrong."""
        ended = datetime.now(began.tzinfo) if began.tzinfo else datetime.now()
        minutes = max(int((ended - began).total_seconds() // 60), 0)
        capped = minutes > _MAX_RECONSTRUCTED_MINUTES
        if capped:
            minutes = _MAX_RECONSTRUCTED_MINUTES
            began = ended - timedelta(minutes=minutes)
        if minutes <= 0:
            return {"recorded": False, "reason": "closed in under a minute"}

        self._task_repo.add_manual_entry(
            project, str(uuid.uuid4()), task_id, began, ended,
        )
        return {
            "recorded": True, "minutes": minutes, "from": "state-history",
            "capped": capped,
            "note": (
                "no clock was running, so this stretch was recovered from when "
                "the task entered in_progress and marked manual"
                + (f"; capped at {_MAX_RECONSTRUCTED_MINUTES} minutes" if capped else "")
            ),
        }

    def _estimate_never_started(
        self, project: str, task: Task, session_id: str | None,
    ) -> dict:
        """An ESTIMATE for a task closed without ever being started.

        Approved by the user on 2026-09-15 over refusing the close: start-then-
        done records under a minute, so refusing enforces the habit and recovers
        nothing. The stretch runs from the LATEST defensible start to now:

        - when the task was claimed;
        - its first comment that is not the plan's copy of the request;
        - when the closing session last finished a stretch on, or closed,
          another task - so tasks closed one after another split the time
          instead of each claiming the same stretch;
        - when the closing session started;

        never earlier than the task's creation, capped, marked manual, and
        credited to the closing session so its next estimate starts after it.
        The latest rather than the earliest: an estimate that errs short is
        wrong in the direction nobody is billed for.

        Nothing is recorded while the closing session has a clock running on
        another task: that clock already holds this stretch, and a second entry
        would count it twice - in a parent's roll-up, twice over.
        """
        evidence = self._task_repo.close_evidence(
            project, task.id, session_id, _CLOSED_STATE_VALUES, PLAN_REQUEST_COMMENT_PREFIX,
        )
        if evidence.session_running_task_id is not None:
            running = self._task_repo.get(project, evidence.session_running_task_id)
            return {
                "recorded": False,
                "never_started": True,
                "running_task_id": evidence.session_running_task_id,
                "running_task_title": running.title if running else None,
                "reason": (
                    "closed without ever being started, while this session's clock "
                    f"was running on task {evidence.session_running_task_id} - the "
                    "time is on that task, so nothing was estimated here"
                ),
            }

        candidates = tuple(
            (moment, source)
            for moment, source in (
                (task.claimed_at, EstimateEvidence.CLAIM),
                (evidence.first_work_comment_at, EstimateEvidence.FIRST_COMMENT),
                (evidence.session_last_stop_at, EstimateEvidence.PREVIOUS_CLOSE),
                (evidence.session_last_close_at, EstimateEvidence.PREVIOUS_CLOSE),
                (evidence.session_started_at, EstimateEvidence.SESSION_START),
            )
            if moment is not None
        )
        if not candidates:
            return {
                "recorded": False,
                "never_started": True,
                "reason": (
                    "closed with no time tracked: this task was never in "
                    "in_progress, and there is no claim, comment or session to "
                    "estimate a stretch from. Use memory_task_start before working "
                    "a task, or set estimated_minutes if the work happened elsewhere."
                ),
            }

        began, source = max(candidates, key=lambda candidate: candidate[0])
        if task.created_at is not None and began < task.created_at:
            began, source = task.created_at, EstimateEvidence.TASK_CREATED
        return self._record_estimate(project, task.id, session_id, began, evidence.now, source)

    def _record_estimate(
        self,
        project: str,
        task_id: str,
        session_id: str | None,
        began: datetime,
        ended: datetime,
        source: EstimateEvidence,
    ) -> dict:
        minutes = max(int((ended - began).total_seconds() // 60), 0)
        capped = minutes > _MAX_RECONSTRUCTED_MINUTES
        if capped:
            minutes = _MAX_RECONSTRUCTED_MINUTES
            began = ended - timedelta(minutes=minutes)
        if minutes <= 0:
            return {
                "recorded": False,
                "never_started": True,
                "from": source.value,
                "reason": (
                    f"closed without ever being started, under a minute after the "
                    f"latest evidence of work ({source.value})"
                ),
            }

        self._task_repo.add_manual_entry(
            project, str(uuid.uuid4()), task_id, began, ended, session_id=session_id,
        )
        capped_note = f"; capped at {_MAX_RECONSTRUCTED_MINUTES} minutes" if capped else ""
        return {
            "recorded": True,
            "never_started": True,
            "estimated": True,
            "minutes": minutes,
            "from": source.value,
            "capped": capped,
            "note": (
                "ESTIMATE: this task was never started, so no clock ran. The stretch "
                f"runs from the latest evidence of work ({source.value}) to the close "
                f"and is marked manual{capped_note}"
            ),
        }

    @staticmethod
    def _with_time_note(detail: TaskDetail, recovered: dict | None) -> TaskDetail:
        """Attach the close-time bookkeeping to what the caller gets back."""
        if recovered is not None:
            detail.time_note = recovered
        return detail

    def close_time_note(self, project: str, task_id: str) -> dict | None:
        """The time note the task's latest close recorded, or None.

        For a caller that closed through `update_routed`, whose return has no
        room for it. Read back from provenance, where the close wrote it, so it
        says exactly what was decided rather than a guess from the entries.
        """
        self._require(project, task_id)
        note: dict | None = None
        for entry in self._provenance_repo.for_memory(project, task_id):
            if _is_close(entry.operation, entry.details or {}):
                note = (entry.details or {}).get("time_recovered")
        return note

    def _fold_staging(self, project: str, task_id: str) -> None:
        """Fold the task's working notes into it before it closes.

        Runs BEFORE the state is written: a fold that fails leaves the task
        open with its notes intact, instead of done with its notes stranded.
        """
        if self._staging_fold is None:
            return
        self._staging_fold(
            project, task_id,
            lambda body: self.comment(
                project, task_id, body, kind=TaskCommentKind.NOTE.value,
            ),
        )

    def _stop_running(self, project: str, task_id: str) -> list[TaskTimeEntry]:
        """Close EVERY open entry, so a task can never be left clocking.

        All of them, not the newest: two starts racing past each other opened
        two, and closing one left the other counting for good.
        """
        return self._task_repo.stop_all_entries(project, task_id)

    # ---------- close ----------

    def done(
        self, project: str, task_id: str, note: str | None = None,
        session_id: str | None = None,
    ) -> TaskDetail:
        """Close a task. `session_id` is the memory session closing it - what an
        estimate for a never-started task is split by."""
        task = self._require(project, task_id)
        if task.state != TaskState.DONE:
            self._fold_staging(project, task_id)
        closed = self._stop_running(project, task_id)
        # Closing a task that was never clocked used to succeed in silence, and
        # the card went to Done reading zero minutes. Recover or estimate the
        # stretch, and say either way on the response. Re-closing a closed task
        # is not a close and estimates nothing.
        is_closing = not closed and task.state not in _CLOSED_STATES
        recovered = self._reconstruct_time(project, task, session_id) if is_closing else None
        self._task_repo.mark_done(project, task_id, TaskState.DONE.value)
        # A finished task is nobody's work any more: drop the claim rather than
        # letting it sit held until the lease runs out.
        self._task_repo.release(project, task_id, None)
        self._record(
            project, task_id, "task_done",
            {"state_from": task.state.value, "note": bool(note),
             "clock_stopped": bool(closed), "time_recovered": recovered,
             "session_id": session_id},
        )
        self._enqueue(project, task_id, "state", {"state": TaskState.DONE.value})
        if note and note.strip():
            # Through comment(), so the note reaches the board like any other
            # comment. Written straight to the table, it sat unmirrored until
            # some later comment on the same task happened to flush it.
            self.comment(project, task_id, note, kind=TaskCommentKind.NOTE.value)
        # done() stops the clock too, so the stretch it just closed needs sending.
        self._enqueue(project, task_id, "time", {})
        return self._with_time_note(self.detail(project, task_id), recovered)

    def descendant_ids(self, project: str, task_id: str) -> tuple[str, ...]:
        """Every sub-task below a task, archived ones included."""
        return self._task_repo.descendant_ids(project, task_id)

    def convert_to_task(self, project: str, task_id: str) -> Task:
        """Promote a sub-task to a task of its own.

        It leaves its parent's progress bar and joins the top-level list, so it
        gets a fresh append position rather than keeping the one it held among
        its siblings.
        """
        task = self._require(project, task_id)
        if task.parent_id is None:
            return task
        position = self._task_repo.next_position(project, None)
        self._task_repo.set_parent(project, task_id, None)
        promoted = self._task_repo.update(project, task_id, {"position": position})
        self._record(
            project, task_id, "task_convert", {"was_child_of": task.parent_id},
        )
        self._enqueue(project, task_id, "parent", {"parent_id": None})
        return promoted

    def delete(self, project: str, task_id: str) -> dict:
        """Delete a task permanently, with its comments and time entries.

        Archiving is the reversible option and stays the default in the UI; this
        exists for the mistyped task nobody wants to see again. Provenance is
        written BEFORE the delete so the audit trail outlives the row.
        """
        task = self._require(project, task_id)
        self._record(
            project, task_id, "task_delete",
            {"title": task.title, "state": task.state.value},
        )
        # Where the card lives, read BEFORE the delete takes the mapping with
        # it: the card must not stay on the board as a live task nobody has
        # locally. The flusher deletes it where the platform can, and closes
        # and archives it where it cannot.
        remotes = self._outbox.remote_ids_for(project, task_id) if self._outbox else {}
        # ALL children, archived ones too: hard_delete promotes every one, and
        # an archived child's card would otherwise go down with the parent's.
        child_ids = self._task_repo.child_ids(project, task_id)
        child_remotes = (
            self._outbox.remote_ids_by_link(project, child_ids) if self._outbox else {}
        )
        self._task_repo.hard_delete(project, task_id)
        # hard_delete promoted the children locally; the board must see the same.
        # Queued BEFORE the delete, and the order is load-bearing: a platform
        # delete takes the card's whole sub-task tree with it, so a promote that
        # reached the board after the remove would have nothing left to promote.
        for child_id in child_ids:
            self._enqueue(project, child_id, "parent", {"parent_id": None})
        if remotes:
            # After hard_delete, which clears the task's own outbox rows. The
            # children's cards ride along so the flusher can promote them again
            # right before the remove - the guard for a promote row that was
            # given up on or could not be routed.
            self._enqueue(project, task_id, "delete", {
                "remote": {str(link_id): rid for link_id, rid in remotes.items()},
                "children": {
                    str(link_id): list(ids) for link_id, ids in child_remotes.items()
                },
                "title": task.title,
            })
        return {"status": "ok", "deleted": task_id, "title": task.title}

    def unarchive(self, project: str, task_id: str) -> Task:
        """Put an archived task back in the list, and on the board."""
        self._require(project, task_id)
        task = self._task_repo.unarchive(project, task_id)
        self._record(project, task_id, "task_unarchive", {"title": task.title})
        self._enqueue(project, task_id, "archive", {"archived": False})
        return task

    def bulk(
        self, project: str, task_ids: Sequence[str], action: str, *,
        state: str | None = None, target: str | None = None, confirm: bool = False,
        session_id: str | None = None,
    ) -> dict:
        """One action over many tasks, LOCAL first; the board follows through
        the outbox like any single change (which batches archives).

        Without `confirm` nothing is written: each id is checked and the answer
        says what WOULD change. With it each id goes through the same method
        its single-task tool uses - archive, unarchive, update, delete - so
        clocks, claims, provenance and mirroring behave exactly as they do one
        at a time. Per id: one that fails lands in `failed` with the reason and
        the rest still go; nothing already applied is undone.
        """
        bulk_action = self._bulk_action(action)
        ids = tuple(dict.fromkeys(task_ids))
        if not ids:
            raise ValidationError("task_ids must name at least one task")
        if len(ids) > BULK_MAX_IDS:
            raise ValidationError(
                f"at most {BULK_MAX_IDS} task ids per bulk call, got {len(ids)}"
            )
        wanted_state = self._bulk_state(bulk_action, state)
        if bulk_action is BulkAction.MOVE and not (target or "").strip():
            raise ValidationError("action 'move' needs target= (the board to move to)")

        if not confirm:
            return self._preview_bulk(project, ids, bulk_action, wanted_state, target)

        succeeded: list[str] = []
        failed: dict[str, str] = {}
        for task_id in ids:
            try:
                self._apply_bulk(
                    project, task_id, bulk_action, wanted_state, target, session_id,
                )
            except MemoryMCPError as e:
                failed[task_id] = str(e)
                continue
            succeeded.append(task_id)
        return {
            "status": "ok", "action": bulk_action.value, "dry_run": False,
            "succeeded": succeeded, "failed": failed,
        }

    @staticmethod
    def _bulk_action(action: str) -> BulkAction:
        try:
            return BulkAction(action)
        except ValueError:
            allowed = ", ".join(a.value for a in BulkAction)
            raise ValidationError(f"unknown action {action!r}; one of: {allowed}") from None

    @staticmethod
    def _bulk_state(action: BulkAction, state: str | None) -> TaskState | None:
        if action is not BulkAction.SET_STATE:
            return None
        try:
            return TaskState(state or "")
        except ValueError:
            allowed = ", ".join(s.value for s in TaskState)
            raise ValidationError(
                f"action 'set_state' needs state= one of: {allowed}"
            ) from None

    def _apply_bulk(
        self, project: str, task_id: str, action: BulkAction, state: TaskState | None,
        target: str | None, session_id: str | None,
    ) -> None:
        match action:
            case BulkAction.ARCHIVE:
                self.archive(project, task_id)
            case BulkAction.UNARCHIVE:
                self.unarchive(project, task_id)
            case BulkAction.SET_STATE:
                request = UpdateTaskRequest(project=project, task_id=task_id, state=state)
                self.update_routed(request, session_id)
            case BulkAction.MOVE:
                request = UpdateTaskRequest(project=project, task_id=task_id, target=target)
                self.update_routed(request, session_id)
            case BulkAction.DELETE:
                self.delete(project, task_id)
            case _:
                raise ValidationError(f"unhandled bulk action {action!r}")

    def _preview_bulk(
        self, project: str, ids: Sequence[str], action: BulkAction,
        state: TaskState | None, target: str | None,
    ) -> dict:
        """What a confirmed run would do, writing nothing.

        A move is resolved the way the real one is - including the refusal of
        a mirrored task the board cannot carry - so a preview that says "would
        move" is not contradicted by the confirmed run for that reason.
        """
        changes: list[dict] = []
        failed: dict[str, str] = {}
        for task_id in ids:
            try:
                task = self._require(project, task_id)
                change = self._preview_one(project, task, action, state, target)
            except MemoryMCPError as e:
                failed[task_id] = str(e)
                continue
            changes.append(change)
        return {
            "status": "ok", "action": action.value, "dry_run": True,
            "would_change": [c for c in changes if c["changes"]],
            "unchanged": [c["id"] for c in changes if not c["changes"]],
            "failed": failed,
            "confirm": "nothing was written - call again with confirm=True to apply",
        }

    def _preview_one(
        self, project: str, task: Task, action: BulkAction, state: TaskState | None,
        target: str | None,
    ) -> dict:
        entry: dict = {"id": task.id, "title": task.title}
        match action:
            case BulkAction.ARCHIVE:
                entry["changes"] = task.archived_at is None
            case BulkAction.UNARCHIVE:
                entry["changes"] = task.archived_at is not None
            case BulkAction.SET_STATE:
                entry["changes"] = task.state != state
                entry["from"], entry["to"] = task.state.value, state.value if state else None
            case BulkAction.MOVE:
                request = UpdateTaskRequest(project=project, task_id=task.id, target=target)
                reroute = self._reroute(request, task)
                entry["changes"] = reroute.changes_link
                entry["from"], entry["to"] = task.link_id, reroute.link_id
                entry["board_move"] = reroute.moves_card_from is not None
            case BulkAction.DELETE:
                entry["changes"] = True
                entry["sub_tasks_promoted"] = len(self._task_repo.child_ids(project, task.id))
            case _:
                raise ValidationError(f"unhandled bulk action {action!r}")
        return entry

    def archive(self, project: str, task_id: str) -> Task:
        """Take a task out of the list. Never deleted, matching the memory
        store's soft delete, so an archived requirement can still be found."""
        self._require(project, task_id)
        closed = self._stop_running(project, task_id)
        self._task_repo.release(project, task_id, None)
        task = self._task_repo.archive(project, task_id)
        self._record(project, task_id, "task_archive",
                     {"title": task.title, "clock_stopped": bool(closed)})
        # The stretch just closed goes first: archive is terminal, so nothing
        # later would re-queue the minutes it left behind.
        if closed:
            self._enqueue(project, task_id, "time", {})
        # The board keeps showing it otherwise: archived tasks are hidden from
        # the local list, so the two sides would diverge where nobody looks.
        self._enqueue(project, task_id, "archive", {"archived": True})
        return task
