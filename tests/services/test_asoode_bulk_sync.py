"""One linked board as one asoode import.

An adopted record is overwritten whole on asoode's side - every column, and a
card's members and labels replaced - so the danger is a bundle that is right
about what this project owns and silently wrong about everything else. These
tests pin that the bundle starts from the board, lays only our fields over it,
carries our dates in UTC, picks exactly the comments and time that were never
sent, and that an applied import is recorded so the outbox sends none of it
again.
"""

import copy
from datetime import datetime, timezone

import pytest

from memory_mcp.asoode_client import AsoodeNotFoundError
from memory_mcp.container import container
from memory_mcp.db.connection import connect
from memory_mcp.db.registry import get_default_project_link, set_sync_pause, upsert_project_link
from memory_mcp.models import CreateTaskRequest, TaskState, UpdateTaskRequest
from memory_mcp.repositories import OutboxRepository
from memory_mcp.services.asoode_bulk import SOURCE, BulkSyncRefused
from memory_mcp.services.task_bridge import SyncPausedError, TaskBridge
from memory_mcp.services.task_service import TaskService

SLUG = "bulk-sync-test"
ME, OTHER = "u-me", "u-other"
ME_EMAIL, OTHER_EMAIL = "me@example.com", "other@example.com"

PROJECT = {
    "id": "p1", "title": "AchaSoft", "description": "", "template": 0, "complex": True,
    "members": [
        {"recordId": ME, "isGroup": False,
         "member": {"id": ME, "email": ME_EMAIL, "firstName": "Me", "lastName": "Self"}},
        {"recordId": OTHER, "isGroup": False,
         "member": {"id": OTHER, "email": OTHER_EMAIL, "firstName": "Other", "lastName": "Person"}},
    ],
    "subProjects": [
        {"id": "sp-root", "title": "Clients", "description": "", "parentId": None, "order": 1},
        {"id": "sp-ai", "title": "AI", "description": "", "parentId": "sp-root", "order": 6},
    ],
    "workPackages": [
        {"id": "wp1", "subProjectId": "sp-ai", "title": "Board", "description": "the board",
         "order": 74, "color": "#4caf50", "darkColor": False, "boardTemplate": 5,
         "beginAt": None, "endAt": None, "archivedAt": None},
    ],
}

BOARD = {
    "id": "wp1",
    "lists": [
        {"id": "l-todo", "title": "To Do", "order": 1, "color": "#fbb900"},
        {"id": "l-prog", "title": "In Progress", "order": 2, "color": "#59a8ef"},
        {"id": "l-done", "title": "Done", "order": 3, "color": "#4caf50"},
    ],
    "labels": [
        {"id": "lb-bridge", "title": "bridge", "color": "#9e9e9e", "darkColor": False},
        {"id": "lb-human", "title": "human-only", "color": "#f44336", "darkColor": False},
        {"id": "lb-role-old", "title": "agent:backend", "color": "#f44336", "darkColor": False},
    ],
}


def _card(card_id, **fields):
    card = {
        "id": card_id, "packageId": "wp1", "listId": "l-todo", "parentId": "",
        "seasonId": "", "title": "Board title", "description": "<p>board text</p>",
        "order": 3, "state": 1, "objectiveValue": 1, "estimatedTime": 0,
        "beginReminder": 1, "endReminder": 1, "voteNecessity": 1,
        "watching": False, "restricted": True, "votePaused": False, "votePrivate": False,
        "geoLocation": "", "members": [], "labels": [], "timeSpents": [],
        "customFieldValues": [],
    }
    card.update(fields)
    return card


def _label(label_id):
    return {"labelId": label_id}


def _member(record_id, is_group=False):
    return {"recordId": record_id, "isGroup": is_group}


