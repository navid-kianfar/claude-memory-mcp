"""One linked board as one asoode import bundle.

The live mirror sends a card's history call by call, and every call is stamped
"now" by the board. `POST /import` takes the whole board in one request and
keeps the dates it is given, so a task, its comments and its time land with the
`createdAt` / `doneAt` / `archivedAt` they really have.

CARDS THAT ALREADY EXIST ARE ADOPTED, NEVER COPIED. Each one carries its asoode
id as `id`, and asoode updates it in place and remembers the ref, so the next
run finds it by ref alone. The refs are the local ids where there is a local
row (task, comment, time entry) and the asoode id where only the board has the
thing (board, sub-project, list, label, a parent card we do not track).

AN ADOPTED RECORD IS OVERWRITTEN WHOLE. Every column asoode stores is written
from the bundle, and a card's members and labels are replaced by what it sends,
so each record STARTS FROM THE BOARD'S CURRENT VALUES and only the fields this
project already mirrors are laid over them - exactly what the live mirror would
have sent. What the board holds that cannot be read back is refused, naming the
card, rather than cleared:

- blockers and relations have no read route at all; only asoode workflows write
  them, so a sync is refused while any workflow can add one;
- a card in a season, with custom field values, or with a group member.

Only `createdAt`, `doneAt`, `archivedAt` and `doneUserRef` are kept by asoode
when omitted. A task reopened here sends `doneAt: null`; an archive is only ever
sent, never cleared, so a column someone archived on the board stays archived.

New cards are LEFT OUT. The bundle cannot carry the `externalRef` the live
mirror finds a card by, so a card created here would be invisible to it and
created a second time; the outbox creates those.
"""

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from memory_mcp.asoode_client import (
    OBJECTIVE_TO_PRIORITY, PRIORITY_TO_OBJECTIVE, STATE_TO_ORDINAL, VIEW_FULL,
)
from memory_mcp.exceptions import MemoryMCPError
from memory_mcp.models import Task
from memory_mcp.providers.asoode import (
    ROLE_LABEL_PREFIX, match_member, project_people, role_color, utc_iso,
)
from memory_mcp.providers.base import Container, Group
from memory_mcp.utils.richtext import html_to_markdown, markdown_to_html

#: The producer name asoode namespaces every ref under. It must never change:
#: a different source would not find what an earlier run adopted.
SOURCE = "claude-memory-mcp"
BUNDLE_VERSION = 1

#: ImportJobStatus (asoode packages/shared/src/dto/import.dto.ts).
JOB_SUCCEEDED = 3
JOB_FAILED = 4

#: Workflow node types that write a card's blockers or relations - the two
#: sets a bundle replaces and no route can read back.
UNREADABLE_SET_NODES = frozenset({"add_blocker", "add_relation"})

#: Outbox ops whose whole effect an adopted card's record carries: its fields,
#: state and column, role label, archive flag, promotion out of a parent, and
#: the comments and closed time the bundle sends. `move`, `attachment`,
#: `detach` and `delete` reach beyond the card and stay queued.
CARRIED_OPS = frozenset({
    "create", "update", "state", "role", "archive", "comment", "time", "parent",
})

#: The colour asoode's own label create defaults to (AsoodeClient.create_label).
DEFAULT_LABEL_COLOR = "#9e9e9e"

#: How a card is read: the full view with everything a record needs and nothing
#: it does not (comments and attachments are never adopted).
CARD_READ = {
    "view": VIEW_FULL,
    "include_description": True,
    "include_comments": False,
    "include_sub_tasks": False,
    "include_attachments": False,
    "include_time_spents": True,
    "include_votes": False,
    "include_custom_fields": True,
}

#: A card read that hits a gateway error is tried this often, waiting a little
#: longer each time.
CARD_READ_ATTEMPTS = 4
CARD_READ_BACKOFF_SECONDS = 2.0

#: Pass-through parents are read until none is missing. asoode nests one level,
#: so one round is the norm; the bound stops a malformed answer from looping.
MAX_PARENT_ROUNDS = 3


