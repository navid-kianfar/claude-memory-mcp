"""The listed tool set is the core, and every other tool works through memory_more."""

import pytest
from fastmcp import Client

from memory_mcp.server import mcp
from memory_mcp.tool_tiers import CORE_TOOLS, MORE_TOOL, extended

# Every tool the server exposed before tiering. A tool may be added, but none of
# these may disappear: callers name them in permission rules and briefs.
TOOLS_BEFORE_TIERING = frozenset({
    "memory_adapt_pending", "memory_add_rule", "memory_add_rule_bulk",
    "memory_add_template_rule", "memory_apply_template", "memory_approve_rule",
    "memory_asoode_attach", "memory_asoode_boards", "memory_asoode_columns",
    "memory_asoode_import", "memory_asoode_link", "memory_asoode_link_update",
    "memory_asoode_links", "memory_asoode_pause", "memory_asoode_push",
    "memory_asoode_reconcile", "memory_asoode_resume", "memory_asoode_status",
    "memory_attach_project", "memory_attachment_dismiss",
    "memory_attachment_inbox", "memory_check_update", "memory_create_template",
    "memory_delete", "memory_delete_rule", "memory_digest", "memory_digest_apply",
    "memory_digest_get", "memory_digest_list", "memory_digest_propose",
    "memory_digest_reject", "memory_digest_revert", "memory_discard_pending",
    "memory_export", "memory_get_rules", "memory_import",
    "memory_import_claude_md", "memory_import_rules", "memory_init_project",
    "memory_link_folder", "memory_list", "memory_list_projects",
    "memory_list_templates", "memory_load_from_folder", "memory_make_portable",
    "memory_model_info", "memory_pending_list", "memory_project_info",
    "memory_provenance", "memory_recall", "memory_redate", "memory_reembed",
    "memory_rename_project", "memory_revoke_rule", "memory_search",
    "memory_session_end", "memory_session_start", "memory_set_model",
    "memory_stage", "memory_staging_list", "memory_store", "memory_sync",
    "memory_task_add", "memory_task_archive", "memory_task_attach",
    "memory_task_attachments", "memory_task_bulk", "memory_task_claim_next",
    "memory_task_comment", "memory_task_convert", "memory_task_delete",
    "memory_task_detach", "memory_task_done", "memory_task_get",
    "memory_task_list", "memory_task_plan", "memory_task_release",
    "memory_task_start", "memory_task_stop", "memory_task_update",
    "memory_update", "memory_update_rule", "memory_version",
})

# What the shipped workflow tells every session to call; these must stay listed.
WORKFLOW_TOOLS = frozenset({
    "memory_session_start", "memory_session_end",
    "memory_task_add", "memory_task_start", "memory_task_done",
    "memory_task_update", "memory_task_stop", "memory_task_comment",
    "memory_task_get", "memory_task_list", "memory_task_claim_next",
    "memory_stage", "memory_store", "memory_search",
    "memory_get_rules", "memory_add_rule",
})

# The Kalagh everyday tools are core: "send this to X on WhatsApp" is the common
# case and must not cost a memory_more round trip.
KALAGH_CORE_TOOLS = frozenset({
    "kalagh_send", "kalagh_send_media", "kalagh_find", "kalagh_read",
})
KALAGH_EXTENDED_TOOLS = frozenset({
    "kalagh_integrations", "kalagh_methods", "kalagh_call",
})

MAX_LISTED_TOOLS = 27


async def _names(server) -> frozenset[str]:
    tools = await server.list_tools()
    return frozenset(tool.name for tool in tools)


async def test_listed_tools_are_the_core_plus_memory_more():
    listed = await _names(mcp)

    assert listed == CORE_TOOLS | {MORE_TOOL}
    assert WORKFLOW_TOOLS <= listed
    assert len(listed) <= MAX_LISTED_TOOLS


async def test_no_tool_is_lost():
    listed = await _names(mcp)
    behind_more = await _names(extended)

    assert not (listed & behind_more)
    assert TOOLS_BEFORE_TIERING <= (listed | behind_more) - {MORE_TOOL}


async def test_a_call_through_memory_more_matches_a_direct_call():
    async with Client(mcp) as served, Client(extended) as direct:
        via_more = await served.call_tool(
            MORE_TOOL, {"tool": "memory_version"}, raise_on_error=False,
        )
        called = await direct.call_tool(
            "memory_version", {}, raise_on_error=False,
        )

    assert not via_more.is_error
    assert via_more.content == called.content
    assert via_more.structured_content == called.structured_content


async def test_a_harness_prefixed_name_still_resolves():
    async with Client(mcp) as served:
        result = await served.call_tool(
            MORE_TOOL, {"tool": "mcp__memory__memory_version"}, raise_on_error=False,
        )

    assert not result.is_error
    assert "version" in result.structured_content


async def test_a_validation_error_passes_through_unchanged():
    async with Client(mcp) as served, Client(extended) as direct:
        via_more = await served.call_tool(
            MORE_TOOL,
            {"tool": "memory_task_archive", "arguments": {}},
            raise_on_error=False,
        )
        called = await direct.call_tool(
            "memory_task_archive", {}, raise_on_error=False,
        )

    assert via_more.is_error and called.is_error
    assert via_more.content[0].text == called.content[0].text
    assert "task_id" in via_more.content[0].text


async def test_an_unknown_tool_is_a_clear_error():
    async with Client(mcp) as served:
        result = await served.call_tool(
            MORE_TOOL, {"tool": "memory_asoode_stauts"}, raise_on_error=False,
        )

    assert result.is_error
    text = result.content[0].text
    assert "Unknown tool 'memory_asoode_stauts'" in text
    assert "memory_asoode_status" in text


async def test_arguments_without_a_tool_are_refused():
    async with Client(mcp) as served:
        result = await served.call_tool(
            MORE_TOOL, {"arguments": {"project": "x"}}, raise_on_error=False,
        )

    assert result.is_error


async def test_a_query_returns_matching_tools_with_their_schemas():
    async with Client(mcp) as served:
        result = await served.call_tool(
            MORE_TOOL, {"query": "pause asoode sync"}, raise_on_error=False,
        )

    tools = result.structured_content["tools"]
    by_name = {tool["name"]: tool for tool in tools}
    assert "memory_asoode_pause" in by_name
    schema = by_name["memory_asoode_pause"]["inputSchema"]
    assert "project" in schema["properties"]
    assert by_name["memory_asoode_pause"]["description"]


async def test_no_arguments_lists_every_extended_tool():
    behind_more = await _names(extended)
    async with Client(mcp) as served:
        result = await served.call_tool(MORE_TOOL, {}, raise_on_error=False)

    listing = result.structured_content["tools"]
    assert frozenset(entry["name"] for entry in listing) == behind_more
    assert all(entry["summary"] for entry in listing)


@pytest.mark.parametrize("name", ["memory_version", "memory_task_archive"])
async def test_an_extended_tool_is_not_listed(name):
    listed = await _names(mcp)

    assert name not in listed


async def test_kalagh_everyday_tools_are_core_and_the_generic_ones_are_not():
    listed = await _names(mcp)
    behind_more = await _names(extended)

    assert KALAGH_CORE_TOOLS <= listed
    assert KALAGH_EXTENDED_TOOLS <= behind_more
    assert not (KALAGH_EXTENDED_TOOLS & listed)