class FakeImportClient:
    """asoode's read routes and import routes, in dictionaries."""

    def __init__(self, cards, *, workflows=(), validation=None, job_status=3):
        self.cards = {card["id"]: card for card in cards}
        self.workflows = list(workflows)
        self.validation = validation
        self.job_status = job_status
        self.validated: list[dict] = []
        self.imported: list[dict] = []

    def fetch_project(self, project_id):
        return copy.deepcopy(PROJECT)

    def fetch_work_package(self, package_id, **options):
        return copy.deepcopy(BOARD)

    def task_detail(self, task_id, **options):
        if task_id not in self.cards:
            raise AsoodeNotFoundError(f"asoode /tasks/{task_id}/detail: not found", status=3)
        return copy.deepcopy(self.cards[task_id])

    def list_workflows(self):
        return self.workflows

    def import_validate(self, bundle):
        self.validated.append(bundle)
        return self.validation or {
            "valid": True, "counts": {"tasks": 1}, "errors": [], "warnings": [],
            "adoptedRefs": 1, "existingRefs": 0,
        }

    def import_start(self, bundle):
        self.imported.append(bundle)
        return {"id": "job-1", "status": 1, "phase": "queued"}

    def import_job(self, job_id):
        tasks = _tasks(self.imported[-1])
        spents = [s for t in tasks for s in t.get("timeSpents") or ()]
        return {
            "id": job_id, "status": self.job_status, "phase": "finished",
            "error": "boom" if self.job_status == 4 else None,
            "result": {
                "counts": {"tasks": len(tasks)},
                "refs": {
                    "task": {t["ref"]: t["id"] for t in tasks},
                    "timeSpent": {s["ref"]: s.get("id") or f"ts-new-{s['ref']}" for s in spents},
                },
                "warnings": [],
            },
        }


class AsoodeStub:
    """The provider a link routes to: only its name and client matter here."""

    name = "asoode"

    def __init__(self, client):
        self.client = client


@pytest.fixture
def link():
    container.project_service.init_project(SLUG, "Bulk Sync Test")
    upsert_project_link(
        SLUG, base_url="https://api.asoode.com", remote_project_id="p1",
        remote_work_package_id="wp1", label="Board", is_default=True,
        default_list_id="l-todo",
        state_list_map={"todo": "l-todo", "in_progress": "l-prog", "done": "l-done"},
    )
    return get_default_project_link(SLUG)


def _stack(client):
    outbox = OutboxRepository()
    tasks = TaskService(
        container.task_repo, container.provenance_repo, container.project_repo,
        container.session_repo, outbox_repo=outbox,
    )
    bridge = TaskBridge(container.project_service, tasks, AsoodeStub(client), outbox_repo=outbox)
    bridge.bulk_poll_seconds = 0
    return tasks, bridge, outbox


def _adopt(outbox, link, task, card_id, state="todo"):
    outbox.remember(SLUG, task.id, link["id"], card_id, state)


def _sql(sql, params):
    with connect(SLUG) as conn:
        conn.execute(sql, params)


def _tasks(bundle):
    board = bundle["projects"][0]["workPackages"][0]
    return [task for item in board["lists"] for task in item["tasks"]]


def _record(bundle, ref):
    return next(task for task in _tasks(bundle) if task["ref"] == ref)


def _list_of(bundle, ref):
    board = bundle["projects"][0]["workPackages"][0]
    return next(item["id"] for item in board["lists"] if any(t["ref"] == ref for t in item["tasks"]))