class BulkSyncRefused(MemoryMCPError):
    """The board holds something a bundle would clear and cannot carry."""


@dataclass(frozen=True)
class LocalBoard:
    """The local side of one bulk sync: the tasks with a card on the board and
    everything of theirs the bundle may carry."""

    link: Mapping
    tasks: tuple[Task, ...]
    #: local task id -> the card it has on this board
    remote_ids: Mapping[str, str]
    comments: tuple[dict, ...]
    time_entries: tuple[dict, ...]
    #: queued outbox rows of these tasks, as OutboxRepository.pending returns them
    outbox_rows: tuple[dict, ...]
    #: tasks routed to this board that have no card yet
    new_task_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RemoteBoard:
    """The board as asoode holds it right now."""

    project: Mapping
    #: the board's row in the project fetch, which carries boardTemplate and dates
    work_package: Mapping
    #: the full board fetch, for its lists and labels
    board: Mapping
    #: card id -> its full detail
    cards: Mapping[str, Mapping]


@dataclass(frozen=True)
class BulkPlan:
    """A bundle, and what to record locally once asoode has written it."""

    bundle: dict
    counts: dict
    skipped: dict
    #: (local task id, the card it adopts)
    adopted_cards: tuple[tuple[str, str], ...]
    comment_ids: tuple[str, ...]
    new_time_ids: tuple[str, ...]
    task_states: tuple[tuple[str, str], ...]
    outbox_row_ids: tuple[str, ...]
    remote_card_ids: tuple[str, ...] = field(default=())
    #: field -> how many adopted cards the bundle changes it on
    changes: Mapping[str, int] = field(default_factory=dict)


# ---------- reading the board ----------


def refuse_unreadable_sets(workflows: Sequence[Mapping], project_id: str) -> None:
    """Refuse while a workflow could have given a card blockers or relations.

    A bundle REPLACES both sets on every card it names and asoode has no route
    that reads either back, so a card that has one would lose it silently.
    Workflows are the only writer, so none that can add one means none exist.
    """
    for workflow in workflows:
        scope = workflow.get("projectId")
        if scope and scope != project_id:
            continue
        node_types = {node.get("type") for node in workflow.get("nodes") or ()}
        found = sorted(node_types & UNREADABLE_SET_NODES)
        if found:
            raise BulkSyncRefused(
                f"asoode workflow {workflow.get('title')!r} can add {', '.join(found)} "
                "to cards. A bulk sync replaces a card's blockers and relations and "
                "asoode cannot read them back, so it would clear them. Use the live "
                "mirror for this board."
            )


def read_remote_board(client, link: Mapping, card_ids: Sequence[str]) -> RemoteBoard:
    """Read the project, the board and every card the bundle will name.

    Each card is read on its own because the board fetch leaves out archived
    cards, `doneAt` and closed time. A card's parent that is not among them is
    read too: it has to be in the bundle for the card to keep its place.
    """
    project_id = link["remote_project_id"]
    package_id = link["remote_work_package_id"]
    project = client.fetch_project(project_id) or {}
    work_package = next(
        (wp for wp in project.get("workPackages") or () if wp.get("id") == package_id),
        None,
    )
    if work_package is None:
        raise BulkSyncRefused(
            f"board {package_id} is not in asoode project {project_id} any more"
        )
    board = client.fetch_work_package(package_id) or {}
    cards: dict[str, Mapping] = {}
    wanted = list(dict.fromkeys(card_ids))
    for _ in range(MAX_PARENT_ROUNDS):
        for card_id in wanted:
            cards[card_id] = _read_card(client, card_id)
        parents = {
            card.get("parentId") for card in cards.values()
            if card and card.get("parentId")
        }
        wanted = sorted(parents - set(cards))
        if not wanted:
            break
    return RemoteBoard(project=project, work_package=work_package, board=board, cards=cards)


