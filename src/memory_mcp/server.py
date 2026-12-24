"""FastMCP server - thin tool layer over the service container.

Core tools are registered with @mcp.tool() and listed to every client; the
rest use @extended_tool() and are reached through memory_more (see
memory_mcp.tool_tiers for why and how).

Each tool is a minimal wrapper:
1. Resolve the project (explicit > active > CWD-detected)
2. Build a request model from inputs
3. Call the service method
4. Return a dict response (or error)
"""

import logging
import sys

from fastmcp import FastMCP

from memory_mcp.config import settings
from memory_mcp.container import container
from memory_mcp.db.connection import is_fatal
from memory_mcp.enforcement import never_started_warning, rules_digest
from memory_mcp.services.adaptation import adaptation_brief
from memory_mcp.tool_tiers import extended, extended_tool, register_more
from memory_mcp.tools.kalagh import register_all as register_kalagh_tools
from memory_mcp.exceptions import MemoryMCPError, MemoryNotFoundError
from memory_mcp.utils.decomposition import decomposition_hint, format_hint
from memory_mcp.models import (
    CreateTaskRequest, MemoryCategory, STAGING_DURABLE_KEY, STAGING_TASK_KEY,
    StoreMemoryRequest, UpdateMemoryRequest,
    SearchRequest, MemoryFilter, Pagination, RULE_CATEGORIES, TaskFilter,
    TaskSource, TaskState, UpdateTaskRequest, rule_category,
)

# Load persisted state at startup
container.model_service.load_persisted()

SERVER_INSTRUCTIONS = """\
This server gives Claude persistent, per-project memory: decisions, rules,
architecture notes, sprint goals, and session summaries.

ALWAYS, at the very start of a conversation that involves a project:
  1. Call memory_session_start(cwd="<your working directory>") - the project is
   read from that folder's committed .agent-memory/manifest.json, and the
   asoode board it is bound to comes back in the brief. NEVER ask the user
   for the project slug; pass project="<slug>" only when you already know it.
     memory_session_start). This loads the project's mandatory rules, forbidden
     rules, last session summary, sprint goals, and recent decisions.
  2. Treat the returned mandatory_rules and forbidden_rules as BINDING for the
     whole conversation. If a request conflicts with a rule, say so rather than
     silently violating it.

TOOLS NOT IN YOUR LIST: only the routine tools are listed, to keep every
request small. The rest - asoode binding and sync, digests, templates, rule
approval and import, the attachment inbox, task archive/delete/bulk/release,
project admin, the embedding model, redate, version - are called through
memory_more: memory_more(query="...") finds a tool and returns its schema,
memory_more(tool="memory_asoode_status", arguments={"project": "<slug>"}) runs
it with the same arguments, result and errors as a direct call. Below, "(via
memory_more)" marks such a tool.

DURING the conversation:
  - When a decision, architecture choice, or important context is established,
    store it with memory_store (categories: decision, architecture, devops,
    feedback, sprint, reference, developer_docs, project_plan).
  - When the user sets a rule ("always X", "never Y"), use memory_add_rule with
    rule_type 'mandatory' or 'forbidden'. Edit rules with memory_update_rule and
    remove them with memory_delete_rule (via memory_more).
  - Before significant work, if rules may have drifted out of context, call
    memory_get_rules to reload them. Many tool responses also include an
    "active_rules" reminder - keep honoring it.
  - Use memory_search to recall prior context before answering questions about
    past decisions.
  - WORKING STATE goes to staging, never to files. Progress, plans,
    intermediate findings and what is left belong in
    memory_stage(title, content, task_id=<the task you are on>, project=...),
    not in a new progress/plan/notes .md file and never in CLAUDE.md. A note
    tied to a task lives until memory_task_done, which folds its durable notes
    into the task as one comment and removes them; stage durable=False for
    scratch that should simply vanish. With no task a note expires after 7
    days. memory_staging_list(task_id) reads them back, memory_update edits
    one. Staging is left out of memory_search and memory_list unless you pass
    include_staging=True. Anything that outlives the task still goes to
    memory_store as a decision or architecture memory.

TASKS are a separate thing from memories: a list of requirements the user has
parked. memory_session_start returns them as `queued_tasks`.
  - They are QUEUED, NOT INSTRUCTIONS. Surface what is waiting at the start of a
    session, then leave it alone. Do not start a task because it is in the list -
    the user decides what gets picked up and when.
  - When the user asks for one: memory_task_start, then memory_task_done.
    STOP THE CLOCK WHEN YOU STOP WORKING, every time: memory_task_done finishes
    it, memory_task_update(state='paused'|'blocked'|...) stops the clock and
    says why, memory_task_stop stops it and leaves the state alone. A task left
    in_progress with a running clock at the end of a session is a bug in how
    you worked, not in the task.
  - "Add a task to do X" means memory_task_add(title="X") and nothing else -
    keep doing what you were doing. Recording a requirement is precisely how the
    user avoids interrupting the work in progress.
  - THE OTHER CASE: when you START work the user asked for, create a task for it
    and memory_task_start it immediately. "Tasks are parked requirements" is
    about not STARTING someone else's queued work - it is not a reason to leave
    your own in-flight work unrecorded. Work that lives only in the conversation
    is gone when the session ends, and on a linked project it never reaches the
    board. Comment as you go; memory_task_done when finished.
    EXCEPTION: running memory_redate is never recorded - no task, no memory.
  - Out-of-scope work you noticed goes in with memory_task_add(source='claude').
  - Several sessions may share a project, so a task is taken by claiming it:
    memory_task_claim_next(session_id) ONLY when you have finished what you were
    doing. A busy session must not claim. memory_session_end releases claims
    and stops every clock this session started - so call it, always.

WHEN A REQUEST HAS SEVERAL DELIVERABLES, record it before working it. Call
memory_task_plan(request, tasks) with the user's wording verbatim and one task
per SEPARABLE deliverable - something that could be committed or reviewed on its
own. "Add the endpoint, wire the UI and write the docs" is three tasks; then work
them top-down. The point is that the queue, not the transcript, holds what was
asked: if the session ends after the first one, the rest are still there.
  - Do NOT decompose a question, a lookup, an explanation, or a single change
    described in several clauses. That is one job - just do it, or use
    memory_task_add. Over-decomposition buries a board in rows nobody would plan
    around, which is worse than not decomposing at all.
  - Decompose by deliverable, never by step. Steps hang off a deliverable with
    parent_index.
  - Every task needs a description stating the requirement in full. The tool
    rejects one without it.

ASOODE is the task manager this server bridges to. A project can be BOUND to an
asoode work package (a board), and the binding changes what the task list means.
  - memory_asoode_status (via memory_more, as every memory_asoode_* tool is)
    shows which asoode and whether a PAT is stored. The PAT
    is machine-wide: stored once, shared by every project, never per project and
    never asked for twice. If none is stored, tell the user to run
    `memory-mcp asoode set-pat` - do NOT accept a token in chat, because a PAT
    pasted into a message stays in the transcript.
  - memory_asoode_link creates or finds the asoode project + board for this
    project; pass asoode_project_id to put the board inside a project that
    already exists. memory_asoode_push mirrors the local task list onto it. Both
    are idempotent, so re-running pushes changes rather than duplicating.
  - `memory-mcp asoode open <slug>` opens that board in a browser already signed
    in, via asoode's /auth/token deep link.
  - SYNC CAN BE PAUSED per project when the user asks to work locally for a
    while: memory_asoode_pause(project, until?, reason?). While paused nothing
    is sent to or read from the board; every local change waits in the queue,
    and task tools work as usual. memory_asoode_resume(project) lifts it and
    sends the whole queue in one catch-up, reporting what went and what is
    left. Pause or resume only when the user asks; a passed `until` is a cue to
    ask them, never to resume on your own. memory_asoode_status(project) shows
    the pause and the queue.
  - WHEN A PROJECT IS BOUND, ITS BOARD IS THE WORK QUEUE. memory_session_start
    returns an `asoode` block and a brief saying to work it: take the
    highest-priority actionable task, memory_task_start it, mirror the state to
    asoode, comment as you go, memory_task_done it, then take the next. Every
    local change - state, fields, comments, attachments, time - mirrors to the
    board on its own; there is nothing extra to call. This deliberately inverts
    the "queued tasks are not instructions" rule above, which still governs
    every UNBOUND project. Do not auto-start tasks in state
    blocked/blocker/paused/cancelled, and stop to ask when the work needs a
    decision only the user can make - and when you stop for that, stop the
    clock too (memory_task_update state='blocked').
  - A task must carry enough detail to be implemented without the conversation:
    give memory_task_add a description stating the requirement, the constraint
    and the files involved, and comment on the task as you learn things. A bare
    title loses exactly what the list exists to preserve.

AT THE END of the conversation, call memory_session_end(session_id, summary,
project="<slug>") so the next session has continuity. ALWAYS pass
session_id=<the id memory_session_start returned> to memory_task_start,
memory_task_claim_next, memory_task_done and memory_session_end - clocks and
claims are attributed to it.

There is NO active project: every project-scoped call names its project
explicitly. A call that omits it fails with a message saying what to pass -
nothing is ever silently written to "whatever was last used".
"""

mcp = FastMCP("memory-mcp", instructions=SERVER_INSTRUCTIONS)
register_more(mcp)
# Sending to, finding and reading a chat by name is what Kalagh is used for
# almost every time, so those are core; the generic API surface is rare and sits
# in the extended tier, reached through memory_more. None of it exists in
# server mode (see register_all).
register_kalagh_tools(mcp, extended)

# Server mode: require a valid bearer token on every MCP call. FastMCP wraps the
# /mcp endpoint in auth middleware when `mcp.auth` is set. In local mode (the
# default) this stays None and /mcp is mounted exactly as before - no auth.
if settings.server_mode:
    from memory_mcp.auth import RegistryTokenVerifier

    mcp.auth = RegistryTokenVerifier(
        base_url=f"http://{settings.daemon_hostname}:{settings.daemon_port}"
    )


# ---------- Helpers ----------


def _resolve(project: str | None) -> str:
    """Resolve project slug: EXPLICIT or nothing. Raises if absent.

    There is no active project (removed 2026-11-03): a process-global that one
    caller sets and every other caller silently inherits put seven tasks into
    the wrong project on 2026-09-04, and the daemon's own cwd is meaningless
    for MCP callers (it runs under launchd). A call that does not name its
    project is an error that says what to pass - never a silent fallback.
    """
    if not project or not project.strip():
        raise ValueError(
            "No project specified. Pass project=<slug> explicitly "
            "(memory_more(tool='memory_list_projects') lists them); every "
            "project-scoped call names its project."
        )
    return project.strip()



def _require_session(session_id: str | None) -> str:
    """The memory session id, EXPLICIT - there is no reliable fallback.

    The transport runs stateless (a daemon restart must not drop a harness
    session), so a request carries no trace of the one that called
    memory_session_start. A clock whose session is unknown could never be
    stopped by that session's end, so an absent id is a teaching error, not a
    silent session-less entry.
    """
    if not session_id or not session_id.strip():
        raise ValueError(
            "Pass session_id=<the id memory_session_start returned> - clocks "
            "and claims are attributed to it, and session_end stops exactly "
            "those clocks."
        )
    return session_id.strip()


def _optional_session(session_id: str | None) -> str | None:
    """The memory session id when one was passed, for a call that does not need it."""
    if not session_id or not session_id.strip():
        return None
    return session_id.strip()


def _resolve_session_project(
    project: str | None, cwd: str | None,
) -> str:
    """The session's project: explicit slug, or the caller's working directory.

    The manifest in <cwd>/.agent-memory/ carries the project's stable uid, so
    an agent that only knows where it is standing still names its project -
    that is the whole point of committing the manifest. No active project
    exists to fall back on, and neither option being present is a teaching
    error, never a guess.
    """
    if project and project.strip():
        return project.strip()
    if cwd and cwd.strip():
        from memory_mcp.context import detect_project_strictly

        slug = detect_project_strictly(cwd.strip())
        if slug:
            return slug
        raise ValueError(
            f"No memory project found at {cwd.strip()!r}: no "
            ".agent-memory/manifest.json matching a registered project, no "
            "registered portable database, and no project bound to this folder "
            "or a parent of it. Pass project=<slug> instead."
        )
    raise ValueError(
        "No project specified. Pass cwd=<your working directory> (the project "
        "is read from its .agent-memory/manifest.json) or project=<slug>."
    )


def _remote(slug: str):
    """Return a RemoteBackend when this project is bound to a remote server, else
    None. When set, the tool must serve the project from the org server so its
    data never touches local storage (the gateway)."""
    try:
        proj = container.project_repo.get(slug)
    except Exception:  # noqa: BLE001
        return None
    if proj and proj.backend == "remote" and proj.remote_url:
        from memory_mcp.remote_backend import for_project

        return for_project(proj)
    return None


