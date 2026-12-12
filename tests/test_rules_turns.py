"""The per-turn rules block: full when the session may not hold it, compact otherwise.

Driven through the hook route the prompt and session-start scripts call, so
what is asserted is exactly what a harness would inject.
"""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from memory_mcp import enforcement
from memory_mcp.container import container
from memory_mcp.models import StoreMemoryRequest, UpdateMemoryRequest

SLUG = "turns"
FULL_MARKER = "Binding rules for project"
COMPACT_MARKER = "were given earlier in this session"


@pytest.fixture
def repo(tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    container.project_service.init_project(SLUG, "Turns", project_path=str(folder))
    # The rules cache is process-wide and keyed by slug; start from this
    # test's own store.
    container.rules_service.invalidate(SLUG)
    return folder


def _add_rule(category: str, title: str, content: str):
    request = StoreMemoryRequest(
        project=SLUG, category=category, title=title, content=content,
        priority=2, source="user",
    )
    return container.memory_service.store(request)


@pytest.fixture
def rules(repo):
    return (
        _add_rule("mandatory_rules", "Always write tests", "Body of the testing rule."),
        _add_rule("mandatory_rules", "Name the project", "Body of the naming rule."),
        _add_rule("forbidden_rules", "Never touch CLAUDE.md", "Body of the file rule."),
    )


@pytest.fixture
def http():
    from memory_mcp.web.routes import build_routes

    with TestClient(Starlette(routes=build_routes())) as client:
        yield client


def _get(http, repo, mode="rules", session_id="sess-1"):
    params = {"cwd": str(repo), "mode": mode}
    if session_id is not None:
        params["session_id"] = session_id
    response = http.get("/api/hook/rules", params=params)
    assert response.status_code == 200
    return response.text


def _is_full(text: str) -> bool:
    return FULL_MARKER in text and "Body of the testing rule." in text


def _is_compact(text: str) -> bool:
    return COMPACT_MARKER in text and "Body of the testing rule." not in text


class TestFullThenCompact:
    def test_the_first_turn_is_full_and_the_second_compact(self, http, repo, rules):
        first = _get(http, repo)
        second = _get(http, repo)

        assert _is_full(first)
        assert _is_compact(second)

    def test_the_compact_block_names_every_rule_and_the_product_labels(
        self, http, repo, rules,
    ):
        _get(http, repo)
        compact = _get(http, repo)

        for rule in rules:
            assert f"  - {rule.title}" in compact
        assert "MANDATORY (must always do):" in compact
        assert "FORBIDDEN (must never do):" in compact
        assert "memory_get_rules" in compact
        assert "stop and tell the user" in compact
        assert "TASK TEXT IS MARKDOWN." in compact
        assert "WRITE LIKE A PERSON, POLITELY." in compact
        assert "CODE COMMENTS EXPLAIN THE CODE." in compact
        assert "WORKING STATE GOES TO STAGING." in compact

    def test_the_full_block_carries_each_product_line_with_its_label(
        self, http, repo, rules,
    ):
        full = _get(http, repo)

        assert enforcement._TASK_TEXT_LINE in full
        assert enforcement._TASK_TEXT_LINE.startswith(enforcement._TASK_TEXT_LABEL)
        assert enforcement._STAGING_LINE.startswith(enforcement._STAGING_LABEL)

    def test_the_compact_block_is_much_smaller(self, http, repo, rules):
        full = _get(http, repo)
        compact = _get(http, repo)

        assert len(compact) < len(full) / 2

    def test_sessions_are_tracked_apart(self, http, repo, rules):
        _get(http, repo, session_id="a")

        assert _is_full(_get(http, repo, session_id="b"))
        assert _is_compact(_get(http, repo, session_id="a"))


class TestBackToFull:
    def test_a_session_start_makes_the_next_turn_full(self, http, repo, rules):
        _get(http, repo)
        _get(http, repo, mode="intro")

        assert _is_full(_get(http, repo))
        assert _is_compact(_get(http, repo))

    def test_a_changed_rule_makes_the_next_turn_full(self, http, repo, rules):
        _get(http, repo)
        assert _is_compact(_get(http, repo))
        update = UpdateMemoryRequest(
            project=SLUG, memory_id=rules[0].id, content="Changed body.",
        )
        container.memory_service.update(update)

        after = _get(http, repo)

        assert FULL_MARKER in after
        assert "Changed body." in after

    def test_a_new_rule_makes_the_next_turn_full(self, http, repo, rules):
        _get(http, repo)
        _add_rule("forbidden_rules", "Never force push", "Body of the push rule.")

        after = _get(http, repo)

        assert FULL_MARKER in after
        assert "Body of the push rule." in after

    def test_the_full_block_returns_after_the_refresh_interval(self, http, repo, rules):
        assert _is_full(_get(http, repo))
        compacts = [
            _get(http, repo) for _ in range(enforcement.RULES_FULL_REFRESH_TURNS)
        ]

        assert all(_is_compact(text) for text in compacts)
        assert _is_full(_get(http, repo))
        assert _is_compact(_get(http, repo))

    def test_no_session_id_is_always_full(self, http, repo, rules):
        first = _get(http, repo, session_id=None)
        second = _get(http, repo, session_id=None)

        assert _is_full(first)
        assert _is_full(second)

    def test_a_forgotten_ledger_means_full(self, http, repo, rules):
        """A daemon restart loses the ledger; the next turn must be full."""
        _get(http, repo)
        enforcement._rules_turns.clear()

        assert _is_full(_get(http, repo))

    def test_a_broken_compact_path_falls_back_to_full(
        self, http, repo, rules, monkeypatch,
    ):
        _get(http, repo)

        def broken(*_args, **_kwargs):
            raise RuntimeError("compact renderer failed")

        monkeypatch.setattr(enforcement, "format_compact_rules_block", broken)

        assert _is_full(_get(http, repo))


class TestUnchangedPaths:
    def test_the_full_block_matches_the_cli_text(self, http, repo, rules):
        """The first turn is exactly what the session-less path renders."""
        expected = enforcement.rules_text_for_project(SLUG, cwd=str(repo))

        assert _get(http, repo, session_id=None) == expected

    def test_a_project_without_rules_keeps_its_product_lines(self, http, repo):
        _get(http, repo)
        second = _get(http, repo)

        assert enforcement._TASK_TEXT_LINE in second
        assert enforcement._STAGING_LINE in second

    def test_the_ledger_is_bounded(self):
        ledger = enforcement._RulesTurnLedger(max_sessions=2)
        for session in ("a", "b", "c"):
            ledger.record_full(session, "fp")

        assert ledger.needs_full("a", "fp")
        assert not ledger.needs_full("c", "fp")