def _read_card(client, card_id: str) -> Mapping:
    """A card's detail, or {} when the board no longer has it.

    A bulk sync reads every card in a row, and one gateway hiccup in hundreds
    of reads must not fail the whole plan: a transient error is retried a few
    times, then raised.
    """
    from memory_mcp.asoode_client import AsoodeNotFoundError, AsoodeTransientError

    for attempt in range(1, CARD_READ_ATTEMPTS + 1):
        try:
            return client.task_detail(card_id, **CARD_READ) or {}
        except AsoodeNotFoundError:
            return {}
        except AsoodeTransientError:
            if attempt == CARD_READ_ATTEMPTS:
                raise
            time.sleep(CARD_READ_BACKOFF_SECONDS * attempt)
    return {}


# ---------- building the bundle ----------


class _Builder:
    """Accumulates one bundle. Not reused: one instance per plan."""

    def __init__(self, local: LocalBoard, remote: RemoteBoard) -> None:
        self.local = local
        self.remote = remote
        self.package_id = local.link["remote_work_package_id"]
        self.people = project_people(remote.project)
        self.email_by_id = {p["id"]: p["email"] for p in self.people if p.get("email")}
        self.users: dict[str, str] = {}
        self.labels = {
            label["id"]: label for label in remote.board.get("labels") or () if label.get("id")
        }
        self.label_by_title = {
            (label.get("title") or "").strip().lower(): label_id
            for label_id, label in self.labels.items()
        }
        self.new_labels: dict[str, dict] = {}
        self.lists = [item for item in remote.board.get("lists") or () if item.get("id")]
        self.state_lists, _ = build_state_list_map_from(self.lists)
        self.skipped: dict[str, list] = {
            "comments_mirrored_without_id": [],
            "time_without_remote_id": [],
            "time_running": [],
            "time_remote_missing": [],
            "new_tasks_left_out": list(local.new_task_ids),
            "cards_missing": [],
            "cards_on_other_board": [],
            "archived_on_board_only": [],
        }

    # --- people and labels ---

    def user_ref(self, record_id: str, email: str | None = None) -> str:
        """A users[] ref for an asoode account, matched there by email."""
        address = email or self.email_by_id.get(record_id)
        if not address:
            raise BulkSyncRefused(
                f"asoode user {record_id} is on a card but not readable as a project "
                "member, so the card's members cannot be sent back unchanged"
            )
        self.users[record_id] = address
        return record_id

    def label_ref(self, title: str) -> str:
        """The ref of the board label with this title, adding it when absent."""
        key = title.strip().lower()
        label_id = self.label_by_title.get(key)
        if label_id:
            return label_id
        ref = f"label:{key}"
        if ref not in self.new_labels:
            color = (
                role_color(title[len(ROLE_LABEL_PREFIX):])
                if title.startswith(ROLE_LABEL_PREFIX) else DEFAULT_LABEL_COLOR
            )
            self.new_labels[ref] = {"ref": ref, "title": title.strip(), "color": color,
                                    "darkColor": False}
        return ref

    # --- the card record ---

    def card_record(self, ref: str, card: Mapping) -> dict:
        """A card exactly as the board holds it, adopted by its id."""
        card_id = card["id"]
        if card.get("seasonId"):
            raise BulkSyncRefused(
                f"card {card_id} is in a season; a bulk sync does not carry seasons yet"
            )
        if card.get("customFieldValues"):
            raise BulkSyncRefused(
                f"card {card_id} has custom field values; a bulk sync does not "
                "carry custom fields yet"
            )
        member_refs = []
        for member in card.get("members") or ():
            if member.get("isGroup"):
                raise BulkSyncRefused(
                    f"card {card_id} has a group as a member, which a bundle cannot name"
                )
            member_refs.append(self.user_ref(member["recordId"]))
        record: dict = {
            "ref": ref,
            "id": card_id,
            "title": card.get("title") or "",
            "description": card.get("description") or "",
            "order": card.get("order") or 0,
            "state": card.get("state") or STATE_TO_ORDINAL["todo"],
            "objectiveValue": card.get("objectiveValue") or 1,
            "estimatedTime": card.get("estimatedTime") or 0,
            "watching": bool(card.get("watching")),
            "restricted": bool(card.get("restricted")),
            "votePaused": bool(card.get("votePaused")),
            "votePrivate": bool(card.get("votePrivate")),
            "memberRefs": member_refs,
            "labelRefs": self._card_labels(card),
        }
        for key in ("beginReminder", "endReminder", "voteNecessity"):
            if card.get(key) is not None:
                record[key] = card[key]
        for key in ("dueAt", "beginAt", "endAt"):
            if card.get(key):
                record[key] = card[key]
        if card.get("geoLocation"):
            record["geoLocation"] = card["geoLocation"]
        return record

    def _card_labels(self, card: Mapping) -> list[str]:
        refs = [label["labelId"] for label in card.get("labels") or () if label.get("labelId")]
        unknown = [ref for ref in refs if ref not in self.labels]
        if unknown:
            raise BulkSyncRefused(
                f"card {card['id']} carries label(s) {', '.join(unknown)} the board "
                "fetch does not list, so they could not be sent back"
            )
        return refs

    def overlay(self, record: dict, card: Mapping, task: Task) -> None:
        """Lay over the card what this project owns, as the live mirror would."""
        record["title"] = task.title
        local_description = (task.description or "").strip()
        if html_to_markdown(card.get("description")).strip() != local_description:
            record["description"] = markdown_to_html(task.description or "")
        if OBJECTIVE_TO_PRIORITY.get(record["objectiveValue"]) != task.priority:
            record["objectiveValue"] = PRIORITY_TO_OBJECTIVE.get(int(task.priority or 0), 1)
        for local_key, remote_key in (
            ("due_at", "dueAt"), ("begin_at", "beginAt"), ("end_at", "endAt"),
        ):
            value = getattr(task, local_key)
            if value is not None:
                record[remote_key] = utc_iso(value)
        if task.estimated_minutes is not None:
            record["estimatedTime"] = int(task.estimated_minutes)
        state = task.state.value
        record["state"] = STATE_TO_ORDINAL[state]
        if task.created_at is not None:
            record["createdAt"] = utc_iso(task.created_at)
        if task.done_at is not None:
            record["doneAt"] = utc_iso(task.done_at)
        elif card.get("doneAt") and state != "done":
            record["doneAt"] = None
        # An archive is sent, never taken back: a card archived on the board
        # while its task is live here was archived there on purpose (a cleared
        # column), and un-archiving it would put finished work back on view.
        if task.archived_at is not None:
            record["archivedAt"] = utc_iso(task.archived_at)
        elif card.get("archivedAt"):
            self.skipped["archived_on_board_only"].append(task.id)
        record["memberRefs"] = self._members(record["memberRefs"], task)
        record["labelRefs"] = self._labels(record["labelRefs"], task)

    def _pending_payloads(self, task_id: str, key: str) -> list[dict]:
        return [
            row.get("payload") or {} for row in self.local.outbox_rows
            if row["task_id"] == task_id and row["op"] == "update"
            and key in ((row.get("payload") or {}).get("changed") or ())
        ]

    def _members(self, member_refs: list[str], task: Task) -> list[str]:
        """The board's members, less an assignee replaced here, plus the local one."""
        wanted = match_member(self.people, task.assignee) if task.assignee else None
        removed = {
            match_member(self.people, payload.get("assignee_before"))
            for payload in self._pending_payloads(task.id, "assignee")
            if payload.get("assignee_before")
        }
        removed.discard(wanted)
        kept = [ref for ref in member_refs if ref not in removed]
        if wanted and wanted not in kept:
            kept.append(self.user_ref(wanted))
        return kept

    def _labels(self, label_refs: list[str], task: Task) -> list[str]:
        """The board's labels with the local ones applied the way sync_labels and
        set_role_label apply them: local labels added, labels removed here
        taken off, and exactly one role label - the task's own."""
        local = {
            title.strip().lower(): title.strip() for title in task.labels
            if title and title.strip() and not title.startswith(ROLE_LABEL_PREFIX)
        }
        removed = {
            title.strip().lower()
            for payload in self._pending_payloads(task.id, "labels")
            for title in payload.get("labels_before") or ()
            if title and not title.startswith(ROLE_LABEL_PREFIX)
        } - set(local)
        role_title = f"{ROLE_LABEL_PREFIX}{task.role}" if task.role else None
        kept = []
        for ref in label_refs:
            title = (self.labels.get(ref, {}).get("title") or "").strip()
            if title.lower() in removed:
                continue
            if title.startswith(ROLE_LABEL_PREFIX) and title != role_title:
                continue
            kept.append(ref)
        for title in (*local.values(), *((role_title,) if role_title else ())):
            ref = self.label_ref(title)
            if ref not in kept:
                kept.append(ref)
        return kept

    def target_list(self, card: Mapping, task: Task | None) -> str:
        """The column a card ends up in: its state's column, else where it is."""
        if task is not None:
            mapped = self.state_lists.get(task.state.value)
            if mapped:
                return mapped
        return card.get("listId") or ""