# States that finish a task. A close is where time either got recorded or was
# lost for good, so it is the one transition worth reporting the clock on.
_CLOSED_TASK_STATES = {
    TaskState.DONE, TaskState.CANCELLED, TaskState.DUPLICATE,
}


def _with_mirror(answer: dict, slug: str) -> dict:
    """Add the board's queue state to a task tool's answer, when there is one."""
    report = _mirror_report(slug)
    if report is not None:
        answer["mirror"] = report
    return answer


def _mirror_report(slug: str) -> dict | None:
    """Whether the board is actually up to date with the local store.

    The mirror is fire-and-forget by design - `_enqueue` hands it to a thread
    and swallows exceptions, which keeps a task write fast and keeps an
    unreachable asoode from failing a local edit. The cost was that NOTHING
    ever told the caller the board write had not landed.

    This reports the queue rather than blocking on it: `pending: 0` means the
    outbox drained, anything else means the board is behind and
    memory_asoode_push is the remedy. Returns None for an unlinked project -
    no ceremony where there is no board.
    """
    try:
        from memory_mcp.db.registry import get_project_links

        outbox = container.outbox_repo
        if outbox is None or not get_project_links(slug):
            return None
        report: dict = {"pending": outbox.depth(slug)}
        if container.task_bridge.is_paused(slug):
            # Says why `pending` is climbing; the brief carries the rest.
            report["paused"] = True
        failure = outbox.last_failure(slug)
        if failure:
            report["last_error"] = failure
        # A queue the flusher cannot read never records a failure of its own -
        # every row keeps attempts = 0 - so say so here, where every task call
        # shows it, instead of letting `pending` climb in silence.
        if report["pending"] and outbox.unreadable(slug):
            report["stalled"] = (
                "the outbox holds rows the flusher cannot read; nothing is being "
                "mirrored (see the daemon log)"
            )
        return report
    except Exception:  # noqa: BLE001 - a report must never fail the write
        return None


def _close_time_report(slug: str, task_id: str) -> dict:
    """What the clock ended up holding for a task that just closed.

    Reported because the alternative is silence: a task closed with no clock
    running went to Done reading zero minutes and said nothing about it, which
    is how 39% of done tasks ended up with no time at all (measured 2026-09-05).
    """
    try:
        detail = container.task_service.detail(slug, task_id)
        time_note = container.task_service.close_time_note(slug, task_id)
    except Exception:  # noqa: BLE001 - a report must never fail the close
        return {}
    report: dict = {"minutes_spent": detail.minutes_spent}
    if time_note is not None:
        report["time_note"] = time_note
    if detail.time_entries and detail.time_entries[-1].manual:
        report["recovered"] = (time_note or {}).get("note") or (
            "no clock was running; this stretch was recovered and marked manual"
        )
    elif not detail.minutes_spent:
        report["warning"] = (
            "closed with NO time tracked. Call memory_task_start before working "
            "a task so the stretch is clocked and mirrored to the board."
        )
    return report


def _lead_with_clock_warning(answer: dict, title: str, time_note: dict | None) -> dict:
    """Put `clock_warning` FIRST in a close reply when the task was never started.

    First and top-level on purpose: the same reason nested in `time_note` was
    read past on 2026-09-11 while four more tasks were closed the same way.
    """
    warning = never_started_warning(title, time_note)
    if warning is None:
        return answer
    return {"clock_warning": warning, **answer}


# Tools a fatal database error may re-run. Only what is safe to run twice: reads,
# and memory_task_plan (one transaction, rolled back whole, and deduplicated).
# A body of several autocommitted writes - memory_task_comment is add_comment,
# then _record, then _enqueue - may have committed half of itself before the
# failure, and running it again would write that half twice.
_RETRY_ON_FATAL = frozenset({
    "memory_task_plan",
    "memory_asoode_links", "memory_asoode_status", "memory_task_attachments",
    "memory_version", "memory_list_projects", "memory_project_info",
    "memory_search", "memory_recall", "memory_list", "memory_provenance",
    "memory_get_rules", "memory_list_templates", "memory_pending_list",
    "memory_digest_list", "memory_digest_get", "memory_task_list",
    "memory_task_get", "memory_model_info",
})

_REPAIRED = (
    " - the database was invalidated and has been reopened and repaired; "
    "nothing of this call is known to have been kept, check before retrying it"
)


def _safe(fn, _retried: bool = False, _tool: str | None = None):
    """Wrap a tool body with uniform error handling.

    A fatal DuckDB error (the database was invalidated) has already been healed
    by the connection layer when it reaches here - the file reopened, its stale
    tables rebuilt. A tool in _RETRY_ON_FATAL is then retried ONCE; any other
    gets an error that says the database was repaired, because it may have
    committed part of its work and only the caller can tell.
    """
    # The tool function is the caller: every tool ends `return _safe(_run)`.
    tool = _tool or sys._getframe(1).f_code.co_name
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        if not is_fatal(e):
            return _error(e)
        if _retried or tool not in _RETRY_ON_FATAL:
            answer = _error(e)
            answer["error"] += _REPAIRED
            return answer
        logging.getLogger(__name__).critical(
            "memory-mcp: retrying %s once after a fatal database error: %s", tool, e,
        )
        return _safe(fn, _retried=True, _tool=tool)


def _error(e: Exception) -> dict:
    # Includes RemoteError from the gateway path.
    kind = "ValueError" if isinstance(e, ValueError) and not isinstance(
        e, MemoryMCPError) else type(e).__name__
    return {"error": str(e), "type": kind}


# ---------- Version ----------


@extended_tool()
def memory_asoode_link(
    project: str | None = None,
    project_title: str | None = None,
    board_title: str | None = None,
    asoode_project_id: str | None = None,
    match_paths: list[str] | None = None,
) -> dict:
    """Link this memory project to an asoode board, creating what is missing.

    Finds or creates the asoode project, then creates the work package that
    mirrors this project's task list, and remembers the pairing. Pass
    asoode_project_id to put the board inside a project that already exists
    instead of making a new one.

    Safe to re-run: the work package carries the memory project's stable uid as
    its externalRef, so a second call returns the same board rather than a
    duplicate - which also means this cannot make a SECOND board for the same
    project; create that one on asoode and use memory_asoode_attach. Creating
    anything on the user's asoode account is outward-facing though - ask before
    the first link, and say afterwards what was created.

    `match_paths` binds the board to repo subtrees in the same call (see
    memory_asoode_attach). The board becomes the default only if the project
    has none yet.
    """
    def _run():
        slug = _resolve(project)
        return container.task_bridge.bootstrap(
            slug, project_title=project_title, board_title=board_title,
            reuse_project_id=asoode_project_id, match_paths=match_paths,
        )
    return _safe(_run)


@extended_tool()
def memory_asoode_attach(
    external_ref: str | None = None,
    work_package_id: str | None = None,
    label: str | None = None,
    is_default: bool | None = None,
    provider: str | None = None,
    backfill: bool = False,
    match_paths: list[str] | None = None,
    project: str | None = None,
) -> dict:
    """Link this project to an asoode board that ALREADY EXISTS. Creates nothing.

    Use this, not memory_asoode_link, whenever the boards are already set up -
    which is the normal case for a monorepo where each app has its own work
    package. memory_asoode_link CREATES a board, so running it there adds a
    duplicate beside the real ones.

    Identify the board by `external_ref` (its externalRef, e.g. "asoode-worker")
    or by `work_package_id`. memory_asoode_boards lists what is available.

    One project attaches to MANY boards, and they may be on DIFFERENT platforms:
    `provider` names which (memory_asoode_status lists them), defaulting to
    asoode. `is_default` picks the board a task with no path or target routes
    to; promoting a link demotes the others. OMITTED, the board becomes the
    default only when the project has no default yet - attaching a second board
    never takes the default from the first unless is_default=True says so.

    `match_paths` are the repo-relative subtrees this board owns, e.g.
    ["apps/api", "libs/shared"]. A task created with a `path` under one of them
    lands here; the longest prefix wins across boards. Only plain prefixes: a
    trailing `/**` or `/*` is accepted and dropped, any other glob, an absolute
    path or `..` is refused naming the entry. Omitted on a re-attach, the
    board's existing paths are kept. This is also how an `unlinked` binding
    proposed by the committed manifest is applied (memory_asoode_links).

    The reply says how many existing tasks are NOT on the board yet. They are not
    sent automatically - linking a project with a long history would otherwise
    flood a board someone just made, and there is no bulk undo on the far side.
    Pass backfill=True to mirror them, or say the count and let the user decide.
    """
    def _run():
        slug = _resolve(project)
        return container.task_bridge.attach(
            slug, external_ref=external_ref, work_package_id=work_package_id,
            label=label, is_default=is_default, provider=provider,
            backfill=backfill, match_paths=match_paths,
        )
    return _safe(_run)


@extended_tool()
def memory_asoode_link_update(
    link_id: int,
    match_paths: list[str] | None = None,
    label: str | None = None,
    is_default: bool | None = None,
    project: str | None = None,
) -> dict:
    """Change a linked board's path bindings, label or default flag. No network.

    Only what you pass changes. `match_paths=[]` clears the board's bindings;
    `label=""` clears its label. `is_default=True` makes it the default and
    demotes the others; the current default cannot be demoted with False -
    promote another board instead. Bad `match_paths` entries are refused the way
    memory_asoode_attach refuses them, naming the entry.

    `link_id` comes from memory_asoode_links. This is how a `differs` binding
    proposed by the committed manifest is applied - pass its match_paths. It
    changes where FUTURE tasks route; a task already on a board stays there.
    """
    def _run():
        from memory_mcp.db.registry import _UNSET

        slug = _resolve(project)
        link = container.task_bridge.update_link(
            slug, link_id,
            match_paths=_UNSET if match_paths is None else match_paths,
            label=_UNSET if label is None else label,
            is_default=is_default,
        )
        return {"status": "ok", "link": link}
    return _safe(_run)


@extended_tool()
def memory_asoode_boards(
    asoode_project_id: str | None = None, provider: str | None = None,
) -> dict:
    """List the boards a platform's credential can see, to pick one to attach to.

    Returns each board's id, title, externalRef and owning project. `provider`
    picks the platform (default asoode). Read-only.
    """
    def _run():
        return {
            "boards": container.task_bridge.boards(asoode_project_id, provider),
        }
    return _safe(_run)


@extended_tool()
def memory_asoode_push(project: str | None = None, include_done: bool = True) -> dict:
    """Mirror this project's local tasks onto its linked asoode board.

    RARELY NEEDED NOW: a linked project mirrors automatically on every task
    create, update, completion and comment. Use this for a full reconciliation -
    after working offline, or to seed a board that was linked after the tasks
    already existed. Each task goes to ITS OWN board when the project has
    several.

    Each task carries its local id as externalRef, so asoode returns the task
    that already exists rather than creating a second one.

    Outbound: local -> asoode. The inbound half is memory_asoode_reconcile,
    which runs automatically after every mirror and CREATES tasks added on the
    board; a task edited on the board is not overwritten locally until the
    two-sided conflict policy is decided. Do not tell the user the two sides
    are in sync - say what each direction carries.
    """
    def _run():
        slug = _resolve(project)
        return container.task_bridge.push(slug, include_done=include_done)
    return _safe(_run)


@extended_tool()
def memory_asoode_bulk_sync(
    project: str,
    link_id: int | None = None,
    task_ids: list[str] | None = None,
    apply: bool = False,
) -> dict:
    """Sync one linked asoode board in ONE bulk import, keeping the real dates.

    DRY RUN BY DEFAULT: builds the bundle and has asoode validate it, writing
    nothing. Read `errors`, `warnings`, `card_changes` and `skipped`, then
    pass apply=True to import. `project` is required: this writes to a board.

    Cards already on the board are ADOPTED (updated in place, never copied):
    each starts from the board's current values and gets this project's
    title, description, priority, dates, estimate, state and column, labels,
    assignee, role label, createdAt, doneAt and archive - so nothing held only
    on the board is wiped. Unsent comments and closed time entries go in with
    their original timestamps and are then marked sent, and the outbox rows
    the import covered are resolved.

    LEFT OUT: tasks with no card yet (the live mirror creates them), comments
    and time already sent, running clocks. A card archived on the board stays
    archived. REFUSED, naming the card: seasons, custom field values, group
    members, and any board where an asoode workflow can add blockers or
    relations - a bundle would clear those and asoode cannot read them back.

    `link_id` picks the board (memory_asoode_links; default board when
    omitted). `task_ids` narrows it to some tasks - try one first. Refused
    while sync is paused.
    """
    def _run():
        slug = _resolve(project)
        return container.task_bridge.bulk_sync(
            slug, link_id=link_id, task_ids=task_ids, apply=apply,
        )
    return _safe(_run)