def _utc(naive):
    return naive.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class TestTheCardStartsFromTheBoard:
    def test_board_only_members_labels_and_columns_survive_the_overlay(self, link):
        client = FakeImportClient([_card(
            "c1", members=[_member(OTHER)], labels=[_label("lb-human"), _label("lb-role-old")],
            dueAt="2026-09-30T14:00:00.000Z", geoLocation="35.7,51.4",
        )])
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(
            project=SLUG, title="Local title", labels=["bridge"], assignee=ME_EMAIL,
            role="python", priority=2,
        ))
        tasks.set_state(SLUG, task.id, TaskState.IN_PROGRESS)
        _adopt(outbox, link, task, "c1")

        result = bridge.bulk_sync(SLUG)

        bundle = client.validated[-1]
        record = _record(bundle, task.id)
        assert record["id"] == "c1"
        assert record["title"] == "Local title"
        assert record["state"] == 2 and _list_of(bundle, task.id) == "l-prog"
        assert record["objectiveValue"] == 4
        assert set(record["memberRefs"]) == {OTHER, ME}, "the board's member stays"
        assert "lb-human" in record["labelRefs"], "a label only the board has stays"
        assert "lb-bridge" in record["labelRefs"]
        assert "lb-role-old" not in record["labelRefs"], "one role label: the task's own"
        assert "label:agent:python" in record["labelRefs"]
        assert record["dueAt"] == "2026-09-30T14:00:00.000Z", "a date we do not hold is kept"
        assert record["geoLocation"] == "35.7,51.4" and record["restricted"] is True
        assert record["order"] == 3 and record["beginReminder"] == 1
        assert {u["email"] for u in bundle["users"]} == {ME_EMAIL, OTHER_EMAIL}
        assert result["applied"] is False and client.imported == []

    def test_the_bundle_names_the_project_by_target_and_adopts_the_board_tree(self, link):
        client = FakeImportClient([_card("c1")])
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(project=SLUG, title="T"))
        _adopt(outbox, link, task, "c1")

        bridge.bulk_sync(SLUG)

        bundle = client.validated[-1]
        project = bundle["projects"][0]
        board = project["workPackages"][0]
        assert bundle["source"] == SOURCE and bundle["target"] == {"projectId": "p1"}
        assert "id" not in project, "the target project is never adopted by id"
        assert [sp["id"] for sp in project["subProjects"]] == ["sp-root", "sp-ai"]
        assert project["subProjects"][1]["parentRef"] == "sp-root"
        assert board["id"] == "wp1" and board["subProjectRef"] == "sp-ai"
        assert board["boardTemplate"] == 5 and board["order"] == 74
        assert {item["id"] for item in board["lists"]} == {"l-todo", "l-prog", "l-done"}
        assert {label["id"] for label in board["labels"]} == {"lb-bridge", "lb-human", "lb-role-old"}

    def test_an_unchanged_description_is_sent_back_as_the_board_holds_it(self, link):
        client = FakeImportClient([_card("c1", description="<p><strong>board</strong> text</p>")])
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(project=SLUG, title="T", description="**board** text"))
        _adopt(outbox, link, task, "c1")

        bridge.bulk_sync(SLUG)

        record = _record(client.validated[-1], task.id)
        assert record["description"] == "<p><strong>board</strong> text</p>"
        assert "description" not in bridge.bulk_sync(SLUG)["card_changes"]

    def test_a_label_and_an_assignee_removed_here_are_taken_off(self, link):
        client = FakeImportClient([_card(
            "c1", members=[_member(OTHER)], labels=[_label("lb-bridge"), _label("lb-human")],
        )])
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(
            project=SLUG, title="T", labels=["bridge"], assignee=OTHER_EMAIL,
        ))
        _adopt(outbox, link, task, "c1")
        tasks.update(UpdateTaskRequest(
            project=SLUG, task_id=task.id, labels=[], assignee=ME_EMAIL,
        ))

        bridge.bulk_sync(SLUG)

        record = _record(client.validated[-1], task.id)
        assert record["labelRefs"] == ["lb-human"]
        assert record["memberRefs"] == [ME]


class TestDates:
    def test_local_timestamps_go_out_as_utc(self, link):
        client = FakeImportClient([_card("c1", doneAt="2026-10-13T18:31:33.587Z")])
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(project=SLUG, title="T"))
        tasks.set_state(SLUG, task.id, TaskState.DONE)
        created, done = datetime(2026, 3, 1, 10, 0, 0), datetime(2026, 3, 2, 17, 30, 5)
        _sql("UPDATE tasks SET created_at = ?, done_at = ? WHERE id = ?", [created, done, task.id])
        _adopt(outbox, link, task, "c1", "done")

        bridge.bulk_sync(SLUG)

        record = _record(client.validated[-1], task.id)
        assert record["createdAt"] == _utc(created)
        assert record["doneAt"] == _utc(done)
        assert record["createdAt"].endswith("Z")

    def test_a_task_reopened_here_clears_the_cards_done_date(self, link):
        client = FakeImportClient([_card("c1", state=3, doneAt="2026-10-13T18:31:33.587Z")])
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(project=SLUG, title="T"))
        _adopt(outbox, link, task, "c1")

        bridge.bulk_sync(SLUG)

        record = _record(client.validated[-1], task.id)
        assert "doneAt" in record and record["doneAt"] is None
        assert record["state"] == 1

    def test_a_card_archived_only_on_the_board_stays_archived(self, link):
        client = FakeImportClient([_card("c1", archivedAt="2026-11-11T14:17:52.293Z")])
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(project=SLUG, title="T"))
        _adopt(outbox, link, task, "c1")

        result = bridge.bulk_sync(SLUG)

        assert "archivedAt" not in _record(client.validated[-1], task.id)
        assert result["skipped"]["archived_on_board_only"] == 1

    def test_a_task_archived_here_sends_its_archive_date(self, link):
        client = FakeImportClient([_card("c1")])
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(project=SLUG, title="T"))
        tasks.archive(SLUG, task.id)
        archived = datetime(2026, 4, 1, 8, 0, 0)
        _sql("UPDATE tasks SET archived_at = ? WHERE id = ?", [archived, task.id])
        _adopt(outbox, link, task, "c1")

        bridge.bulk_sync(SLUG)

        assert _record(client.validated[-1], task.id)["archivedAt"] == _utc(archived)


