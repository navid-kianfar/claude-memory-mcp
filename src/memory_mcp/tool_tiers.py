"""Tool tiers: a small core listed to every client, the rest behind memory_more.

A harness that does not defer MCP schemas sends every tool's input schema on
every request, so the full catalogue cost ~20k tokens per turn whether or not a
tool was used. The core set is what the shipped workflow calls routinely
(chosen from measured transcript usage); every other tool is registered on a
private, never-served FastMCP instance and reached through the one `memory_more`
tool, which lists them, returns their schemas for a query, and runs one by name
through that instance - so validation, results and errors are exactly those of
a direct call.

Registering a new extended tool:

    from memory_mcp.tool_tiers import extended_tool

    @extended_tool()
    def memory_example(project: str | None = None) -> dict:
        ...

`extended_tool` takes the same arguments as `FastMCP.tool`. Importing the module
that defines the tool is what registers it, so the server must import it.
"""

import difflib
import re
from collections.abc import Sequence
from typing import Any

from fastmcp import FastMCP
from fastmcp.exceptions import NotFoundError, ToolError, ValidationError
from fastmcp.tools.tool import ToolResult
from pydantic import ValidationError as PydanticValidationError

MORE_TOOL = "memory_more"

#: Tools listed to every client. The session and task lifecycle, staging,
#: memories and rules are what the shipped instructions and agent briefs tell
#: every session to call; the rest earned a place by measured use.
CORE_TOOLS: frozenset[str] = frozenset({
    "memory_session_start", "memory_session_end",
    "memory_task_add", "memory_task_start", "memory_task_done",
    "memory_task_update", "memory_task_stop", "memory_task_comment",
    "memory_task_get", "memory_task_list", "memory_task_claim_next",
    "memory_task_plan", "memory_task_attach",
    "memory_stage", "memory_staging_list",
    "memory_store", "memory_update", "memory_search", "memory_list",
    "memory_get_rules", "memory_add_rule", "memory_update_rule",
    "kalagh_send", "kalagh_send_media", "kalagh_find", "kalagh_read",
})

# Harnesses name MCP tools with a server prefix; a model sometimes passes that
# full name back, and it still means the same tool.
_HARNESS_PREFIX = "mcp__memory__"
_QUERY_LIMIT = 8
_SUGGESTION_LIMIT = 3
_NAME_WEIGHT = 3
_WORD = re.compile(r"[a-z0-9]+")

# The extended tools live here. It is never run or mounted: the only way in is
# memory_more, which calls through it.
extended = FastMCP("memory-mcp-extended")


def extended_tool(*args: Any, **kwargs: Any) -> Any:
    """Register a tool as extended: callable only through memory_more.

    Same signature as `FastMCP.tool`; use it as `@extended_tool()`.
    """
    return extended.tool(*args, **kwargs)


def _summary(description: str | None) -> str:
    """The first line of a tool description."""
    text = (description or "").strip()
    return text.splitlines()[0] if text else ""


def _schema(tool: Any) -> dict:
    """A tool's name, description and input schema, as a client would list it."""
    listed = tool.to_mcp_tool()
    return {
        "name": listed.name,
        "description": listed.description,
        "inputSchema": listed.inputSchema,
    }


def _score(words: Sequence[str], tool: Any) -> int:
    """How well a tool matches the query words; a name hit counts more."""
    name_words = frozenset(_WORD.findall(tool.name.lower()))
    description_words = frozenset(_WORD.findall((tool.description or "").lower()))
    name_hits = sum(1 for word in words if word in name_words)
    description_hits = sum(1 for word in words if word in description_words)
    return name_hits * _NAME_WEIGHT + description_hits


async def _extended_tools() -> tuple[Any, ...]:
    tools = await extended.list_tools()
    return tuple(sorted(tools, key=lambda tool: tool.name))