def build_state_list_map_from(lists: Sequence[Mapping]) -> tuple[dict[str, str], str | None]:
    """build_state_list_map over a raw board fetch's lists."""
    from memory_mcp.services.task_bridge import build_state_list_map

    container = Container(
        id="", title="",
        groups=tuple(Group(id=item["id"], title=item.get("title") or "") for item in lists),
    )
    return build_state_list_map(container)


def comment_message(comment: Mapping) -> str:
    """A comment as the live mirror posts it."""
    from memory_mcp.services.task_bridge import _comment_text

    return markdown_to_html(_comment_text(dict(comment)), allow_headings=False)


def build_plan(local: LocalBoard, remote: RemoteBoard) -> BulkPlan:
    """The bundle for one board, and the local bookkeeping it implies."""
    builder = _Builder(local, remote)
    tasks_by_list: dict[str, list[dict]] = {item["id"]: [] for item in builder.lists}
    ref_by_card: dict[str, str] = {}
    adopted: list[Task] = []

    for task in local.tasks:
        card_id = local.remote_ids[task.id]
        card = remote.cards.get(card_id) or {}
        if not card.get("id"):
            builder.skipped["cards_missing"].append(task.id)
            continue
        if card.get("packageId") and card["packageId"] != builder.package_id:
            builder.skipped["cards_on_other_board"].append(task.id)
            continue
        ref_by_card[card_id] = task.id
        adopted.append(task)
    # Parent cards nobody here tracks travel unchanged, under their own ids.
    for card_id, card in remote.cards.items():
        if card.get("id") and card_id not in ref_by_card and card.get("packageId") in (
            None, builder.package_id,
        ):
            ref_by_card[card_id] = card_id

    promoted = {
        row["task_id"] for row in local.outbox_rows
        if row["op"] == "parent" and (row.get("payload") or {}).get("parent_id") is None
    }
    task_by_id = {task.id: task for task in adopted}
    comments_by_task = _group(local.comments)
    time_by_task = _group(local.time_entries)
    comment_ids: list[str] = []
    new_time_ids: list[str] = []
    changes: dict[str, int] = {}

    for card_id, ref in ref_by_card.items():
        card = remote.cards[card_id]
        task = task_by_id.get(ref)
        record = builder.card_record(ref, card)
        if task is not None:
            before = dict(record)
            builder.overlay(record, card, task)
            _count_changes(changes, before, record)
        parent_id = card.get("parentId")
        if parent_id and ref not in promoted:
            parent_ref = ref_by_card.get(parent_id)
            if parent_ref is None:
                raise BulkSyncRefused(
                    f"card {card_id}'s parent {parent_id} could not be read, so it "
                    "would be taken out of its parent"
                )
            record["parentRef"] = parent_ref
        if task is not None:
            comments = _new_comments(builder, comments_by_task.get(task.id, ()))
            if comments:
                record["comments"] = comments
                comment_ids.extend(item["ref"] for item in comments)
            spents, sent_new = _time_spents(builder, card, time_by_task.get(task.id, ()))
            if spents:
                record["timeSpents"] = spents
                new_time_ids.extend(sent_new)
        list_id = builder.target_list(card, task)
        if list_id != card.get("listId"):
            changes["list"] = changes.get("list", 0) + 1
        if list_id not in tasks_by_list:
            raise BulkSyncRefused(f"card {card_id} sits in list {list_id}, not on this board")
        tasks_by_list[list_id].append(record)

    carried_rows = tuple(
        row["id"] for row in local.outbox_rows
        if row["task_id"] in task_by_id and row["op"] in CARRIED_OPS
    )
    bundle = _bundle(builder, tasks_by_list)
    return BulkPlan(
        bundle=bundle,
        counts=bundle_counts(bundle),
        skipped=dict(builder.skipped),
        changes=changes,
        adopted_cards=tuple((task.id, local.remote_ids[task.id]) for task in adopted),
        comment_ids=tuple(comment_ids),
        new_time_ids=tuple(new_time_ids),
        task_states=tuple((task.id, task.state.value) for task in adopted),
        outbox_row_ids=carried_rows,
        remote_card_ids=tuple(ref_by_card),
    )