class TestWhatGoesIn:
    def test_only_comments_never_sent_go_in(self, link):
        client = FakeImportClient([_card("c1")])
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(project=SLUG, title="T"))
        _adopt(outbox, link, task, "c1")
        sent = tasks.comment(SLUG, task.id, "already on the board")
        unsent = tasks.comment(SLUG, task.id, "not yet", kind="decision", author="python")
        outbox.mark_comment_mirrored(SLUG, sent.id)
        written = datetime(2026, 5, 5, 9, 15, 0)
        _sql("UPDATE task_comments SET created_at = ? WHERE id = ?", [written, unsent.id])

        result = bridge.bulk_sync(SLUG)

        (comment,) = _record(client.validated[-1], task.id)["comments"]
        assert comment["ref"] == unsent.id
        assert comment["createdAt"] == _utc(written)
        assert "[decision]" in comment["message"] and "python" in comment["message"]
        assert result["skipped"]["comments_mirrored_without_id"] == 1

    def test_time_is_adopted_left_out_or_sent_as_new_by_what_we_know(self, link):
        client = FakeImportClient([_card("c1", timeSpents=[{
            "id": "ts-board", "userId": OTHER, "manual": False,
            "begin": "2026-06-01T08:00:00.000Z", "end": "2026-06-01T09:00:00.000Z",
            "member": {"email": OTHER_EMAIL},
        }])])
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(project=SLUG, title="T"))
        _adopt(outbox, link, task, "c1")
        rows = (
            ("e-adopt", datetime(2026, 6, 1, 11), datetime(2026, 6, 1, 12), "2026-06-01", "ts-board"),
            ("e-sent", datetime(2026, 6, 2, 11), datetime(2026, 6, 2, 12), "2026-06-02", None),
            ("e-new", datetime(2026, 6, 3, 11), datetime(2026, 6, 3, 12), None, None),
            ("e-running", datetime(2026, 6, 4, 11), None, None, None),
        )
        for entry_id, begin, end, mirrored, remote_id in rows:
            _sql(
                "INSERT INTO task_time_entries (id, task_id, begin_at, end_at, manual, "
                "mirrored_at, remote_id) VALUES (?, ?, ?, ?, TRUE, ?, ?)",
                [entry_id, task.id, begin, end, mirrored, remote_id],
            )

        result = bridge.bulk_sync(SLUG)

        spents = {s["ref"]: s for s in _record(client.validated[-1], task.id)["timeSpents"]}
        assert set(spents) == {"e-adopt", "e-new"}
        assert spents["e-adopt"]["id"] == "ts-board"
        assert spents["e-adopt"]["userRef"] == OTHER, "the stretch stays its owner's"
        assert spents["e-adopt"]["manual"] is False
        assert "id" not in spents["e-new"]
        assert spents["e-new"]["begin"] == _utc(datetime(2026, 6, 3, 11))
        assert result["skipped"]["time_without_remote_id"] == 1
        assert result["skipped"]["time_running"] == 1

    def test_a_task_with_no_card_is_left_to_the_live_mirror(self, link):
        client = FakeImportClient([_card("c1")])
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(project=SLUG, title="On the board"))
        tasks.create(CreateTaskRequest(project=SLUG, title="Not yet"))
        _adopt(outbox, link, task, "c1")

        result = bridge.bulk_sync(SLUG)

        assert [t["ref"] for t in _tasks(client.validated[-1])] == [task.id]
        assert result["skipped"]["new_tasks_left_out"] == 1

    def test_task_ids_narrow_the_sync_and_a_parent_card_travels_unchanged(self, link):
        client = FakeImportClient([
            _card("c1", parentId="c-parent"),
            _card("c2"),
            _card("c-parent", title="Board-only parent", members=[_member(OTHER)]),
        ])
        tasks, bridge, outbox = _stack(client)
        child = tasks.create(CreateTaskRequest(project=SLUG, title="Child"))
        other = tasks.create(CreateTaskRequest(project=SLUG, title="Other"))
        _adopt(outbox, link, child, "c1")
        _adopt(outbox, link, other, "c2")

        bridge.bulk_sync(SLUG, task_ids=[child.id])

        bundle = client.validated[-1]
        assert {t["ref"] for t in _tasks(bundle)} == {child.id, "c-parent"}
        assert _record(bundle, child.id)["parentRef"] == "c-parent"
        parent = _record(bundle, "c-parent")
        assert parent["title"] == "Board-only parent" and parent["memberRefs"] == [OTHER]