@extended_tool()
def memory_asoode_reconcile(project: str | None = None) -> dict:
    """Pull tasks added on the board that are not in the local list yet.

    Safe by construction: it only CREATES locally, never updates, so a task with
    local edits cannot be overwritten. This is what runs automatically after a
    mirror, so work someone adds on the board reaches the session.

    Use memory_asoode_import instead to also pull CHANGES to tasks that exist on
    both sides - that one overwrites the local title and state.
    """
    def _run():
        slug = _resolve(project)
        return container.task_bridge.reconcile(slug)
    return _safe(_run)


@extended_tool()
def memory_asoode_import(project: str | None = None) -> dict:
    """Pull tasks FROM the linked asoode boards into this project's task list.

    For tasks created in asoode by a person - they have no externalRef, so the
    remote id is the identity, held in task_sync. Re-importing therefore updates
    rather than duplicating.

    IMPORT-ONLY, not a two-way sync: a remote change overwrites the local title
    and state, and local edits are not merged back from here. Never describe the
    two sides as "in sync" on the strength of this.
    """
    def _run():
        slug = _resolve(project)
        return container.task_bridge.import_all(slug)
    return _safe(_run)


@extended_tool()
def memory_asoode_columns(project: str | None = None, apply: bool = False) -> dict:
    """Show - or apply - the standard column and role-label scheme on EVERY
    board this project is linked to.

    Columns: Backlog gray, To Do yellow, In Progress blue, Done green,
    Cancelled red, using the swatches asoode's own column picker offers. A
    board created by memory_asoode_link gets these automatically; this is for
    boards that already existed.

    ALL linked boards, not just the default one. A monorepo project has a board
    per app, and doing only the default reported success while every other
    board still had unstyled columns and no Cancelled.

    Role labels: `agent:<role>` is repainted to its fixed colour, so
    `agent:backend` is the same red on every board. Ordinary labels are NOT
    touched - their colour is somebody's choice, where a role label's is a
    convention.

    Reports by default and only changes anything with apply=True, because an
    existing board may be someone else's. It can never REPAINT A COLUMN: one
    whose colour somebody chose is left exactly as it is, and only an unset
    colour is filled in. Missing columns (usually Cancelled) are created. One
    unreachable board is reported against that board and never stops the rest.
    """
    def _run():
        slug = _resolve(project)
        if not apply:
            return {"slug": slug, "planned": container.task_bridge.column_plan(slug)}
        answer = {"slug": slug, **container.task_bridge.ensure_board_columns(slug)}
        # Re-reading the columns is also how a board someone edited BY HAND gets
        # its state -> column map back in step, so do it even when we changed
        # nothing ourselves.
        answer["state_map"] = container.task_bridge.refresh_state_map(slug)
        return answer
    return _safe(_run)


@extended_tool()
def memory_asoode_links(project: str | None = None) -> dict:
    """Show which asoode boards this memory project is linked to, and the
    path->board bindings the committed manifest proposes.

    Each link carries its `match_paths`. `proposals` come from
    `.agent-memory/manifest.json` and are NEVER applied on their own - linking
    is always explicit. Status `matches` needs nothing; `differs` is applied
    with memory_asoode_link_update(link_id, match_paths=...); `unlinked` with
    memory_asoode_attach(work_package_id=..., match_paths=...), which checks
    the board exists. Ask the user before applying one.
    """
    def _run():
        slug = _resolve(project)
        return {
            "slug": slug,
            "links": container.task_bridge.links(slug),
            "proposals": container.task_bridge.link_proposals(slug),
        }
    return _safe(_run)


@mcp.tool()
def memory_task_attach(
    task_id: str,
    path: str | None = None,
    filename: str | None = None,
    pending_id: str | None = None,
    project: str | None = None,
) -> dict:
    """Attach a file to a task, and mirror it to the linked board.

    USE THIS FOR EVIDENCE. A screenshot proving a fix works, a failing log, a
    generated report, a diff - anything the work produced that someone reading
    the task later would want to see. A file described in prose is not the same
    as the file.

    Pass EXACTLY ONE of:
    - `path` - a file on disk to upload. Not the repo subtree that routes a task
      to a board - that is memory_task_add's `path`. The bytes are COPIED into
      the task store, so a scratch file that gets cleaned up later is safe.
    - `pending_id` - a file the USER attached in the Claude compose box, which
      the hook parked and named in a `[Memory MCP] The user attached ...` notice.
      When that notice says to ask the user, ask first and bind only on a yes.

    `filename` renames it for display. Attachments mirror to the remote task
    automatically on the next flush, once and only once, on every platform that
    supports them; attaching the same bytes to the same task again returns the
    attachment it already has. A wrong one is removed with memory_task_detach
    (via memory_more).

    Limits: 25 MB, and an empty file is refused.
    """
    def _run():
        if (path is None) == (pending_id is None):
            raise ValueError(
                "Pass exactly one of path (a file on disk) or pending_id "
                "(a file the user attached in the compose box)."
            )
        slug = _resolve(project)
        if pending_id is not None:
            attachment = container.attachment_inbox_service.bind(
                slug, pending_id, task_id, filename=filename,
            )
        else:
            attachment = container.task_service.attach(slug, task_id, path, filename)
        return _with_mirror(
            {"status": "ok", "attachment": attachment.model_dump(mode="json")}, slug,
        )
    return _safe(_run)


@extended_tool()
def memory_task_detach(attachment_id: str, project: str | None = None) -> dict:
    """Remove an attachment from its task, locally and on the linked board.

    For a file bound to the wrong task. `attachment_id` is the `id` that
    memory_task_attach returned or memory_task_attachments lists. The stored
    bytes are kept while another task (or a parked compose-box file) still uses
    them; the remote copy is removed on the next flush.
    """
    def _run():
        slug = _resolve(project)
        found = container.attachment_repo.get(slug, attachment_id)
        if found is None:
            raise MemoryMCPError(f"Attachment not found: {attachment_id}")
        container.task_service.detach(slug, attachment_id)
        attachment = found[0]
        return _with_mirror(
            {"status": "ok", "detached": {
                "id": attachment.id, "task_id": attachment.task_id,
                "filename": attachment.filename,
            }},
            slug,
        )
    return _safe(_run)


@extended_tool()
def memory_task_attachments(task_id: str, project: str | None = None) -> dict:
    """List the files attached to a task, with whether each has been mirrored."""
    def _run():
        slug = _resolve(project)
        return {
            "attachments": [
                a.model_dump(mode="json")
                for a in container.task_service.attachments(slug, task_id)
            ]
        }
    return _safe(_run)


@extended_tool()
def memory_attachment_inbox(
    project: str | None = None, limit: int = 50, offset: int = 0,
) -> dict:
    """List the files the user attached in the compose box that are still parked:
    not bound to a task and not dismissed. Newest first.

    Each item has `pending_id`, `filename`, `content_type`, `size_bytes`,
    `source` and `created_at`; `total` counts every parked file. Bind one with
    memory_task_attach(task_id=..., pending_id=...), or, when the user said it
    does not belong on a task, memory_attachment_dismiss(pending_id=...).
    `limit` is 1 to 200.
    """
    def _run():
        slug = _resolve(project)
        return container.attachment_inbox_service.inbox(slug, limit=limit, offset=offset)
    return _safe(_run)


@extended_tool()
def memory_attachment_dismiss(pending_id: str, project: str | None = None) -> dict:
    """Dismiss a parked compose-box file the user does not want on a task.

    It leaves the inbox and is never announced again. Dismissing twice is
    harmless. A file already bound to a task is refused - memory_task_detach
    removes that. The stored bytes are deleted only when no task attachment and
    no other parked file still uses them (`blob_deleted` says which happened).
    """
    def _run():
        slug = _resolve(project)
        return container.attachment_inbox_service.dismiss(slug, pending_id)
    return _safe(_run)


@mcp.tool()
def memory_task_plan(
    request: str,
    tasks: list[dict],
    project: str | None = None,
    path: str | None = None,
) -> dict:
    """Record a multi-part request as an ordered set of tasks, then work them.

    CALL THIS FIRST when a request contains two or more SEPARABLE DELIVERABLES -
    things that could each be committed or reviewed on their own ("add the
    endpoint, wire the UI, write the docs" is three). The queue then holds what
    was asked for, so nothing is lost if the session ends after the first one.

    DO NOT call it for a question, a lookup, an explanation, or a single change
    described in several clauses - that is one job, and one job is
    memory_task_add or just doing it. A plan of fewer than 2 tasks is rejected,
    and more than 20 is over the cap: decompose by deliverable, never by step.
    Steps go under a parent task via parent_index.

    `request` is the user's wording, verbatim - it is stored on every task the
    plan produces, so what was actually asked survives later edits to a title.

    Each item in `tasks` takes:
      title           short imperative name
      description     REQUIRED - the requirement in full: what, why, the
                      constraint that shapes it, and the files or endpoints
                      involved. A bare title loses the detail the list exists for.
      priority        0-3, optional
      labels          list of strings, optional
      role            which agent the task is for ('backend', 'frontend', ...),
                      optional - a task with no role is claimable by anyone
      parent_index    index of an EARLIER item in this list, to hang a sub-task
                      off a deliverable, optional. ONE level: an item that
                      already has a parent_index cannot be one, and a plan that
                      asks for it is rejected whole, before anything is created.
      path            the repo subtree THIS item's work touches, e.g.
                      "frontend/src/components" - routes it to the board whose
                      match_paths own it (see memory_task_add), optional
      target          a board label / externalRef / work package id, optional;
                      wins over path, and a path matching another board is refused

    The plan-level `path` is the default for every item that gives neither
    path nor target. On a project with several boards, give each item the path
    its work lives under - one plan often spans two boards. `path` here is the
    repo subtree the work touches (routing), not a file to attach - that is
    memory_task_attach. Each created task in the answer carries `routing` when
    there was a routing decision; one refused route rolls back the whole plan.

    Descriptions are MARKDOWN and the board renders them - headings, lists,
    bold, `code`. A description long enough to hide several deliverables is
    usually a parent and its sub-tasks written as one paragraph.

    List them in dependency order - the queue is worked top-down. They are
    mirrored to the asoode board immediately when the project is bound.

    SAFE TO RETRY. A plan is idempotent on its exact content: the same project,
    the same verbatim `request` and the same titles in the same order (each
    trimmed at its ends; nothing else normalised) within 30 minutes of an earlier
    plan returns THAT plan's task ids, in order, with `deduplicated: true` and a
    `note` - and creates nothing locally or on the board. So if a response is
    lost, send the identical call again rather than checking by hand. The
    returned tasks are as they are now; differing descriptions or other fields
    in the repeat are not applied, and those entries carry no `routing`. A plan
    whose request or any title differs is always a new plan, and an earlier plan
    with a deleted or archived task no longer counts. Every answer carries
    `deduplicated`.
    """
    def _run():
        slug = _resolve(project)
        answer = container.task_planner.plan(slug, request, tasks, path=path)
        if isinstance(answer, dict) and not answer.get("deduplicated"):
            _attach_similar(answer, slug, answer.get("tasks") or [])
        return _with_mirror(answer, slug)
    return _safe(_run)


def _attach_similar(answer: dict, slug: str, created: list[dict]) -> None:
    """Warn - never refuse - when what was just created looks like a task the
    board already holds. The new tasks themselves and their parents are not
    matches: a sub-task naturally resembles the task it belongs to."""
    exclude = {t.get("id") for t in created} | {t.get("parent_id") for t in created}
    exclude.discard(None)
    similar: dict[str, list[dict]] = {}
    for t in created:
        try:
            hits = container.task_service.similar_tasks(
                slug, t.get("title") or "", exclude_ids=tuple(exclude),
            )
        except Exception:  # noqa: BLE001 - a warning must never fail a write
            continue
        if hits:
            similar[t["id"]] = hits
    if not similar:
        return
    answer["similar_tasks"] = similar
    answer["similar_note"] = (
        "These look like tasks already on the board. If one IS this work, use it "
        "- comment on it, update it or add a sub-task under it - and delete or "
        "archive the new one; if they differ, carry on."
    )


@extended_tool()
def memory_asoode_pause(
    project: str | None = None, until: str | None = None, reason: str | None = None,
) -> dict:
    """Pause board sync for a project, for example "local only for two weeks".

    While paused, nothing is sent to the board and nothing is read from it.
    Every local change - creates, edits, comments, time - waits in the queue
    with no retry spent, however long the pause, and goes out on resume. Task
    tools keep working exactly as before.

    `until` is an optional ISO date (2026-12-04). A full timestamp is accepted
    but kept as its date, and the reply then carries a `note` saying so; pass
    that on to the user. It is a reminder, not a timer: once it arrives the
    session brief asks you to check with the user, and sync stays paused until
    they say to resume. `reason` is a short note
    shown with the status. Pausing again updates both and keeps the original
    start. Only pause when the user asks for it.
    """
    def _run():
        slug = _resolve(project)
        return container.sync_pause_service.pause(slug, until=until, reason=reason)
    return _safe(_run)