def _count_changes(changes: dict[str, int], before: Mapping, after: Mapping) -> None:
    """Tally the fields the overlay changed on one card, for the dry run."""
    for key in sorted(set(before) | set(after)):
        if (key in after) != (key in before) or not _same(before.get(key), after.get(key)):
            changes[key] = changes.get(key, 0) + 1


def _same(left, right) -> bool:
    """Equal, reading two ISO instants as the instants they name."""
    if left == right:
        return True
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    try:
        return datetime.fromisoformat(left) == datetime.fromisoformat(right)
    except ValueError:
        return False


def _group(rows: Sequence[Mapping]) -> dict[str, list[Mapping]]:
    grouped: dict[str, list[Mapping]] = {}
    for row in rows:
        grouped.setdefault(row["task_id"], []).append(row)
    return grouped


def _new_comments(builder: _Builder, comments: Sequence[Mapping]) -> list[dict]:
    """Comments never sent. A sent one has no asoode id to adopt it by, so it
    is left out - naming it would post it again."""
    out = []
    for comment in comments:
        if comment.get("mirrored_at") is not None:
            builder.skipped["comments_mirrored_without_id"].append(comment["id"])
            continue
        item = {"ref": comment["id"], "message": comment_message(comment)}
        if comment.get("created_at") is not None:
            item["createdAt"] = utc_iso(comment["created_at"])
        out.append(item)
    return out