class TestRefusals:
    @pytest.mark.parametrize("card", [
        _card("c1", seasonId="season-1"),
        _card("c1", customFieldValues=[{"fieldId": "f1", "value": "x"}]),
        _card("c1", members=[_member("group-1", is_group=True)]),
        _card("c1", members=[_member("stranger")]),
    ], ids=["season", "custom-field", "group-member", "unknown-member"])
    def test_what_a_bundle_would_clear_is_refused(self, link, card):
        client = FakeImportClient([card])
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(project=SLUG, title="T"))
        _adopt(outbox, link, task, "c1")

        with pytest.raises(BulkSyncRefused):
            bridge.bulk_sync(SLUG)
        assert client.validated == []

    def test_a_workflow_that_can_add_blockers_refuses_the_sync(self, link):
        client = FakeImportClient([_card("c1")], workflows=[{
            "title": "Block on review", "projectId": "p1",
            "nodes": [{"type": "trigger"}, {"type": "add_blocker"}],
        }])
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(project=SLUG, title="T"))
        _adopt(outbox, link, task, "c1")

        with pytest.raises(BulkSyncRefused, match="blocker"):
            bridge.bulk_sync(SLUG)

    def test_a_paused_project_is_refused_before_anything_is_read(self, link):
        client = FakeImportClient([_card("c1")])
        _, bridge, _ = _stack(client)
        set_sync_pause(SLUG, {"since": "2026-01-01T00:00:00+00:00", "until": None,
                              "reason": "test"})

        with pytest.raises(SyncPausedError):
            bridge.bulk_sync(SLUG, apply=True)
        assert client.validated == [] and client.imported == []


class TestApply:
    def _seeded(self, link, **client_args):
        client = FakeImportClient([_card("c1")], **client_args)
        tasks, bridge, outbox = _stack(client)
        task = tasks.create(CreateTaskRequest(project=SLUG, title="T"))
        _adopt(outbox, link, task, "c1")
        comment = tasks.comment(SLUG, task.id, "unsent")
        _sql(
            "INSERT INTO task_time_entries (id, task_id, begin_at, end_at, manual) "
            "VALUES ('e-new', ?, ?, ?, FALSE)",
            [task.id, datetime(2026, 6, 3, 11), datetime(2026, 6, 3, 12)],
        )
        tasks.set_state(SLUG, task.id, TaskState.IN_PROGRESS)
        outbox.enqueue(SLUG, task.id, "attachment", {})
        return client, bridge, outbox, task, comment

    def _comment_mirrored(self, comment_id):
        with connect(SLUG) as conn:
            return conn.execute(
                "SELECT mirrored_at FROM task_comments WHERE id = ?", [comment_id],
            ).fetchone()[0]

    def _entry(self, entry_id):
        with connect(SLUG) as conn:
            return conn.execute(
                "SELECT mirrored_at, remote_id FROM task_time_entries WHERE id = ?", [entry_id],
            ).fetchone()

    def test_an_applied_import_is_recorded_so_the_outbox_sends_none_of_it(self, link):
        client, bridge, outbox, task, comment = self._seeded(link)
        ops_before = {row["op"] for row in outbox.pending(SLUG, 100)}
        assert {"create", "comment", "attachment"} <= ops_before

        result = bridge.bulk_sync(SLUG, apply=True)

        assert result["applied"] is True and len(client.imported) == 1
        assert self._comment_mirrored(comment.id) is not None
        mirrored_at, remote_id = self._entry("e-new")
        assert mirrored_at is not None and remote_id == "ts-new-e-new"
        assert outbox.last_pushed_state(SLUG, task.id, link["id"]) == "in_progress"
        assert [row["op"] for row in outbox.pending(SLUG, 100)] == ["attachment"], (
            "only what the bundle could not carry stays queued"
        )
        assert outbox.unmirrored_comments(SLUG, task.id) == []
        assert outbox.unmirrored_time(SLUG, task.id) == []

    def test_validation_errors_refuse_the_import_and_record_nothing(self, link):
        client, bridge, outbox, task, comment = self._seeded(link, validation={
            "valid": False, "counts": {}, "warnings": [],
            "errors": [{"code": "ADOPT_WRONG_PARENT", "path": "projects[0].workPackages[0]"
                        ".lists[1].tasks[0].id", "message": "elsewhere"}],
        })
        depth = outbox.depth(SLUG)

        result = bridge.bulk_sync(SLUG, apply=True)

        assert result["applied"] is False and client.imported == []
        assert result["errors"][0]["code"] == "ADOPT_WRONG_PARENT"
        assert self._comment_mirrored(comment.id) is None
        assert outbox.depth(SLUG) == depth

    def test_a_failed_job_records_nothing(self, link):
        client, bridge, outbox, task, comment = self._seeded(link, job_status=4)
        depth = outbox.depth(SLUG)

        result = bridge.bulk_sync(SLUG, apply=True)

        assert result["applied"] is False and result["reason"] == "boom"
        assert self._comment_mirrored(comment.id) is None
        assert self._entry("e-new") == (None, None)
        assert outbox.depth(SLUG) == depth


