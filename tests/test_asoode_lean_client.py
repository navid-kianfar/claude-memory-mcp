"""asoode's lean read options as the client puts them on the wire.

The options are additive (2026-11-26): no body means the old full answer, and a
server that predates them refuses them as a validation error. These pin the
request bodies, the one-retry fallback and that the client remembers it, over
an HTTP mock transport. Whether the deployed server agrees is the live check's
job, not this file's.
"""

import json

import httpx
import pytest

from memory_mcp.asoode_client import (
    SUMMARY_IDS_MAX, AsoodeAuthError, AsoodeClient, AsoodeError,
)


def _ok(data):
    return httpx.Response(201, json={"status": 2, "data": data})


def _validation_envelope():
    return httpx.Response(201, json={"status": 7, "message": "property view should not exist"})


@pytest.fixture
def wire(monkeypatch):
    """Every request the client sends, answered by `wire.answer(path, body)`."""

    class Wire:
        def __init__(self):
            self.requests: list[tuple[str, dict]] = []
            self.answer = lambda path, body: _ok({"id": "x"})

        def handle(self, request):
            body = json.loads(request.content or b"{}")
            self.requests.append((request.url.path, body))
            return self.answer(request.url.path, body)

    state = Wire()
    transport = httpx.MockTransport(state.handle)
    real_init = httpx.Client.__init__

    def patched(self, *a, **kw):
        kw["transport"] = transport
        real_init(self, *a, **kw)

    monkeypatch.setattr(httpx.Client, "__init__", patched)
    return state


@pytest.fixture
def client():
    return AsoodeClient("https://api.test", "asoode_pat_test")


def _old_server(path, body):
    """A server that predates the lean options: any of them is a 400."""
    if body and set(body) - {"updatedSince", "states", "take", "skip"}:
        return httpx.Response(400, json={"message": ["property view should not exist"]})
    return _ok({"id": "full", "labels": [{"id": "l1", "title": "a", "color": "#fff"}]})


class TestTheBody:
    def test_task_detail_maps_snake_case_options_to_camel_case(self, wire, client):
        client.task_detail(
            "t1", view="full", include_attachments=True, include_comments=False,
            comments_take=5, include_time_spents=False, sub_tasks_view="summary",
        )
        path, body = wire.requests[0]
        assert path == "/tasks/t1/detail"
        assert body == {
            "view": "full", "includeAttachments": True, "includeComments": False,
            "commentsTake": 5, "includeTimeSpents": False, "subTasksView": "summary",
        }

    def test_no_options_sends_the_old_empty_body(self, wire, client):
        client.task_detail("t1")
        client.fetch_work_package("wp1")
        assert [body for _, body in wire.requests] == [{}, {}]

    def test_fetch_work_package_maps_its_options(self, wire, client):
        client.fetch_work_package("wp1", view="summary", states=[1, 2], list_id="l1")
        path, body = wire.requests[0]
        assert path == "/work-packages/fetch/wp1"
        assert body == {"view": "summary", "states": [1, 2], "listId": "l1"}

    def test_an_unknown_option_never_reaches_the_wire(self, wire, client):
        with pytest.raises(TypeError, match="include_atachments"):
            client.task_detail("t1", include_atachments=True)
        assert wire.requests == []

    def test_kartabl_adds_the_view_to_its_filters(self, wire, client):
        client.kartabl(view="summary", updatedSince="2026-11-26T00:00:00Z", take=None)
        assert wire.requests[0] == (
            "/tasks/kartabl", {"updatedSince": "2026-11-26T00:00:00Z", "view": "summary"},
        )