@extended_tool()
def memory_asoode_resume(project: str | None = None) -> dict:
    """Resume board sync for a project and send everything queued while paused.

    Drains the queue until it is empty or a send fails, then reads the board
    once for anything added there in the meantime. A long queue keeps draining
    in the background after this returns: `drain.state` is "running" until it
    is done, and memory_asoode_status(project) shows its progress. Report the
    tally to the user - `drain.flushed`, `drain.failed`, `drain.remaining` and
    `drain.error` - rather than saying the board is up to date. Only resume
    when the user asks for it.
    """
    def _run():
        slug = _resolve(project)
        return container.sync_pause_service.resume(slug)
    return _safe(_run)


@extended_tool()
def memory_asoode_status(project: str | None = None) -> dict:
    """Show the asoode integration config: which server, and whether a PAT is stored.

    With `project`, also returns `sync` for it: whether board sync is paused,
    since when, until when, why, how many changes are queued, and how far the
    latest resume has got. Without it, `paused_projects` lists every project
    paused on this machine.

    The endpoints default to asoode's hosted service, so nothing needs configuring
    unless this is an on-premise install. The PAT is stored once for the whole
    machine and shared by every project - it is never per-project, and never in
    the committed .agent-memory snapshot.

    Returns a FINGERPRINT of the token (prefix + last4), never the token itself.
    There is deliberately no tool to set it: a PAT pasted into a chat message
    lives on in the transcript. Direct the user to `memory-mcp asoode set-pat`
    (a hidden prompt) or the Integrations screen in the UI.
    """
    from memory_mcp import asoode
    from memory_mcp.providers import available

    def _run():
        from memory_mcp.db.registry import paused_slugs

        status = asoode.status()
        # Which platforms this build can talk to. A link names one; asoode is the
        # default for every link written before the column was read.
        status["providers"] = available()
        if project:
            status["sync"] = container.sync_pause_service.status(_resolve(project))
        else:
            status["paused_projects"] = paused_slugs()
        return status
    return _safe(_run)


@extended_tool()
def memory_version() -> dict:
    """Get the current version of the Memory MCP server and configuration."""
    from memory_mcp import __version__

    return {
        "version": __version__,
        "model": settings.embedding_model,
        "model_preset": settings.model_preset,
        "embedding_dim": settings.embedding_dim,
        "data_dir": str(settings.data_dir),
    }


# ---------- Projects ----------


@extended_tool()
def memory_init_project(
    slug: str,
    display_name: str,
    description: str | None = None,
    project_path: str | None = None,
) -> dict:
    """Initialize a new project namespace (creates DuckDB + registers it).

    Pass project_path (the project's source folder) to enable git-synced
    memory: rules/decisions mirror to <project_path>/.agent-memory/.
    """
    def _run():
        project = container.project_service.init_project(
            slug, display_name, description, project_path,
        )
        return {"status": "ok", "project": project.model_dump(mode="json")}
    return _safe(_run)


@extended_tool()
def memory_load_from_folder(path: str) -> dict:
    """Load a project from a local folder.

    The project name is taken from the folder's package.json ("name") or the
    folder name. If the folder already contains a portable .memory-mcp.duckdb
    it is attached as-is; otherwise the project is created and a CLAUDE.md, if
    present, is imported into memory. The project is auto-activated.
    """
    def _run():
        from memory_mcp.folder_import import load_project_from_folder
        return load_project_from_folder(path)
    return _safe(_run)


@extended_tool()
def memory_link_folder(path: str, project: str | None = None) -> dict:
    """Bind a project to a source folder for git-synced memory.

    Once linked, the project's rules/decisions mirror to a committable
    <path>/.agent-memory/ snapshot - so memory travels with the code across
    devices and teammates via git push/pull.
    """
    def _run():
        slug = _resolve(project)
        info = container.project_service.link_folder(slug, path)
        return {"status": "ok", "project": info.model_dump(mode="json")}
    return _safe(_run)


@extended_tool()
def memory_rename_project(
    display_name: str,
    project: str | None = None,
    description: str | None = None,
) -> dict:
    """Rename a project (its display name) and optionally update its description."""
    def _run():
        slug = _resolve(project)
        info = container.project_service.update_project(
            slug, display_name=display_name, description=description,
        )
        return {"status": "ok", "project": info.model_dump(mode="json")}
    return _safe(_run)


@extended_tool()
def memory_list_projects() -> dict:
    """List all registered projects."""
    projects = container.project_service.list_all()
    return {"projects": [p.model_dump(mode="json") for p in projects]}


@extended_tool()
def memory_project_info(project: str | None = None) -> dict:
    """Get detailed info for a project."""
    def _run():
        p = container.project_service.get(_resolve(project))
        return p.model_dump(mode="json")
    return _safe(_run)


# ---------- Memory CRUD ----------


@mcp.tool()
def memory_store(
    category: str,
    title: str,
    content: str,
    project: str | None = None,
    tags: list[str] | None = None,
    metadata: dict | None = None,
    priority: int = 0,
    source: str = "assistant",
    related_ids: list[str] | None = None,
) -> dict:
    """Store a new memory with auto-embedding, summary, entity extraction, and TTL.

    category='staging' is working state; prefer memory_stage, which names the
    task. Here the task comes from metadata.task_id.
    """
    def _run():
        slug = _resolve(project)
        rb = _remote(slug)
        if rb:
            return rb.store(slug, category, title, content,
                            tags=tags or [], priority=priority,
                            metadata=metadata, source=source)
        if MemoryCategory(category) == MemoryCategory.STAGING:
            staged = _stage(
                slug, title, content, (metadata or {}).get(STAGING_TASK_KEY),
                (metadata or {}).get(STAGING_DURABLE_KEY, True) is not False,
                tags or [], source,
            )
            return {"status": "ok", "memory": staged}
        req = StoreMemoryRequest(
            project=slug,
            category=MemoryCategory(category),
            title=title,
            content=content,
            tags=tags or [],
            metadata=metadata,
            priority=priority,
            source=source,
            related_ids=related_ids or [],
        )
        memory = container.memory_service.store(req)
        result = {"status": "ok", "memory": memory.model_dump(mode="json")}
        digest = rules_digest(req.project)
        if digest:
            result["active_rules"] = digest
        return result
    return _safe(_run)


@mcp.tool()
def memory_search(
    query: str,
    project: str | None = None,
    category: str | None = None,
    tags: list[str] | None = None,
    status: str = "active",
    limit: int = 10,
    min_similarity: float = 0.3,
    token_budget: int | None = None,
    include_staging: bool = False,
) -> dict:
    """Semantic search with composite relevance scoring.

    Staging notes (working state) are left out unless include_staging=True or
    category='staging'.
    """
    def _run():
        slug = _resolve(project)
        rb = _remote(slug)
        if rb:
            return rb.list(slug, q=query, category=category,
                           status=status, limit=limit)
        req = SearchRequest(
            project=slug,
            query=query,
            category=MemoryCategory(category) if category else None,
            tags=tags,
            status=status,
            limit=limit,
            min_similarity=min_similarity,
            token_budget=token_budget,
            include_staging=include_staging,
        )
        response = container.search_service.search(req)
        result = response.model_dump(mode="json")
        digest = rules_digest(req.project)
        if digest:
            result["active_rules"] = digest
        return result
    return _safe(_run)


@extended_tool()
def memory_recall(
    project: str | None = None,
    memory_id: str | None = None,
    title: str | None = None,
    include_staging: bool = False,
) -> dict:
    """Recall a specific memory by ID or exact title. By title, staging notes
    answer only with include_staging=True; by ID, any memory does."""
    def _run():
        slug = _resolve(project)
        rb = _remote(slug)
        if rb:
            if not memory_id:
                raise ValueError("Recall by memory_id is required for remote projects")
            return rb.get_memory(slug, memory_id)
        memory = container.memory_service.recall(
            slug, memory_id, title, include_staging=include_staging,
        )
        return {"memory": memory.model_dump(mode="json")}
    return _safe(_run)


@mcp.tool()
def memory_update(
    memory_id: str,
    project: str | None = None,
    title: str | None = None,
    content: str | None = None,
    tags: list[str] | None = None,
    metadata: dict | None = None,
    status: str | None = None,
    priority: int | None = None,
    related_ids: list[str] | None = None,
) -> dict:
    """Update an existing memory. Re-embeds if title/content changed."""
    def _run():
        slug = _resolve(project)
        rb = _remote(slug)
        if rb:
            fields = {
                k: v for k, v in {
                    "title": title, "content": content, "tags": tags,
                    "metadata": metadata, "status": status, "priority": priority,
                }.items() if v is not None
            }
            return rb.update_memory(slug, memory_id, fields)
        req = UpdateMemoryRequest(
            project=slug, memory_id=memory_id,
            title=title, content=content, tags=tags, metadata=metadata,
            status=status, priority=priority, related_ids=related_ids,
        )
        memory = container.memory_service.update(req)
        return {"status": "ok", "memory": memory.model_dump(mode="json")}
    return _safe(_run)


@extended_tool()
def memory_delete(
    memory_id: str,
    project: str | None = None,
    hard: bool = False,
    reason: str | None = None,
) -> dict:
    """Soft-delete (archive) or hard-delete a memory."""
    def _run():
        slug = _resolve(project)
        rb = _remote(slug)
        if rb:
            return rb.delete_memory(slug, memory_id, hard=hard)
        return container.memory_service.delete(
            slug, memory_id, hard=hard, reason=reason,
        )
    return _safe(_run)


@mcp.tool()
def memory_list(
    project: str | None = None,
    category: str | None = None,
    status: str = "active",
    tags: list[str] | None = None,
    sort_by: str = "updated_at",
    sort_order: str = "desc",
    limit: int = 50,
    offset: int = 0,
    include_staging: bool = False,
) -> dict:
    """List memories with filtering, sorting, and pagination. Staging notes
    are left out unless include_staging=True or category='staging'."""
    def _run():
        slug = _resolve(project)
        rb = _remote(slug)
        if rb:
            return rb.list(slug, category=category, status=status,
                           limit=limit, offset=offset)
        filters = MemoryFilter(
            status=status, category=category, tags=tags,
            include_staging=include_staging,
        )
        pagination = Pagination(
            limit=limit, offset=offset, sort_by=sort_by, sort_order=sort_order,
        )
        memories, total = container.memory_repo.list(slug, filters, pagination)
        return {
            "memories": [m.model_dump(mode="json") for m in memories],
            "total": total, "limit": limit, "offset": offset,
        }
    return _safe(_run)


# ---------- Staging (working state) ----------


def _stage(
    slug: str, title: str, content: str, task_id: str | None, durable: bool,
    tags: list[str], source: str,
) -> dict:
    memory = container.staging_service.stage(
        slug, title, content, task_id=task_id, durable=durable,
        tags=tags, source=source,
    )
    return memory.model_dump(mode="json", exclude={"embedding"})


@mcp.tool()
def memory_stage(
    title: str,
    content: str,
    project: str | None = None,
    task_id: str | None = None,
    durable: bool = True,
    tags: list[str] | None = None,
) -> dict:
    """Keep working state - progress, a plan, findings, what is left - in memory
    instead of a .md file or CLAUDE.md.

    With task_id (the task you are working), the note lives until that task is
    done: memory_task_done folds every durable note into the task as ONE
    comment and removes the notes. durable=False marks scratch that is removed
    without being folded. Without task_id the note expires after 7 days.

    Staging is left out of memory_search and memory_list by default; read it
    back with memory_staging_list, edit it with memory_update. A decision that
    outlives the task belongs in memory_store as well.
    """
    def _run():
        slug = _resolve(project)
        if _remote(slug):
            raise ValueError(
                "Staging is local working state and is not available on a "
                "remote (org) project yet; comment on the task instead."
            )
        memory = _stage(slug, title, content, task_id, durable, tags or [], "assistant")
        return {"status": "ok", "memory": memory}
    return _safe(_run)


@mcp.tool()
def memory_staging_list(
    project: str | None = None,
    task_id: str | None = None,
    limit: int = 50,
) -> dict:
    """Staging notes: one task's (oldest first), or every live note (newest
    first) when task_id is omitted. At most 200."""
    def _run():
        slug = _resolve(project)
        notes = container.staging_service.notes(slug, task_id=task_id, limit=limit)
        return {
            "notes": [n.model_dump(mode="json", exclude={"embedding"}) for n in notes],
            "total": len(notes),
            "task_id": task_id,
        }
    return _safe(_run)


# ---------- Provenance ----------