class TestEntryPoints:
    """The route, the MCP tool and the CLI all reach the one bridge method."""

    def test_the_route_passes_the_path_slug_and_a_checked_body(self, monkeypatch):
        from memory_mcp.web import routes

        calls = []
        monkeypatch.setattr(
            routes.container.task_bridge, "bulk_sync",
            lambda slug, **kwargs: calls.append((slug, kwargs)) or {"ok": True},
        )

        routes._asoode_bulk_sync(
            {"slug": SLUG}, {"link_id": 3, "task_ids": ["t1"], "apply": True}, {},
        )
        routes._asoode_bulk_sync({"slug": SLUG}, {"apply": "yes"}, {})

        assert calls == [
            (SLUG, {"link_id": 3, "task_ids": ["t1"], "apply": True}),
            (SLUG, {"link_id": None, "task_ids": None, "apply": False}),
        ], "only a literal true applies"

    @pytest.mark.parametrize("body", [{"link_id": "3"}, {"link_id": True}, {"task_ids": "t1"}])
    def test_the_route_refuses_a_malformed_body(self, body):
        from memory_mcp.web import routes

        with pytest.raises(ValueError):
            routes._asoode_bulk_sync({"slug": SLUG}, body, {})

    def test_the_route_is_registered(self):
        from memory_mcp.web import routes

        paths = {(r.path, tuple(sorted(r.methods or ()))) for r in routes.build_routes()
                 if hasattr(r, "methods")}
        assert ("/api/projects/{slug}/asoode/bulk-sync", ("POST",)) in paths

    async def test_the_tool_is_in_the_extended_tier(self):
        from memory_mcp.server import mcp  # noqa: F401 - importing registers the tools
        from memory_mcp.tool_tiers import CORE_TOOLS, extended

        names = {tool.name for tool in await extended.list_tools()}
        assert "memory_asoode_bulk_sync" in names
        assert "memory_asoode_bulk_sync" not in CORE_TOOLS

    def test_the_tool_needs_a_named_project(self):
        from memory_mcp.server import memory_asoode_bulk_sync

        result = memory_asoode_bulk_sync(project="")
        assert "error" in result

    def test_the_cli_asks_the_daemon_and_never_opens_the_database(self, monkeypatch, capsys):
        from memory_mcp import asoode_cli, daemon_client

        sent = []

        def fake_call(path, method="GET", payload=None, timeout=60.0):
            sent.append((path, method, payload, timeout))
            return {"board": "Board", "work_package_id": "wp1", "applied": False,
                    "bundle_counts": {"tasks": 1}, "valid": True, "adopted_refs": 1,
                    "existing_refs": 0, "errors": [], "warnings": [], "skipped": {}}

        monkeypatch.setattr(daemon_client, "call", fake_call)

        asoode_cli.main(["bulk-sync", SLUG, "--task", "t1", "--link", "3"])

        assert sent == [(
            f"/api/projects/{SLUG}/asoode/bulk-sync", "POST",
            {"link_id": 3, "task_ids": ["t1"], "apply": False},
            asoode_cli.BULK_SYNC_TIMEOUT_SECONDS,
        )]
        assert "dry run" in capsys.readouterr().out
