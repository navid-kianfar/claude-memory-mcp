"""Which lean view each asoode provider call site asks for, and that it still
works on the answer it gets back.

Two servers stand behind every test: one that honours the options (keys the
flags exclude are LEFT OUT, the board summary drops label colours) and one that
predates them and answers in full whatever was asked. A call site must work on
both. The last class drives the real client over an HTTP mock to prove the
fallback reaches the provider intact.
"""

import json
from datetime import datetime, timezone

import httpx
import pytest

from memory_mcp.asoode_client import AsoodeClient
from memory_mcp.providers import AsoodeProvider
from tests.providers.test_asoode_provider import FakeAsoodeClient

BARE_DETAIL = {
    "view": "full",
    "include_description": False,
    "include_comments": False,
    "include_sub_tasks": False,
    "include_attachments": False,
    "include_time_spents": False,
    "include_votes": False,
    "include_custom_fields": False,
}


class LeanFake(FakeAsoodeClient):
    """Adds the reads the lean call sites reach that the shared fake lacks."""

    def __init__(self):
        super().__init__()
        self.project_reads: list[str] = []
        self.attachments_removed: list[str] = []
        self.members_added: list[tuple[str, str]] = []

    def fetch_project(self, project_id):
        self.project_reads.append(project_id)
        return {"id": project_id, "members": [
            {"recordId": "u1", "user": {"username": "navid", "email": "n@x.test"}},
        ]}

    def remove_attachment(self, attachment_id):
        self.attachments_removed.append(attachment_id)

    def add_task_member(self, task_id, record_id, is_group=False):
        self.members_added.append((task_id, record_id))


class OldServerFake(LeanFake):
    """An asoode that predates the options: the full payload, every time."""

    def fetch_work_package(self, package_id, **options):
        self.board_reads.append((package_id, options))
        return self.boards.get(package_id)

    def task_detail(self, task_id, **options):
        self.detail_reads.append((task_id, options))
        return self.tasks[task_id]


@pytest.fixture(params=[LeanFake, OldServerFake], ids=["lean", "old-server"])
def provider(request):
    return AsoodeProvider(request.param())


@pytest.fixture
def board(provider):
    space = provider.create_space("S")
    return provider.create_container("B", space_id=space.id)


@pytest.fixture
def card(provider, board):
    return provider.create_task(board.id, board.groups[0].id, "Card")


def _stretch(**overrides):
    item = {"id": "s1", "begin": "2026-09-15T15:13:32.070Z",
            "end": "2026-09-15T15:39:41.527Z", "manual": False}
    item.update(overrides)
    return item


class TestRemoveAttachment:
    def test_it_reads_attachments_only(self, provider, card):
        client = provider.client
        client.tasks[card.id]["attachments"] = [{"id": "a1", "title": "Log.txt"}]
        client.tasks[card.id]["timeSpents"] = [_stretch()]

        provider.remove_attachment(card.id, "log.txt")

        assert client.detail_reads[-1] == (
            card.id, {**BARE_DETAIL, "include_attachments": True},
        )
        assert client.attachments_removed == ["a1"]

    def test_a_card_without_attachments_removes_nothing(self, provider, card):
        provider.remove_attachment(card.id, "log.txt")
        assert provider.client.attachments_removed == []


class TestTimeEntries:
    def test_it_reads_time_spents_only(self, provider, card):
        client = provider.client
        client.tasks[card.id]["timeSpents"] = [_stretch()]
        client.tasks[card.id]["attachments"] = [{"id": "a1", "title": "x"}]

        (entry,) = provider.time_entries(card.id)

        assert client.detail_reads[-1] == (
            card.id, {**BARE_DETAIL, "include_time_spents": True},
        )
        assert entry.begin == datetime(2026, 9, 15, 15, 13, 32, 70000, tzinfo=timezone.utc)

    def test_a_detail_without_the_key_is_no_entries(self, provider, card):
        assert provider.time_entries(card.id) == ()