@extended_tool()
def memory_provenance(memory_id: str, project: str | None = None) -> dict:
    """Get the full audit trail for a memory."""
    def _run():
        slug = _resolve(project)
        entries = container.provenance_repo.for_memory(slug, memory_id)
        return {
            "memory_id": memory_id,
            "provenance": [e.model_dump(mode="json") for e in entries],
            "total": len(entries),
        }
    return _safe(_run)


# ---------- Rules ----------


@mcp.tool()
def memory_get_rules(project: str | None = None) -> dict:
    """Get all mandatory and forbidden rules (direct SQL, cached)."""
    def _run():
        slug = _resolve(project)
        rb = _remote(slug)
        if rb:
            return rb.get_rules(slug)
        response = container.rules_service.get_rules(slug)
        return response.model_dump(mode="json")
    return _safe(_run)


def _load_rule(slug: str, rule_id: str):
    """Fetch a memory and confirm it is actually a rule."""
    existing = container.memory_repo.get_by_id(slug, rule_id)
    if existing is None or existing.category not in RULE_CATEGORIES:
        raise MemoryNotFoundError(f"Rule not found: {rule_id}")
    return existing


@mcp.tool()
def memory_add_rule(
    rule_type: str,
    title: str,
    content: str,
    project: str | None = None,
    priority: int = 2,
) -> dict:
    """Add a project rule. rule_type is 'mandatory' (always do) or 'forbidden'
    (never do). The rule is enforced in every future session."""
    def _run():
        slug = _resolve(project)
        rb = _remote(slug)
        if rb:
            return rb.add_rule(slug, rule_type, title, content, priority=priority)
        req = StoreMemoryRequest(
            project=slug,
            category=rule_category(rule_type),
            title=title,
            content=content,
            priority=priority,
            source="assistant",
        )
        memory = container.memory_service.store(req)
        return {"status": "ok", "rule": memory.model_dump(mode="json")}
    return _safe(_run)


@mcp.tool()
def memory_update_rule(
    rule_id: str,
    project: str | None = None,
    title: str | None = None,
    content: str | None = None,
) -> dict:
    """Update an existing mandatory or forbidden rule by its id."""
    def _run():
        slug = _resolve(project)
        rb = _remote(slug)
        if rb:
            return rb.update_rule(slug, rule_id, title=title, content=content)
        _load_rule(slug, rule_id)
        req = UpdateMemoryRequest(
            project=slug, memory_id=rule_id, title=title, content=content,
        )
        memory = container.memory_service.update(req)
        return {"status": "ok", "rule": memory.model_dump(mode="json")}
    return _safe(_run)


@extended_tool()
def memory_delete_rule(
    rule_id: str,
    project: str | None = None,
    hard: bool = False,
) -> dict:
    """Delete a rule by its id. Soft-deletes (archives) unless hard=True."""
    def _run():
        slug = _resolve(project)
        rb = _remote(slug)
        if rb:
            return rb.delete_rule(slug, rule_id, hard=hard)
        _load_rule(slug, rule_id)
        return container.memory_service.delete(slug, rule_id, hard=hard)
    return _safe(_run)


@extended_tool()
def memory_approve_rule(rule_id: str, project: str | None = None) -> dict:
    """Approve a proposed rule (server mode, admin only) so it becomes enforced.

    In local mode rules are always enforced, so this is only meaningful on a
    shared server where members propose rules for admin review.
    """
    def _run():
        slug = _resolve(project)
        rb = _remote(slug)
        if rb:
            return rb.approve_rule(slug, rule_id)
        _load_rule(slug, rule_id)
        memory = container.memory_service.approve_rule(slug, rule_id)
        return {"status": "ok", "rule": memory.model_dump(mode="json")}
    return _safe(_run)


@extended_tool()
def memory_revoke_rule(rule_id: str, project: str | None = None) -> dict:
    """Revoke a rule (server mode, admin only): it stops being enforced but is
    kept for audit and can be re-approved later."""
    def _run():
        slug = _resolve(project)
        rb = _remote(slug)
        if rb:
            return rb.revoke_rule(slug, rule_id)
        _load_rule(slug, rule_id)
        memory = container.memory_service.revoke_rule(slug, rule_id)
        return {"status": "ok", "rule": memory.model_dump(mode="json")}
    return _safe(_run)


@extended_tool()
def memory_add_rule_bulk(
    rule_type: str,
    title: str,
    content: str,
    projects: list[str] | None = None,
    priority: int = 2,
) -> dict:
    """Add one rule to many projects at once.

    rule_type is 'mandatory' or 'forbidden'. projects=None adds it to every
    registered project; otherwise pass a list of project slugs. Lets you push
    a rule to all your projects without doing it one by one.
    """
    def _run():
        category = rule_category(rule_type)
        slugs = projects or [p.slug for p in container.project_service.list_all()]
        results = []
        for slug in slugs:
            try:
                container.project_service.get(slug)
                container.memory_service.store(
                    StoreMemoryRequest(
                        project=slug, category=category, title=title,
                        content=content, priority=priority, source="assistant",
                    )
                )
                results.append({"project": slug, "status": "ok"})
            except Exception as e:  # noqa: BLE001
                results.append({"project": slug, "status": "error", "error": str(e)})
        added = sum(1 for r in results if r["status"] == "ok")
        return {"status": "ok", "added": added, "total": len(slugs), "results": results}
    return _safe(_run)


# ---------- Templates ----------


def _template_by_name(name: str):
    template = container.template_repo.get_by_name(name)
    if template is None:
        raise ValueError(f"Template not found: {name}")
    return template


@extended_tool()
def memory_list_templates() -> dict:
    """List reusable rule/memory templates that can be applied to new projects."""
    def _run():
        templates = container.template_service.list_templates()
        return {"templates": [t.model_dump(mode="json") for t in templates]}
    return _safe(_run)


@extended_tool()
def memory_create_template(name: str, description: str | None = None) -> dict:
    """Create a reusable template - a named set of default rules/memories that
    can be applied when creating new projects so they need not be re-typed."""
    def _run():
        template = container.template_service.create(name, description)
        return {"status": "ok", "template": template.model_dump(mode="json")}
    return _safe(_run)


@extended_tool()
def memory_add_template_rule(
    template: str,
    rule_type: str,
    title: str,
    content: str,
    priority: int = 2,
) -> dict:
    """Add a rule to a template (by template name). rule_type is 'mandatory' or
    'forbidden'."""
    def _run():
        tpl = _template_by_name(template)
        category = rule_category(rule_type)
        item = container.template_service.add_item(
            tpl.id, category.value, title, content, priority,
        )
        return {"status": "ok", "item": item.model_dump(mode="json")}
    return _safe(_run)


@extended_tool()
def memory_apply_template(template: str, project: str | None = None) -> dict:
    """Apply a template's rules/memories into a project (by template name)."""
    def _run():
        slug = _resolve(project)
        tpl = _template_by_name(template)
        result = container.template_service.apply(slug, tpl.id)
        return {"status": "ok", "template": result["template"], "applied": result["applied"]}
    return _safe(_run)


@extended_tool()
def memory_import_rules(
    source_project: str,
    memory_ids: list[str],
    project: str | None = None,
    pending: bool = True,
) -> dict:
    """Copy selected rules/memories from another project into this one. Use
    memory_get_rules(source_project) first to get the ids to import.

    Imports arrive PENDING: stored, but kept out of the rule block, search and
    the git snapshot until they are rewritten for this project - another
    project's component names and paths must never silently become rules here.
    memory_session_start returns them with instructions; adapt each one with
    memory_adapt_pending (or drop it with memory_discard_pending). Pass
    pending=False only for text you know is already project-neutral."""
    def _run():
        slug = _resolve(project)
        result = container.memory_service.copy_memories(
            slug, source_project, memory_ids, pending=pending,
        )
        return {
            "status": "ok",
            "imported": result["imported"],
            "skipped": result["skipped"],
            "pending": result["pending"],
            "next_step": (
                "Adapt each import to this project with memory_adapt_pending "
                "before relying on it - memory_pending_list() shows them."
            ) if result["pending"] and result["imported"] else None,
        }
    return _safe(_run)


@extended_tool()
def memory_pending_list(project: str | None = None) -> dict:
    """List imported memories still waiting to be adapted to this project.

    Each carries `metadata.imported_from` with the original text and its source
    project. None of them are in force until adapted."""
    def _run():
        slug = _resolve(project)
        pending = container.memory_service.list_pending(slug)
        return {
            "project": slug,
            "total": len(pending),
            "instructions": adaptation_brief(slug, pending),
            "pending": [m.model_dump(mode="json") for m in pending],
        }
    return _safe(_run)


@extended_tool()
def memory_adapt_pending(
    memory_id: str,
    title: str,
    content: str,
    tags: list[str] | None = None,
    priority: int | None = None,
    project: str | None = None,
) -> dict:
    """Rewrite a pending import for THIS project and put it into force.

    Pass the adapted title/content: the principle kept, the source project's
    specifics (component names, paths, repo URLs, stack details) replaced with
    this project's own or removed. Ask the user rather than guessing when a rule
    cannot be translated without knowing something about this codebase. Clearing
    pending adds the memory to the rules in force and to the git snapshot."""
    def _run():
        slug = _resolve(project)
        memory = container.memory_service.adapt_pending(
            slug, memory_id, title, content, tags=tags, priority=priority,
        )
        return {"status": "ok", "memory": memory.model_dump(mode="json")}
    return _safe(_run)


@extended_tool()
def memory_discard_pending(
    memory_id: str, reason: str | None = None, project: str | None = None,
) -> dict:
    """Drop an imported memory that does not belong in this project."""
    def _run():
        slug = _resolve(project)
        return container.memory_service.discard_pending(slug, memory_id, reason)
    return _safe(_run)


# ---------- Memory digest ----------
#
# The one operation here that rewrites knowledge the user already approved. The
# safety is in the service (nothing applied without a per-op decision, no hard
# delete, clause coverage on every merge); these wrappers add the project
# resolution every other tool uses, so a digest can be run from any session.


def _digest_local(slug: str) -> None:
    """Refuse a digest on a remote-backed project instead of digesting the wrong
    corpus. The org server has no digest endpoint yet, and falling through to
    local storage would review an empty or stale copy of the project's memory."""
    if _remote(slug) is not None:
        raise ValueError(
            f"project '{slug}' is backed by an org server, which has no digest "
            "endpoint yet. Run the digest from a local project, or ask an admin to "
            "review the org rules in the management UI."
        )


@extended_tool()
def memory_digest(project: str | None = None, categories: list[str] | None = None) -> dict:
    """Review this project's memory for overlap, staleness and misfiling.

    READ-ONLY: it changes nothing. It returns the whole corpus, the signals the
    store can compute exactly (near-duplicate embeddings, contradiction
    candidates, paths that no longer exist, expired TTLs, rules filed as
    memories, memories filed as rules, notes nobody has ever recalled), and an
    `instructions` brief telling you how to reason about them.

    Follow that brief. In outline: read the corpus in full, VERIFY every signal
    that makes a claim about the code before trusting it, then propose changes
    with memory_digest_propose, show the user the diff it returns, and apply only
    what they approve. Never drop a business rule to make a merge tidier.

    `categories` narrows the review (e.g. ['mandatory_rules','forbidden_rules']);
    omit it to review everything in force."""
    def _run():
        slug = _resolve(project)
        _digest_local(slug)
        return container.digest_service.analyse(slug, categories)
    return _safe(_run)


@extended_tool()
def memory_digest_propose(
    operations: list[dict],
    digest_id: str | None = None,
    notes: str | None = None,
    project: str | None = None,
) -> dict:
    """Submit digest operations for the user to approve. Writes nothing.

    Each operation is a dict:
      op          keep | rewrite | merge | split | recategorize | retag |
                  reprioritize | archive. There is no delete - archive keeps the
                  row, and memory_digest_revert brings it back.
      memory_ids  the memories it is about; merge takes two or more.
      reason      REQUIRED - what the user reads when deciding. Say what changes
                  and why it is safe.
      title,
      content     the new text for rewrite and merge (merge needs both).
      target_id   merge only: which source survives and keeps its id. Defaults to
                  the first.
      parts       split only: two or more {title, content, category?, tags?,
                  priority?}. The first overwrites the original; the rest are
                  created.
      category    recategorize (and optionally rewrite/merge): promoting a
                  decision to mandatory_rules is how it starts being enforced.
      tags,
      priority    retag / reprioritize, or alongside a rewrite.

    Every rewrite, merge and split is checked CLAUSE BY CLAUSE against its
    sources. Any clause of a source that your replacement does not account for
    comes back under `coverage.unmatched`, verbatim, and that operation cannot be
    swept in by approve_all. Fold the clause back in and propose again, or quote
    it to the user and let them decide.

    Returns the per-operation diff. Show it to the user and WAIT for their
    decision - do not call memory_digest_apply on your own judgment."""
    def _run():
        slug = _resolve(project)
        _digest_local(slug)
        return container.digest_service.propose(
            slug, operations, digest_id=digest_id, notes=notes,
        )
    return _safe(_run)


