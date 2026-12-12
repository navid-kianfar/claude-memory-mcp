"""memory_session_start sends the rules in full unless a hook has just done so.

A hook that touched the project moments ago means the prompt hook's full rules
block is already in the lead's context; anything less, and the response carries
the full text, because some harnesses get their rules from nowhere else.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from memory_mcp import server
from memory_mcp.container import container
from memory_mcp.db import registry
from memory_mcp.models import StoreMemoryRequest

SLUG = "start-rules"
OTHER_SLUG = "start-rules-other"
HOOK_SESSION = "claude-session-1"


def _add_rule(category: str, title: str, content: str) -> None:
    request = StoreMemoryRequest(
        project=SLUG, category=category, title=title, content=content,
        priority=2, source="user",
    )
    container.memory_service.store(request)


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "repo"
    folder.mkdir()
    container.project_service.init_project(SLUG, "Start rules", project_path=str(folder))
    container.rules_service.invalidate(SLUG)
    _add_rule("mandatory_rules", "Always write tests", "Body of the testing rule.")
    _add_rule("forbidden_rules", "Never touch CLAUDE.md", "Body of the file rule.")
    return SLUG


def _hook_touch(slug: str, minutes_ago: float = 0) -> None:
    registry.touch_client_session(HOOK_SESSION, slug=slug, cwd="/repo")
    if not minutes_ago:
        return
    seen = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    with registry.registry_conn() as conn:
        conn.execute(
            "UPDATE client_sessions SET last_seen = ? WHERE session_id = ?",
            (seen.isoformat(), HOOK_SESSION),
        )


def _start(**kwargs) -> dict:
    answer = server.memory_session_start(project=SLUG, **kwargs)
    assert "error" not in answer, answer
    server.memory_session_end(answer["session_id"], "t", project=SLUG)
    return answer


def _assert_full(answer: dict) -> None:
    assert "rules_note" not in answer
    assert answer["mandatory_rules"][0]["content"] == "Body of the testing rule."
    assert answer["forbidden_rules"][0]["content"] == "Body of the file rule."


def test_recent_hook_touch_gives_ids_and_titles(project):
    _hook_touch(SLUG)

    answer = _start()

    assert [set(r) for r in answer["mandatory_rules"]] == [{"id", "title"}]
    assert answer["mandatory_rules"][0]["title"] == "Always write tests"
    assert answer["forbidden_rules"][0]["title"] == "Never touch CLAUDE.md"
    assert "memory_get_rules" in answer["rules_note"]


def test_compact_ids_are_the_rules_ids(project):
    full = _start()
    _hook_touch(SLUG)

    compact = _start()

    assert [r["id"] for r in compact["mandatory_rules"]] == [
        r["id"] for r in full["mandatory_rules"]
    ]


def test_compact_keeps_every_other_field(project):
    full = _start()
    _hook_touch(SLUG)

    compact = _start()

    assert set(compact) - {"rules_note"} == set(full)


def test_no_hook_touch_gives_full_rules(project):
    _assert_full(_start())


def test_stale_hook_touch_gives_full_rules(project):
    _hook_touch(SLUG, minutes_ago=server.HOOK_RULES_FRESH_MINUTES + 1)

    _assert_full(_start())


def test_hook_touch_on_another_project_gives_full_rules(project):
    _hook_touch(OTHER_SLUG)

    _assert_full(_start())


def test_full_rules_flag_forces_full_rules(project):
    _hook_touch(SLUG)

    _assert_full(_start(full_rules=True))


def test_dispatched_agent_gets_full_rules(project):
    """The prompt hook fires for the lead's turns only; a subagent's context
    holds no hook text, so its start must carry the rules."""
    _hook_touch(SLUG)

    _assert_full(_start(agent="python"))


def test_ledger_read_failure_gives_full_rules(project, monkeypatch):
    _hook_touch(SLUG)

    def broken_registry():
        raise RuntimeError("registry locked")

    monkeypatch.setattr(registry, "registry_conn", broken_registry)

    _assert_full(_start())


def test_trim_failure_gives_full_rules(project, monkeypatch):
    _hook_touch(SLUG)

    def broken_check(*_args, **_kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(server, "_hook_delivered_rules", broken_check)

    _assert_full(_start())