def _time_spents(
    builder: _Builder, card: Mapping, entries: Sequence[Mapping],
) -> tuple[list[dict], list[str]]:
    """The card's time entries: ours the board holds are adopted, closed ones
    never sent go in as new, running ones wait for their end."""
    on_card = {item["id"]: item for item in card.get("timeSpents") or () if item.get("id")}
    out: list[dict] = []
    new_ids: list[str] = []
    for entry in entries:
        if entry.get("end_at") is None:
            builder.skipped["time_running"].append(entry["id"])
            continue
        remote_id = entry.get("remote_id")
        if remote_id:
            spent = on_card.get(remote_id)
            if spent is None:
                builder.skipped["time_remote_missing"].append(entry["id"])
                continue
            member = spent.get("member") or {}
            out.append({
                "ref": entry["id"],
                "id": remote_id,
                "userRef": builder.user_ref(spent["userId"], member.get("email")),
                "begin": utc_iso(entry["begin_at"]),
                "end": utc_iso(entry["end_at"]),
                "manual": bool(spent.get("manual")),
            })
            continue
        if entry.get("mirrored_at") is not None:
            builder.skipped["time_without_remote_id"].append(entry["id"])
            continue
        out.append({
            "ref": entry["id"],
            "begin": utc_iso(entry["begin_at"]),
            "end": utc_iso(entry["end_at"]),
            "manual": bool(entry.get("manual")),
        })
        new_ids.append(entry["id"])
    return out, new_ids