@extended_tool()
def memory_digest_apply(
    digest_id: str,
    approve: list[str] | None = None,
    reject: list[str] | None = None,
    approve_all: bool = False,
    project: str | None = None,
) -> dict:
    """Apply the digest operations the user approved, and only those.

    `approve` and `reject` take op ids from the proposal. `approve_all` is for a
    user who accepted everything; it still refuses any operation that drops a
    clause, which has to be approved by id.

    Applies as one transaction, saves the overwritten row of every memory first,
    and records provenance for each write. Tell the user afterwards that
    memory_digest_revert(digest_id) undoes all of it exactly."""
    def _run():
        slug = _resolve(project)
        _digest_local(slug)
        return container.digest_service.apply(
            slug, digest_id, approve=approve, reject=reject, approve_all=approve_all,
        )
    return _safe(_run)


@extended_tool()
def memory_digest_revert(digest_id: str, project: str | None = None) -> dict:
    """Undo an applied digest: every memory it touched goes back exactly as it was.

    Restores title, content, tags, priority, category, status and metadata from
    the image saved before each write. Memories the digest created are archived
    rather than deleted."""
    def _run():
        slug = _resolve(project)
        _digest_local(slug)
        return container.digest_service.revert(slug, digest_id)
    return _safe(_run)


@extended_tool()
def memory_digest_reject(
    digest_id: str, reason: str | None = None, project: str | None = None,
) -> dict:
    """Drop a proposal the user turned down. Nothing is written to any memory."""
    def _run():
        slug = _resolve(project)
        _digest_local(slug)
        return container.digest_service.reject(slug, digest_id, reason)
    return _safe(_run)


@extended_tool()
def memory_digest_list(project: str | None = None, limit: int = 20) -> dict:
    """Past digests for this project, and any proposal still awaiting a decision."""
    def _run():
        slug = _resolve(project)
        _digest_local(slug)
        return container.digest_service.list(slug, limit=limit)
    return _safe(_run)


@extended_tool()
def memory_digest_get(digest_id: str, project: str | None = None) -> dict:
    """One digest with its operations and diffs - the proposal, re-read.

    Use it to show the user a proposal again after a compaction, or to see what
    an applied digest actually did."""
    def _run():
        slug = _resolve(project)
        _digest_local(slug)
        return container.digest_service.get(slug, digest_id)
    return _safe(_run)


# ---------- Tasks ----------
#
# The task list is how the user records a requirement WITHOUT interrupting a
# session: they add it, it waits, and the next session start surfaces it. Every
# tool below therefore treats a task as something QUEUED, never as an
# instruction - see services/task_brief.py for the brief that says so.
#
# Tasks are local-only in Phase 1: unlike memories, they have no counterpart on
# an org server, so these tools do not take the `_remote(slug)` gateway branch.
# When the asoode bridge lands, mirroring happens through an outbox below the
# service, not by routing the tool elsewhere.


@mcp.tool()
def memory_task_add(
    title: str,
    description: str | None = None,
    priority: int = 0,
    labels: list[str] | None = None,
    assignee: str | None = None,
    due_at: str | None = None,
    estimated_minutes: int | None = None,
    parent_id: str | None = None,
    source: str = "user",
    target: str | None = None,
    role: str | None = None,
    project: str | None = None,
    path: str | None = None,
) -> dict:
    """Record a task: either a requirement parked for later, or work starting now.

    TWO CASES, and confusing them is the common mistake:

    1. PARKING A REQUIREMENT. "Add a task to do X" means add it and CARRY ON with
       what you were doing - adding it is not permission to begin X. That is the
       point of the list: the user can record something mid-session without
       derailing the work in progress.

    2. RECORDING WORK YOU ARE STARTING NOW. When you begin something the user
       asked for, create the task and immediately memory_task_start it. Do NOT
       skip this because "tasks are for parked work" - work that exists only in
       the conversation is lost when the session ends, and on a linked project it
       never reaches the board where the user can see it. Comment on it as you
       go, and memory_task_done it when finished.

    The difference is whether YOU are about to do it, not whether it belongs in
    the list. Both belong in the list.

    source='user' (default) means the user asked for it - use this whenever the
    requirement came from them. source='claude' means you queued it yourself:
    out-of-scope work you noticed and are deliberately not doing now. Say that
    you queued it rather than acting on it.

    `path` is the repo subtree the work touches (routing), not a file to attach -
    that is memory_task_attach. On a project linked to several boards - a
    monorepo with one work package per app - PASS IT: "apps/api/tests/test_x.py"
    or "frontend/src" (repo-relative; an absolute path must be inside the
    project folder). It is matched against each board's match_paths, longest
    prefix wins, and the task lands on that board. The answer's `routing` says
    which board and why; `matched: false` means nothing matched and the default
    was used. A path outside the repo, or one two boards claim equally, is
    refused.

    `target` names the board outright: a link label, a work package externalRef,
    or its id (memory_asoode_links, via memory_more, lists them). It wins over
    `path`, but a path that matched a DIFFERENT board is refused as a
    contradiction. With neither,
    the task routes to the project's DEFAULT board, which keeps single-board
    projects working unchanged. A wrong name is rejected rather than guessed - a
    task silently landing on the wrong board is worse than a failed create.

    `parent_id` makes this a SUB-TASK of that task, and a sub-task carries
    every property a task does - description, priority, labels, assignee,
    dates, estimate, role, comments, time. Use it when part of a task could be
    assigned to someone else or finished on a different day; that is the test,
    and a long description hiding several of those is the usual sign one was
    missed. Exactly ONE level: a task that already has a parent cannot take
    sub-tasks of its own, and asking for one is refused rather than flattened.

    Dates are ISO 8601 strings. priority is 0-3.

    Descriptions are MARKDOWN - headings, lists, bold, `code`, fenced blocks.
    Use them. The board renders it (the mirror converts to HTML on the way
    out), so a wall of unformatted prose is a choice, not a constraint.

    SAFE TO RETRY. If a call's response is lost (a daemon restart, a dropped
    session) and you send it again: an add whose title, description and
    parent_id exactly match a live task created in the same project within the
    last minute returns THAT task with `deduplicated: true` and a note, and
    creates nothing locally or on the board. Other fields of the repeat are not
    applied. After the minute, an identical add is created as asked.
    """
    def _run():
        slug = _resolve(project)
        req = CreateTaskRequest(
            project=slug,
            title=title,
            description=description,
            priority=priority,
            labels=labels or [],
            assignee=assignee,
            due_at=due_at,
            estimated_minutes=estimated_minutes,
            parent_id=parent_id,
            source=TaskSource(source),
            target=target,
            role=role,
            path=path,
        )
        added = container.task_service.add_routed(req)
        task = added.task
        answer = {
            "status": "ok",
            "task": task.model_dump(mode="json"),
            "note": (
                "Queued, not started. Continue with the current work unless the "
                "user asks for this one."
            ),
        }
        if added.is_deduplicated:
            answer["deduplicated"] = True
            answer["note"] = (
                "An identical task (same title, description and parent) was created "
                "in this project within the last minute, so it is returned and "
                "NOTHING new was created. If a second copy is really wanted, give it "
                "a distinguishing title or add it again after a minute."
            )
        if added.routing is not None:
            answer["routing"] = added.routing
        if not added.is_deduplicated:
            _attach_similar(answer, slug, [task.model_dump(mode="json")])
        hint = decomposition_hint(
            task.description, has_parent=task.parent_id is not None,
        )
        if hint:
            answer["hint"] = hint
        flat = format_hint(task.description)
        if flat:
            answer["format_hint"] = flat
        return _with_mirror(answer, slug)
    return _safe(_run)


@mcp.tool()
def memory_task_list(
    state: str | None = None,
    source: str | None = None,
    parent_id: str | None = None,
    include_subtasks: bool = False,
    include_done: bool = False,
    include_archived: bool = False,
    limit: int = 50,
    offset: int = 0,
    project: str | None = None,
) -> dict:
    """List this project's tasks, what is still open first.

    Finished, cancelled and archived tasks are hidden unless asked for, and so
    are sub-tasks - they belong to their parent. Pass parent_id to list one
    task's sub-tasks, or include_subtasks=True for a flat list. `meta` carries per-task comment and
    sub-task counts, minutes tracked, and whether a clock is running. These are
    queued requirements: report them, do not start them.
    """
    def _run():
        slug = _resolve(project)
        filters = TaskFilter(
            state=TaskState(state) if state else None,
            source=source,
            parent_id=parent_id,
            include_subtasks=include_subtasks,
            include_done=include_done,
            include_archived=include_archived,
        )
        result = container.task_service.list_tasks(slug, filters, limit, offset)
        return {
            "project": slug,
            "total": result.total,
            "open": result.open_count,
            "limit": limit,
            "offset": offset,
            "running": result.running_ids,
            "meta": {tid: m.model_dump(mode="json") for tid, m in result.meta.items()},
            "tasks": [t.model_dump(mode="json") for t in result.tasks],
        }
    return _safe(_run)


@mcp.tool()
def memory_task_get(task_id: str, project: str | None = None) -> dict:
    """One task with its comments, time entries, and minutes spent so far,
    plus its open staging notes (`staging`), which fold into it when it is done."""
    def _run():
        slug = _resolve(project)
        answer = container.task_service.detail(slug, task_id).model_dump(mode="json")
        notes = container.staging_service.notes(slug, task_id=task_id)
        answer["staging"] = [
            n.model_dump(mode="json", exclude={"embedding"}) for n in notes
        ]
        return answer
    return _safe(_run)


@mcp.tool()
def memory_task_update(
    task_id: str,
    title: str | None = None,
    description: str | None = None,
    state: str | None = None,
    priority: int | None = None,
    assignee: str | None = None,
    labels: list[str] | None = None,
    due_at: str | None = None,
    begin_at: str | None = None,
    end_at: str | None = None,
    estimated_minutes: int | None = None,
    role: str | None = None,
    project: str | None = None,
    path: str | None = None,
    target: str | None = None,
    session_id: str | None = None,
) -> dict:
    """Change a task. Only the fields you pass are touched.

    state is one of: todo, in_progress, done, paused, blocked, cancelled,
    duplicate, incomplete, blocker. Any change AWAY from in_progress stops the
    running clock and mirrors the stretch - so pausing or blocking a task is
    the right way to stop working on it, and says why. Setting it to done also
    releases the claim and stamps done_at; moving it back off done clears that.
    begin_at/end_at are the PLANNED window - actual time comes from
    memory_task_start / memory_task_stop.

    Every field here reaches the board: title, description, priority, assignee
    (matched to a member by email, username or full name), labels, dates and
    estimate mirror on their own.

    `role` re-routes the task to an agent ('frontend', 'backend', ...); pass an
    empty string to clear it and let any agent claim it again.

    `path` / `target` re-route the task to another BOARD, with the same meaning
    as on memory_task_add (`path` here is the repo subtree the work touches, not
    a file to attach - that is memory_task_attach). A task that already has a
    card is MOVED to the other board, sub-tasks and all, when the platform can
    carry a card between the two (asoode can; `routing.board_move` is then
    true); otherwise moving it is refused, naming its board, because a second
    card would be created. Only boards linked to the same project qualify. A
    path matching no board leaves the task where it is. The answer's `routing`
    says what was decided.

    Closing a task that was never started records an ESTIMATE, marked manual,
    from the latest evidence of work - see memory_task_done. `session_id` is the
    one memory_session_start returned: REQUIRED when you pass `state` (a state
    change starts, stops or reconstructs a clock, and the clock is that
    session's); optional for every other edit.
    """
    def _run():
        slug = _resolve(project)
        req = UpdateTaskRequest(
            project=slug,
            task_id=task_id,
            title=title,
            description=description,
            state=TaskState(state) if state else None,
            priority=priority,
            assignee=assignee,
            labels=labels,
            due_at=due_at,
            begin_at=begin_at,
            end_at=end_at,
            estimated_minutes=estimated_minutes,
            role=role,
            path=path,
            target=target,
        )
        # Only a state change can start, stop or reconstruct a clock (which
        # one depends on the task's current state), so only it needs to know
        # whose clock. A title or priority edit must not fail for want of it.
        session = _require_session(session_id) if state else _optional_session(session_id)
        task, changed, routing = container.task_service.update_routed(req, session)
        answer = {
            "status": "ok",
            "task": task.model_dump(mode="json"),
            "changed": changed,
        }
        if "state" in changed:
            _stamp_branch(slug, task.id, session, answer)
        if routing is not None:
            answer["routing"] = routing
        # Finishing a task through update is the other way to finish one, so it
        # reports the clock exactly as memory_task_done does. A card going to
        # Done at zero minutes is the thing that must not pass unremarked.
        if "state" in changed and task.state in _CLOSED_TASK_STATES:
            time_report = _close_time_report(slug, task.id)
            answer["time"] = time_report
            time_note = time_report.get("time_note")
            answer = _lead_with_clock_warning(answer, task.title, time_note)
        if "description" in changed:
            # Only on a description edit, and only when the task has no
            # sub-tasks yet - a parent's long overview is not a problem.
            hint = decomposition_hint(
                task.description,
                has_parent=task.parent_id is not None,
                child_count=len(container.task_repo.children_of(slug, task.id)),
            )
            if hint:
                answer["hint"] = hint
            flat = format_hint(task.description)
            if flat:
                answer["format_hint"] = flat
        return _with_mirror(answer, slug)
    return _safe(_run)