async def _catalogue() -> dict:
    tools = await _extended_tools()
    listing = tuple(
        {"name": tool.name, "summary": _summary(tool.description)} for tool in tools
    )
    return {
        "tools": listing,
        "next": (
            f"{MORE_TOOL}(query=...) returns matching tools with their input "
            f"schemas; {MORE_TOOL}(tool=<name>, arguments={{...}}) runs one."
        ),
    }


async def _search(query: str) -> dict:
    words = tuple(_WORD.findall(query.lower()))
    tools = await _extended_tools()
    scored = tuple((_score(words, tool), tool) for tool in tools)
    matching = tuple(pair for pair in scored if pair[0] > 0)
    ranked = sorted(matching, key=lambda pair: (-pair[0], pair[1].name))
    found = tuple(_schema(tool) for _, tool in ranked[:_QUERY_LIMIT])
    if found:
        return {"tools": found}
    names = tuple(tool.name for tool in tools)
    return {
        "tools": (),
        "note": f"No extended tool matches {query!r}. Extended tools: "
                + ", ".join(names),
    }


def _unknown(name: str, known: Sequence[str]) -> str:
    close = difflib.get_close_matches(name, known, n=_SUGGESTION_LIMIT)
    message = (
        f"Unknown tool {name!r}. {MORE_TOOL}() lists the extended tools and "
        f"{MORE_TOOL}(query=...) searches them."
    )
    if close:
        message += " Did you mean: " + ", ".join(close) + "?"
    return message


async def _run(server: FastMCP, name: str, arguments: dict[str, Any]) -> ToolResult:
    """Run a tool on `server`, surfacing its errors exactly as a direct call would.

    A ToolError passes through untouched; a validation error is re-raised as a
    ToolError carrying the same text, because any other exception escaping
    memory_more would be wrapped as "Error calling tool 'memory_more'" and the
    caller would lose which argument was wrong.
    """
    try:
        return await server.call_tool(name, arguments, run_middleware=False)
    except (PydanticValidationError, ValidationError) as error:
        raise ToolError(str(error)) from error


def register_more(main: FastMCP) -> None:
    """Add the memory_more dispatcher to the served server."""

    @main.tool(name=MORE_TOOL)
    async def memory_more(
        query: str | None = None,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> ToolResult:
        """Reach the memory tools that are not in your tool list.

        Less frequent tools are kept out of the list to save context: asoode
        board binding and sync (memory_asoode_*), digests (memory_digest_*),
        templates, rule approval, bulk rules and rule import, the attachment
        inbox, task archive/delete/bulk/convert/release/detach/attachments,
        project admin (init, link folder, rename, export/import, portable),
        recall, provenance, pending imports, embedding model, redate, version
        and update checks, and the generic Kalagh API (kalagh_call,
        kalagh_methods, kalagh_integrations).

        - memory_more() lists them with a one-line summary each.
        - memory_more(query="pause asoode sync") returns the matching tools
          with their full input schemas.
        - memory_more(tool="memory_asoode_status", arguments={"project": "x"})
          runs one; the result and errors are the tool's own.
        """
        if tool:
            name = tool.removeprefix(_HARNESS_PREFIX)
            call_arguments = arguments or {}
            if name == MORE_TOOL:
                raise ToolError(f"{MORE_TOOL} cannot run itself.")
            if name in CORE_TOOLS:
                # A core tool is listed and can be called directly, but a
                # caller that routed it here still gets its answer.
                return await _run(main, name, call_arguments)
            try:
                return await _run(extended, name, call_arguments)
            except NotFoundError:
                tools = await _extended_tools()
                known = tuple(t.name for t in tools) + tuple(sorted(CORE_TOOLS))
                message = _unknown(name, known)
                raise ToolError(message) from None
        if arguments:
            raise ToolError("arguments were given without tool=<name> to run.")
        if query and query.strip():
            found = await _search(query)
            return ToolResult(structured_content=found)
        listing = await _catalogue()
        return ToolResult(structured_content=listing)