def _sub_projects(project: Mapping, sub_project_id: str | None) -> list[dict]:
    """The folder chain a board sits in, root first, each adopted unchanged.

    A board's folder is written from `subProjectRef`, so leaving it out would
    move the board to the project root."""
    if not sub_project_id:
        return []
    by_id = {item["id"]: item for item in project.get("subProjects") or () if item.get("id")}
    chain = []
    current = sub_project_id
    while current:
        item = by_id.get(current)
        if item is None:
            raise BulkSyncRefused(
                f"the board's folder {current} is not readable in the project, so "
                "the board would be moved out of it"
            )
        if any(entry["id"] == current for entry in chain):
            raise BulkSyncRefused(f"the board's folder chain loops at {current}")
        record = {
            "ref": item["id"], "id": item["id"], "title": item.get("title") or "",
            "description": item.get("description") or "", "order": item.get("order") or 0,
        }
        if item.get("parentId"):
            record["parentRef"] = item["parentId"]
        chain.append(record)
        current = item.get("parentId")
    return list(reversed(chain))


def _bundle(builder: _Builder, tasks_by_list: Mapping[str, list[dict]]) -> dict:
    remote = builder.remote
    project = remote.project
    work_package = remote.work_package
    sub_projects = _sub_projects(project, work_package.get("subProjectId"))
    board: dict = {
        "ref": work_package["id"],
        "id": work_package["id"],
        "title": work_package.get("title") or "",
        "description": work_package.get("description") or "",
        "order": work_package.get("order") or 0,
        "color": work_package.get("color") or "",
        "darkColor": bool(work_package.get("darkColor")),
        "labels": [
            {"ref": label_id, "id": label_id, "title": label.get("title") or "",
             "color": label.get("color") or "", "darkColor": bool(label.get("darkColor"))}
            for label_id, label in builder.labels.items()
        ] + list(builder.new_labels.values()),
        "lists": [
            {"ref": item["id"], "id": item["id"], "title": item.get("title") or "",
             "order": item.get("order") or 0, "color": item.get("color") or "",
             "darkColor": bool(item.get("darkColor")),
             "tasks": tasks_by_list.get(item["id"], [])}
            for item in builder.lists
        ],
    }
    if work_package.get("boardTemplate") is not None:
        board["boardTemplate"] = work_package["boardTemplate"]
    if sub_projects:
        board["subProjectRef"] = sub_projects[-1]["ref"]
    for key in ("beginAt", "endAt", "actualBeginAt", "actualEndAt"):
        if work_package.get(key):
            board[key] = work_package[key]
    bundle_project: dict = {
        "ref": project["id"],
        "title": project.get("title") or "",
        "description": project.get("description") or "",
        "complex": bool(project.get("complex")),
        "workPackages": [board],
    }
    if project.get("template") is not None:
        bundle_project["template"] = project["template"]
    if sub_projects:
        bundle_project["subProjects"] = sub_projects
    return {
        "version": BUNDLE_VERSION,
        "source": SOURCE,
        "target": {"projectId": project["id"]},
        "users": [{"ref": ref, "email": email} for ref, email in builder.users.items()],
        "projects": [bundle_project],
    }


def bundle_counts(bundle: Mapping) -> dict:
    """What a bundle carries, adopted and new told apart."""
    project = bundle["projects"][0]
    board = project["workPackages"][0]
    tasks = [task for item in board["lists"] for task in item["tasks"]]
    comments = [comment for task in tasks for comment in task.get("comments") or ()]
    spents = [spent for task in tasks for spent in task.get("timeSpents") or ()]
    return {
        "users": len(bundle.get("users") or ()),
        "sub_projects": len(project.get("subProjects") or ()),
        "lists": len(board["lists"]),
        "labels": len(board["labels"]),
        "labels_new": sum(1 for label in board["labels"] if "id" not in label),
        "tasks": len(tasks),
        "comments_new": len(comments),
        "time_adopted": sum(1 for spent in spents if "id" in spent),
        "time_new": sum(1 for spent in spents if "id" not in spent),
    }


def issue_summary(issues: Sequence[Mapping]) -> list[dict]:
    """asoode's issues as {code, path, ref, message}, nothing else."""
    return [
        {key: issue.get(key) for key in ("code", "path", "ref", "message") if issue.get(key)}
        for issue in issues
    ]