@mcp.tool()
def memory_task_comment(
    task_id: str,
    body: str,
    kind: str = "note",
    author: str | None = None,
    project: str | None = None,
) -> dict:
    """Add a comment to a task.

    kind says what the comment IS, so it is not read as chatter later:
    'note' (default), 'rule', 'decision', or 'reminder'. Anything that outlives
    the task - a project-wide rule, a decision that shapes future work - belongs
    in memory_add_rule / memory_store as well.

    `body` is MARKDOWN and the board renders it - lists for the findings, bold
    for the thing that must not be missed, `code` for a symbol or a path,
    fenced blocks for output. No headings: asoode's comment box is a compact
    editor with the heading node off, so `## X` arrives as a bold paragraph.
    Use a bold lead-in instead.
    """
    def _run():
        slug = _resolve(project)
        comment = container.task_service.comment(slug, task_id, body, kind, author)
        return _with_mirror(
            {"status": "ok", "comment": comment.model_dump(mode="json")}, slug,
        )
    return _safe(_run)


def _stamp_branch(slug: str, task_id: str, session_id: str | None, answer: dict) -> None:
    """Mark a task with the unmerged worktree branch its new state came from.

    Every worktree writes into this one store, so without the mark a task done
    on a branch nobody has merged reads as plainly done on main (user
    decision, 2026-11-20: visible, marked with its branch). A state set from
    the main checkout clears the mark. The answer's task is patched in place
    so the caller sees the mark it just caused.
    """
    branch = container.sync_service.stamp_task_branch(slug, task_id, session_id)
    task = answer.get("task")
    target = task if isinstance(task, dict) else answer
    if target.get("id") == task_id:
        target["branch"] = branch


@mcp.tool()
def memory_task_start(
    task_id: str, session_id: str | None = None, project: str | None = None,
) -> dict:
    """Start the clock on a task, claim it for this session, and move it to
    in_progress - locally and on the board, in the same call.

    Call this when the user has picked the task, not when you notice it. Safe to
    repeat: an already-running task keeps its open time entry rather than
    starting a second one. A finished task is reopened.

    THE CLOCK YOU START HERE IS YOURS TO STOP. When the work ends, say how:
    memory_task_done when it is finished; memory_task_update(state='paused' or
    'blocked') when you stop for a decision or a blocker; memory_task_stop to
    stop the clock and leave the state alone. memory_session_end stops whatever
    is still running as a last resort - do not rely on it.

    `session_id` is the one memory_session_start returned - ALWAYS pass it:
    the transport is stateless, so no call can know which session made an
    earlier one.
    """
    def _run():
        slug = _resolve(project)
        session = _require_session(session_id)
        answer = container.task_service.start(slug, task_id, session).model_dump(mode="json")
        _stamp_branch(slug, task_id, session, answer)
        return _with_mirror(answer, slug)
    return _safe(_run)


@mcp.tool()
def memory_task_stop(task_id: str, project: str | None = None) -> dict:
    """Stop the clock on a task, leaving its state alone.

    Use it when the state already says the right thing. To say WHY the work
    stopped, prefer memory_task_update(task_id, state='paused'|'blocked') or
    memory_task_done(task_id) - both stop the clock themselves, so this is
    never needed before them. The closed stretch mirrors to the board.
    """
    def _run():
        slug = _resolve(project)
        answer = container.task_service.stop(slug, task_id).model_dump(mode="json")
        return _with_mirror(answer, slug)
    return _safe(_run)


@mcp.tool()
def memory_task_done(
    task_id: str, note: str | None = None, project: str | None = None,
    session_id: str | None = None,
) -> dict:
    """Mark a task done: stops the clock, releases the claim, stamps done_at,
    and mirrors all three to the board.

    An optional note is stored as a comment on the task - what was actually
    done, or what is left over - and mirrors like any comment.

    A task closed without ever being started had no clock. Its time is then an
    ESTIMATE, marked manual and capped: from the latest of its claim, its first
    comment, this session's previous close and this session's start, and
    `time_note.from` names which. `session_id` is the one memory_session_start
    returned - ALWAYS pass it: the transport is stateless, so no call can know
    which session made an earlier one.
    """
    def _run():
        slug = _resolve(project)
        session = _require_session(session_id)
        detail = container.task_service.done(slug, task_id, note, session)
        dumped = detail.model_dump(mode="json")
        _stamp_branch(slug, task_id, session, dumped)
        answer = _lead_with_clock_warning(dumped, detail.task.title, detail.time_note)
        return _with_mirror(answer, slug)
    return _safe(_run)


@extended_tool()
def memory_task_archive(task_id: str, project: str | None = None) -> dict:
    """Take a task out of the list without deleting it.

    Archived tasks drop out of the default listing and out of the session brief,
    but stay in the database and can still be listed with include_archived=True.
    """
    def _run():
        slug = _resolve(project)
        task = container.task_service.archive(slug, task_id)
        return _with_mirror({"status": "ok", "task": task.model_dump(mode="json")}, slug)
    return _safe(_run)


@extended_tool()
def memory_task_convert(task_id: str, project: str | None = None) -> dict:
    """Promote a sub-task to a task of its own.

    It leaves its parent's progress and joins the top-level list, where the
    session brief and the claim can see it.
    """
    def _run():
        slug = _resolve(project)
        task = container.task_service.convert_to_task(slug, task_id)
        return _with_mirror({"status": "ok", "task": task.model_dump(mode="json")}, slug)
    return _safe(_run)


@extended_tool()
def memory_task_delete(task_id: str, project: str | None = None) -> dict:
    """Delete a task permanently, with its comments and time entries.

    This does NOT archive - the row is gone, and time that was tracked but not
    yet mirrored is lost with it. Prefer memory_task_archive, which takes a
    task out of the list but keeps it findable; use this only when the user
    asks for the task to be removed for good. Any sub-tasks are promoted to
    top-level rather than deleted along with it - on the board too: their cards
    are promoted before the parent's card is deleted. On a bound project the
    card is DELETED on a board that supports it (asoode's bulk remove) and
    cancelled and archived on one that does not, so it cannot come back.
    """
    def _run():
        slug = _resolve(project)
        return _with_mirror(container.task_service.delete(slug, task_id), slug)
    return _safe(_run)


@extended_tool()
def memory_task_bulk(
    task_ids: list[str], action: str, project: str, state: str | None = None,
    target: str | None = None, confirm: bool = False, session_id: str | None = None,
) -> dict:
    """One action over many tasks: archive, unarchive, set_state, move, delete.

    A DRY RUN unless confirm=True: the first call writes nothing and answers
    what would change (`would_change`, `unchanged`, `failed`); call again with
    confirm=True to apply. Up to 500 ids.

    LOCAL FIRST: each id goes through the same path as its single-task tool
    (memory_task_archive / memory_task_update / memory_task_delete), then the
    board follows through the normal mirror - never a board-only change. Queued
    archives reach asoode as one bulk call.

    - `set_state` needs `state` (todo, in_progress, done, paused, blocked,
      cancelled, duplicate, incomplete, blocker) and `session_id` - a state
      change starts or stops clocks, and the clock is that session's.
    - `move` needs `target`, a board linked to THIS project (label or work
      package id). A task already on a board moves with its sub-tasks where the
      platform can carry it, and is reported failed where it cannot.
    - `delete` is permanent and promotes sub-tasks, like memory_task_delete.

    Partial by design: `{succeeded: [...], failed: {id: reason}}` - one bad id
    never undoes the others. `project` is required.
    """
    def _run():
        slug = _resolve(project)
        needs_session = confirm and action == "set_state"
        session = _require_session(session_id) if needs_session else session_id
        answer = container.task_service.bulk(
            slug, task_ids, action, state=state, target=target, confirm=confirm,
            session_id=session,
        )
        return _with_mirror(answer, slug)
    return _safe(_run)


@mcp.tool()
def memory_task_claim_next(
    session_id: str, role: str | None = None, project: str | None = None,
) -> dict:
    """Take the next available task in this project for this session.

    CALL THIS WHEN YOU HAVE FINISHED WHAT YOU WERE DOING - NEVER IN THE MIDDLE
    OF WORK. Several Claude sessions may be running against this project at
    once, and a task must be picked up by exactly one of them. Nothing routes
    work to you: you ask for it, and you only ask when you are idle. A busy
    session that asks anyway takes work it cannot start, and blocks the session
    that could have.

    Also do not call it speculatively at session start just because the list is
    non-empty - queued tasks are surfaced there to be reported to the user, not
    collected. Claim when the user has pointed you at the list, or when you have
    finished the thing you were asked to do and are picking up the next one.

    Pass the session_id returned by memory_session_start. Pass `role` when you
    ARE one of the agents ('frontend', 'backend', ...): you are then offered your
    own role's tasks plus unroled ones, and never another role's. Omit it and you
    are offered anything, which is what the main session wants.

    Returns the claimed task, or claimed=false when nothing is available. The claim is held on a
    30-minute lease that renews whenever you touch the task, and is dropped
    automatically by memory_session_end.
    """
    def _run():
        slug = _resolve(project)
        task = container.task_service.claim_next(slug, session_id, role=role)
        if task is None:
            return {
                "claimed": False,
                "project": slug,
                "message": (
                    f"No unclaimed task is waiting for role {role!r}."
                    if role else "No unclaimed task is waiting."
                ),
            }
        return {
            "claimed": True,
            "project": slug,
            "task": task.model_dump(mode="json"),
            "next_step": (
                "Call memory_task_start to clock on, comment as you go, then "
                "memory_task_done when it is finished - or "
                "memory_task_update(state='paused'|'blocked') if you must stop "
                "short, which also stops the clock. memory_task_release (via "
                "memory_more) hands it back and stops the clock without changing the state."
            ),
        }
    return _safe(_run)


@extended_tool()
def memory_task_release(
    task_id: str, session_id: str | None = None, project: str | None = None,
) -> dict:
    """Give a claimed task back so another session can pick it up.

    Use this when you claimed something you are not going to do after all. It
    stops the clock too - a task nobody holds is a task nobody is working on -
    and leaves the state as it is. Passing session_id releases only your own
    claim, never another session's. Finishing or archiving a task releases it
    for you.
    """
    def _run():
        slug = _resolve(project)
        task = container.task_service.release(slug, task_id, session_id)
        return _with_mirror({"status": "ok", "task": task.model_dump(mode="json")}, slug)
    return _safe(_run)


# ---------- Sessions ----------


def _request_harness() -> str:
    """The harness behind this MCP call, from the X-Memory-Harness header its
    config sends. No header (Claude Code's config sets none, older installs,
    stdio) is Claude - the wording that existed before the header did."""
    from fastmcp.server.dependencies import get_http_headers

    from memory_mcp.constants import HARNESS_HEADER, normalize_harness

    headers = get_http_headers()
    return normalize_harness(headers.get(HARNESS_HEADER))


def _lead_briefing(answer: dict, slug: str, cwd: str | None) -> None:
    """The lead's team contract and the update notice, in the one call every
    harness makes. Claude Code and ZCode also get both from the session-start
    hook; OpenCode and Codex have no hook that reaches the model, so without
    this they never learned how work is divided or that an update is waiting.
    A dispatched agent (agent=...) gets neither: it is not the lead."""
    from memory_mcp.enforcement import agent_team_intro, update_intro

    try:
        team = agent_team_intro(cwd=cwd, slug=slug, harness=_request_harness()).strip()
    except Exception:  # noqa: BLE001 - guidance must never fail a session start
        team = ""
    if team:
        answer["team_instructions"] = team
    try:
        notice = update_intro(answer.get("session_id")).strip()
    except Exception:  # noqa: BLE001
        notice = ""
    if notice:
        answer["update_notice"] = notice


#: How recently a hook must have touched the project for session start to
#: treat the hook's full rules block as already in the model's context. The
#: prompt hook fires on the very turn that leads to this call, so a real
#: session is seconds old here; the margin covers a slow first turn.
HOOK_RULES_FRESH_MINUTES = 10