class TestTheFallback:
    def test_a_400_is_retried_once_without_the_options(self, wire, client):
        wire.answer = _old_server
        detail = client.task_detail("t1", view="full", include_attachments=True)

        assert detail["id"] == "full"
        assert [body for _, body in wire.requests] == [
            {"view": "full", "includeAttachments": True}, {},
        ]

    def test_the_client_remembers_and_stops_asking(self, wire, client):
        wire.answer = _old_server
        client.task_detail("t1", view="full")
        client.fetch_work_package("wp1", view="summary")
        client.task_detail("t2", include_attachments=True)

        assert [body for _, body in wire.requests] == [{"view": "full"}, {}, {}, {}]

    def test_a_validation_envelope_counts_as_a_refusal(self, wire, client):
        answers = iter([_validation_envelope(), _ok({"id": "full"})])
        wire.answer = lambda path, body: next(answers)

        assert client.fetch_work_package("wp1", view="summary") == {"id": "full"}
        assert [body for _, body in wire.requests] == [{"view": "summary"}, {}]

    def test_a_422_counts_as_a_refusal(self, wire, client):
        answers = iter([httpx.Response(422, text="bad"), _ok({"id": "full"})])
        wire.answer = lambda path, body: next(answers)
        assert client.task_detail("t1", view="summary") == {"id": "full"}

    def test_kartabl_keeps_its_filters_on_the_retry(self, wire, client):
        wire.answer = _old_server
        client.kartabl(view="summary", updatedSince="s", take=10)
        assert [body for _, body in wire.requests] == [
            {"updatedSince": "s", "take": 10, "view": "summary"},
            {"updatedSince": "s", "take": 10},
        ]

    @pytest.mark.parametrize("response", [
        httpx.Response(404, text="nope"),
        httpx.Response(201, json={"status": 3}),
    ])
    def test_other_failures_are_not_retried(self, wire, client, response):
        wire.answer = lambda path, body: response
        with pytest.raises(AsoodeError):
            client.task_detail("t1", view="full")
        assert len(wire.requests) == 1

    def test_auth_failure_is_not_retried(self, wire, client):
        wire.answer = lambda path, body: httpx.Response(401)
        with pytest.raises(AsoodeAuthError):
            client.task_detail("t1", view="full")
        assert len(wire.requests) == 1

    def test_a_retry_that_fails_too_raises(self, wire, client):
        wire.answer = lambda path, body: httpx.Response(400, text="bad")
        with pytest.raises(AsoodeError):
            client.task_detail("t1", view="full")
        assert len(wire.requests) == 2

    def test_a_server_that_accepts_keeps_getting_lean_requests(self, wire, client):
        client.task_detail("t1", view="full")
        client.task_detail("t2", view="full")
        assert [body for _, body in wire.requests] == [{"view": "full"}, {"view": "full"}]


class TestTasksSummary:
    def test_it_posts_ids_and_reads_tasks_and_missing(self, wire, client):
        wire.answer = lambda path, body: _ok({
            "tasks": [{"id": i, "title": i} for i in body["ids"][:-1]],
            "missing": body["ids"][-1:],
        })
        out = client.tasks_summary(["a", "b", "c"])

        assert wire.requests == [("/tasks/summary", {"ids": ["a", "b", "c"]})]
        assert [t["id"] for t in out["tasks"]] == ["a", "b"]
        assert out["missing"] == ["c"]

    def test_include_description_is_sent_only_when_asked(self, wire, client):
        wire.answer = lambda path, body: _ok({"tasks": [], "missing": []})
        client.tasks_summary(["a"], include_description=True)
        assert wire.requests[0][1] == {"ids": ["a"], "includeDescription": True}

    def test_ids_are_chunked_at_the_server_cap_in_order(self, wire, client):
        wire.answer = lambda path, body: _ok({
            "tasks": [{"id": i} for i in body["ids"]], "missing": [],
        })
        ids = [f"t{n}" for n in range(SUMMARY_IDS_MAX * 2 + 1)]
        out = client.tasks_summary(ids)

        assert [len(body["ids"]) for _, body in wire.requests] == [
            SUMMARY_IDS_MAX, SUMMARY_IDS_MAX, 1,
        ]
        assert [t["id"] for t in out["tasks"]] == ids

    def test_no_ids_sends_nothing(self, wire, client):
        assert client.tasks_summary([]) == {"tasks": [], "missing": []}
        assert wire.requests == []

    def test_an_answer_missing_its_keys_reads_as_empty(self, wire, client):
        wire.answer = lambda path, body: _ok({})
        assert client.tasks_summary(["a"]) == {"tasks": [], "missing": []}