class TestRoleLabel:
    def test_board_summary_and_a_bare_detail(self, provider, board, card):
        client = provider.client
        provider.set_role_label(card.id, board.id, "backend")

        assert client.board_reads[-1] == (board.id, {"view": "summary"})
        assert client.detail_reads[-1] == (card.id, BARE_DETAIL)
        assert {l["title"] for l in client.tasks[card.id]["labels"]} == {"agent:backend"}

    def test_an_existing_board_label_is_reused_from_the_summary(self, provider, board, card):
        client = provider.client
        other = provider.create_task(board.id, board.groups[0].id, "Other")
        provider.set_role_label(other.id, board.id, "backend")
        created = len(client.labels_created)

        provider.set_role_label(card.id, board.id, "backend")

        assert len(client.labels_created) == created, "created a duplicate label"

    def test_swapping_reads_the_task_labels_from_the_bare_detail(self, provider, board, card):
        provider.set_role_label(card.id, board.id, "backend")
        provider.set_role_label(card.id, board.id, "frontend")
        titles = {l["title"] for l in provider.client.tasks[card.id]["labels"]}
        assert titles == {"agent:frontend"}

    def test_the_colour_plan_keeps_the_full_board(self, provider, board):
        client = provider.client
        client.create_label(board.id, "agent:backend", "#000000")

        (item,) = provider.role_label_plan(board.id)

        assert client.board_reads[-1] == (board.id, {})
        assert item["from"] == "#000000"


class TestSyncLabels:
    def test_titles_resolve_on_the_board_summary(self, provider, board, card):
        client = provider.client
        client.create_label(board.id, "bug")
        created = len(client.labels_created)

        provider.sync_labels(card.id, board.id, ["Bug"], [])

        assert client.board_reads[-1] == (board.id, {"view": "summary"})
        assert len(client.labels_created) == created
        assert [l["title"] for l in client.tasks[card.id]["labels"]] == ["bug"]


class TestMembers:
    def test_the_project_id_comes_from_the_board_summary(self, provider, board, card):
        client = provider.client
        provider.set_assignee(card.id, board.id, "navid")

        assert client.board_reads[-1] == (board.id, {"view": "summary"})
        assert client.project_reads == [board.space_id]
        assert client.members_added == [(card.id, "u1")]


class TestFetchContainerStaysFull:
    def test_no_options_are_sent(self, provider, board):
        provider.client.board_reads.clear()
        provider.fetch_container(board.id, with_tasks=True)
        assert provider.client.board_reads == [(board.id, {})]


class TestThroughTheRealClient:
    """The provider over AsoodeClient against an HTTP mock of an old server."""

    @pytest.fixture
    def wire(self, monkeypatch):
        requests: list[tuple[str, dict]] = []

        def handle(request):
            body = json.loads(request.content or b"{}")
            requests.append((request.url.path, body))
            if body:
                return httpx.Response(400, json={"message": ["property view should not exist"]})
            return httpx.Response(201, json={"status": 2, "data": {
                "id": "t1", "timeSpents": [_stretch()],
                "attachments": [{"id": "a1", "title": "log.txt"}],
            }})

        transport = httpx.MockTransport(handle)
        real_init = httpx.Client.__init__

        def patched(self, *a, **kw):
            kw["transport"] = transport
            real_init(self, *a, **kw)

        monkeypatch.setattr(httpx.Client, "__init__", patched)
        return requests

    def test_the_fallback_answer_serves_every_detail_reader(self, wire):
        provider = AsoodeProvider(AsoodeClient("https://api.test", "asoode_pat_test"))

        (entry,) = provider.time_entries("t1")
        provider.remove_attachment("t1", "log.txt")

        assert entry.id == "s1"
        detail_bodies = [body for path, body in wire if path == "/tasks/t1/detail"]
        # One refused lean read, its plain retry, then plain only.
        assert detail_bodies[0]["includeTimeSpents"] is True
        assert detail_bodies[1:] == [{}, {}]
        assert ("/tasks/attachment/a1/remove", {}) in wire