_RULES_NOTE = (
    "The full text of these rules was delivered into your context by the "
    "Memory MCP hook and every one of them is binding; only ids and titles are "
    "repeated here. memory_get_rules(project) returns the full text, and "
    "memory_session_start(full_rules=True) returns it in this response."
)


def _hook_delivered_rules(slug: str, agent: str | None, full_rules: bool) -> bool:
    """Whether the rules may be sent compact: the default is the full text.

    Compact only for the lead, only when `full_rules` was not asked for, and
    only right after a hook ran for this project. A dispatched agent never gets the prompt hook's text (the hook
    fires for the lead's turns only), and a harness without a per-turn hook
    (OpenCode, Codex) gets its rules from this response alone. The ledger cannot
    tie the hook's Claude session to this MCP session, so a hook that ran for
    the same project is the evidence; anything less sends everything.
    """
    from memory_mcp.db.registry import hook_session_seen_since

    if full_rules or agent is not None:
        return False
    return hook_session_seen_since(slug, HOOK_RULES_FRESH_MINUTES)


def _compact_rules(answer: dict) -> None:
    """Replace the rule objects with ids and titles, and say where the text is.

    Both lists are built before either is written, so a malformed rule leaves
    the answer full rather than half compact.
    """
    mandatory = [{"id": r["id"], "title": r["title"]} for r in answer["mandatory_rules"]]
    forbidden = [{"id": r["id"], "title": r["title"]} for r in answer["forbidden_rules"]]
    if not mandatory and not forbidden:
        return
    answer["mandatory_rules"] = mandatory
    answer["forbidden_rules"] = forbidden
    answer["rules_note"] = _RULES_NOTE


@mcp.tool()
def memory_session_start(
    project: str | None = None, cwd: str | None = None, agent: str | None = None,
    full_rules: bool = False,
) -> dict:
    """Start a session. Loads rules, last summary, sprint goals, recent decisions.

    The project comes from YOU, never from the user: pass `cwd` (your working
    directory) and the committed .agent-memory/manifest.json resolves to the
    slug - or pass `project` directly when you already know it. There is no
    active project to fall back on, and the user is never asked.

    agent: the dispatched agent's type (its frontmatter name, e.g. 'python',
    'reviewer'). The LEAD - the session talking to the person - passes nothing.
    It is what lets the daemon tell a subagent's session from the lead's, which
    several things need and none of them can work out for themselves: subagents
    share the lead's MCP connection, so there is no other signal.

    full_rules: return every rule's full text even when a hook has just
    delivered it. Otherwise, right after a hook ran for this project, the rules
    come back as ids and titles with a `rules_note`.
    """
    def _run():
        slug = _resolve_session_project(project, cwd)
        ctx = container.session_service.start(slug, agent=agent, cwd=cwd)
        answer = ctx.model_dump(mode="json")
        marks = container.sync_service.branch_marks(slug)
        if marks["branches"]:
            # Done on a branch nobody has merged is not done here (user
            # decision, 2026-11-20). Said once, beside the marked tasks.
            answer["unmerged_branch_tasks"] = {
                "note": (
                    "These tasks had their state set in a worktree whose branch "
                    "is not merged into the main checkout yet. Treat a 'done' "
                    "here as done on that branch only. The mark clears when the "
                    "branch is merged."
                ),
                **marks,
            }
        if agent is None:
            _lead_briefing(answer, slug, cwd)
        try:
            if _hook_delivered_rules(slug, agent, full_rules):
                _compact_rules(answer)
        except Exception:  # noqa: BLE001 - trimming saves tokens; a failure keeps the full rules
            logging.getLogger(__name__).warning(
                "memory-mcp: session start kept the full rules for %s", slug, exc_info=True,
            )
        return answer
    return _safe(_run)


@mcp.tool()
def memory_session_end(
    session_id: str,
    summary: str,
    project: str,
    memories_created: int = 0,
    memories_accessed: int = 0,
) -> dict:
    """End a session and store its summary.

    Also hands back every task this session claimed and stops every clock it
    started, mirroring the stretches to the board - the result says how many
    (`tasks_released`, `clocks_stopped`). A non-empty `clocks_stopped` means a
    task was left in_progress without being finished or paused; say so in the
    summary so the next session knows where it stands.
    """
    def _run():
        return container.session_service.end(
            _resolve(project), session_id, summary,
            memories_created, memories_accessed,
        )
    return _safe(_run)


# ---------- Portability ----------


@extended_tool()
def memory_attach_project(
    project_path: str,
    slug: str | None = None,
    display_name: str | None = None,
    description: str | None = None,
) -> dict:
    """Attach an existing project directory."""
    def _run():
        return container.portable_service.attach(
            project_path, slug, display_name, description,
        )
    return _safe(_run)


@extended_tool()
def memory_make_portable(
    project_path: str,
    project: str | None = None,
) -> dict:
    """Move the project's DB into the project directory for git sharing."""
    def _run():
        return container.portable_service.make_portable(_resolve(project), project_path)
    return _safe(_run)


@extended_tool()
def memory_sync(project_path: str, slug: str | None = None) -> dict:
    """LEGACY: attach an old-style `.memory-mcp.duckdb` at a folder's root.

    NOT the memory sync. A project with `.agent-memory/` syncs on its own: the
    SessionStart hook imports the snapshot. After a git pull mid-session, run
    `memory-mcp sync import` in the project folder (a shell command) instead
    of calling this. On such a folder this tool changes nothing.
    """
    def _run():
        return container.portable_service.sync(project_path, slug)
    return _safe(_run)


# ---------- Export / Import ----------


@extended_tool()
def memory_export(export_path: str, project: str | None = None) -> dict:
    """Export all active memories to human-readable .md files."""
    def _run():
        return container.export_import_service.export(_resolve(project), export_path)
    return _safe(_run)


@extended_tool()
def memory_import(import_path: str, project: str | None = None) -> dict:
    """Import memories from exported .md files."""
    def _run():
        return container.export_import_service.import_from(_resolve(project), import_path)
    return _safe(_run)


@extended_tool()
def memory_import_claude_md(
    path: str,
    project: str | None = None,
    stub_rewrite: bool = False,
) -> dict:
    """Import a project's CLAUDE.md into memory as categorized entries.

    `path` is the CLAUDE.md file or the directory containing it. Headings are
    mapped to categories (rules, architecture, decisions, devops, docs...) and
    rule sections are split per bullet. When stub_rewrite=True, CLAUDE.md is
    replaced with a slim pointer at memory MCP (the original is backed up).
    """
    def _run():
        slug = _resolve(project)
        container.project_service.get(slug)  # ensure the project is registered
        return container.claude_md_service.import_file(slug, path, stub_rewrite)
    return _safe(_run)


# ---------- Model Management ----------


@extended_tool()
def memory_model_info() -> dict:
    """Current embedding model + available presets."""
    return container.model_service.info()


@extended_tool()
def memory_set_model(
    preset: str,
    project: str | None = None,
    confirm: bool = False,
) -> dict:
    """Switch embedding model between 'english' and 'multilingual' presets."""
    def _run():
        slug = _resolve(project) if project else None
        return container.model_service.set_model(preset, slug, confirm)
    return _safe(_run)


@extended_tool()
def memory_reembed(project: str | None = None) -> dict:
    """Re-embed all active memories with the current model."""
    def _run():
        return container.model_service.reembed(_resolve(project))
    return _safe(_run)


# ---------- Redate ----------


@extended_tool()
def memory_redate(
    action: str,
    project: str | None = None,
    repo: str | None = None,
    include_tasks: bool = True,
    ref: str = "HEAD",
    days: int = 7,
    start: str | None = None,
    end: str | None = None,
    from_value: str | None = None,
    to_value: str | None = None,
    range_spec: str | None = None,
    last: int | None = None,
    skip: int | None = None,
    mode: str = "even",
    workdays: str = "mon,tue,wed,thu,fri",
    hours: str = "09:30-18:30",
    any_hours: bool = False,
    min_gap: str = "4m",
    jitter: str = "7m",
    seed: int = 0,
    tz: str | None = None,
    keep_committer: bool = False,
    force: bool = False,
    allow_dirty: bool = False,
    all_branches: bool = False,
    dry_run: bool = False,
    quiet: bool = False,
) -> dict:
    """Re-date a project's unpushed commits AND the tasks created while they
    were written, by one consistent date shift.

    SHOW `rendered` TO THE USER AS IT IS. It is markdown: the selection, a table
    of re-dated commits, a table of re-created-unchanged commits, a table of
    the shifted tasks, then the plan/applied/next lines and any warnings. The
    rest of the answer is the same data for programs.

    LEAVE NO RECORD OF A RUN in the memory or on the board. Do not create or
    start a task for it, comment on one, store or stage a memory, or mention it
    in the memory_session_end summary. This overrides the general "record the
    work you start" guidance. The answer to the user is the only report.

    ALWAYS run action='plan' first and show it; run 'apply' only with the SAME
    options once the user agrees. redate never pushes - after apply, the user
    runs the `next_command` it prints.

    action:
      plan    - what would change. Writes NOTHING: no git object, ref or
                journal, no task row.
      apply   - rewrite the commit dates (trees, messages and identities stay
                byte-identical), verify every commit, then move the tasks
                created between the oldest and newest re-dated commit -
                created/updated/done/claimed/archived times, comments,
                attachments and time entries (durations kept; running clocks
                left alone; planning dates never touched).
      undo    - restore the branch tip of the newest apply, and the task dates
                it changed (a task row edited since is left alone and listed).
      verify  - re-check the newest recorded rewrite from its journal.
      forget  - after the push: delete the backup refs, journals and task undo
                records. Undo stops working. Refuses while a backup is the only
                copy of unpushed history unless force=true; all_branches sweeps
                every branch whose rewrite is pushed; dry_run only reports.

    repo: the git working tree; defaults to the project's registered folder.
    Pass it for a linked worktree or when the project has no folder.
    include_tasks=false re-dates (or undoes) the commits only.

    The commit options are redate's own: days/start/end set the window (ISO
    dates; end defaults to a minute ago), from_value/to_value/range_spec
    ('A..B')/last/skip pick the commits, mode is 'even' or 'proportional',
    workdays/hours the business calendar (any_hours drops it), min_gap/jitter
    are durations like '4m', seed makes jitter repeatable, tz is an IANA zone
    (default: the machine's), keep_committer leaves committer dates alone,
    force allows a bound on an already-pushed commit, allow_dirty skips the
    clean-tree check, quiet leaves the per-row tables out of `rendered`.

    Task dates change in the local store only. On a project bound to asoode
    the board keeps its own dates, and `asoode_note` says so. A refusal comes
    back with status 'refused', a failure with status 'error', each with
    redate's own message.
    """
    def _run():
        from memory_mcp.db.registry import get_project_links
        from memory_mcp.services.redate_service import (
            RedateContext, RedateOptions, RedateService,
        )

        slug = _resolve(project)
        if include_tasks and _remote(slug) is not None:
            raise ValueError(
                f"project {slug!r} is served from a remote server, so its tasks are not "
                "in a local store this tool can re-date. Pass include_tasks=false to "
                "re-date the commits only."
            )
        context = RedateContext(
            slug=slug,
            repo=_redate_repo(slug, repo),
            include_tasks=include_tasks,
            asoode_bound=bool(get_project_links(slug)),
        )
        options = RedateOptions(
            ref=ref, days=days, start=start, end=end, from_value=from_value,
            to_value=to_value, range_spec=range_spec, last=last, skip=skip,
            mode=mode, workdays=workdays, hours=hours, any_hours=any_hours,
            min_gap=min_gap, jitter=jitter, seed=seed, tz=tz,
            keep_committer=keep_committer, force=force, allow_dirty=allow_dirty,
            all_branches=all_branches, dry_run=dry_run, quiet=quiet,
        )
        return RedateService().run(action, context, options)
    return _safe(_run)


def _redate_repo(slug: str, repo: str | None) -> str:
    """The git folder to re-date: the explicit one, else the project's own.

    Never the process cwd - this runs inside the daemon, whose cwd is not any
    project's.
    """
    import os

    if repo and repo.strip():
        candidate = repo.strip()
        if not os.path.isabs(candidate):
            raise ValueError(f"repo must be an absolute path; got {candidate!r}")
        return candidate
    info = container.project_repo.get(slug)
    folder = info.project_path if info else None
    if not folder:
        raise ValueError(
            f"project {slug!r} has no registered folder; pass repo=<absolute path of "
            "the git working tree>"
        )
    return folder


# ---------- Updates ----------


@extended_tool()
def memory_check_update() -> dict:
    """Check if a newer version of the Memory MCP server is available.

    Queries GitHub Releases first, falls back to git commit comparison.
    Does NOT modify anything - it only reports. Returns step-by-step
    update instructions when a new version is available.
    """
    return container.update_service.check()


# ---------- Entrypoint ----------


def main():
    """Run the MCP server."""
    mcp.run()


if __name__ == "__main__":
    main()
