"""MCP tools for Kalagh messaging providers.

Three tools, not one per method, so the schema a harness pays for stays small:
`kalagh_integrations`, `kalagh_methods` and `kalagh_call`. None of them takes or
returns an API key; keys are set with `memory-mcp kalagh add` on the command line.

`register(mcp)` adds them to a FastMCP server; `TOOLS` is the same set as
(name, function) pairs for a registrar of another shape.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from memory_mcp.providers import kalagh

if TYPE_CHECKING:
    from fastmcp import FastMCP

logger = logging.getLogger(__name__)

# When this few methods match a query, their nested request objects are
# returned too; a broader listing would repeat the same large types.
TYPES_DETAIL_THRESHOLD = 8


def _unexpected(exc: Exception) -> dict[str, Any]:
    # The exception text is not returned: it may quote a request. Its type is
    # enough for the caller, and the log keeps the traceback for the operator.
    logger.exception("kalagh tool failed unexpectedly")
    return {"error": f"internal error ({type(exc).__name__})", "code": "internal"}


def kalagh_integrations() -> dict[str, Any]:
    """List the Kalagh messaging integrations configured on this machine.

    Each row: name, base_url, label, the API key's fingerprint (prefix and last
    four, never the key), and the live public `health` and `info` answers
    (5 s timeout each; a failure is reported in that row, not raised).

    Keys are added only from a terminal, never through a tool:
    `memory-mcp kalagh add <name> --url <base>` prompts for the key.
    """
    try:
        rows = kalagh.describe_all()
    except kalagh.KalaghError as exc:
        return exc.as_dict()
    except Exception as exc:  # noqa: BLE001 - mapped to a safe error result
        return _unexpected(exc)
    answer: dict[str, Any] = {"integrations": list(rows)}
    if not rows:
        answer["hint"] = "No integrations yet. Run `memory-mcp kalagh add <name> --url <base>`."
    return answer


def kalagh_methods(query: str | None = None) -> dict[str, Any]:
    """List the Kalagh methods kalagh_call accepts, optionally filtered.

    query: a substring of the method or its summary, e.g. "messages/send" or
    "chat". Each method lists its payload fields as `name: type`; a `*` marks a
    required field. `destructive` methods need confirm=true; `reaches_contacts`
    methods are seen by real people. With a narrow query the nested request
    objects (MessageContentDto, ...) come back under `types`. Unknown fields are
    rejected by the provider with a 400.
    """
    try:
        specs = kalagh.find_methods(query)
    except Exception as exc:  # noqa: BLE001 - mapped to a safe error result
        return _unexpected(exc)
    answer: dict[str, Any] = {
        "count": len(specs),
        "methods": [spec.as_dict() for spec in specs],
    }
    if 0 < len(specs) <= TYPES_DETAIL_THRESHOLD:
        answer["types"] = kalagh.request_types(specs)
    return answer


def kalagh_call(
    integration: str,
    method: str,
    payload: dict[str, Any] | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Call one Kalagh provider method: POST <base>/api/kalagh/<method>.

    integration: a name from kalagh_integrations. method: one from
    kalagh_methods, e.g. "chats/list". payload: the JSON body, e.g.
    {"channelId": "...", "page": 1, "limit": 20}.

    REACHES REAL CONTACTS - these deliver to, or are visible to, real people on
    WhatsApp/Telegram: messages/send, send-location, send-contact, send-poll,
    send-event, send-interactive, reply, forward, react, remove-reaction,
    update, delete, mark-as-read, mark-messages-as-read; chats/mark-as-read,
    chats/create, chats/add-participant, chats/remove-participant;
    contacts/block, contacts/unblock. Only call them when the user asked for
    exactly that.

    IRREVERSIBLE - refused unless confirm=true, which you pass only after the
    user agreed: channels/delete, channels/terminate, channels/unload,
    channels/credentials/patch, messages/delete.

    Returns {"data": <provider answer>} or {"error", "code", "status"}.
    Bodies are limited to 100 KB (85 MiB for media/*); timeout 30 s.
    """
    try:
        data = kalagh.call(integration, method, payload, confirm=confirm)
    except kalagh.KalaghError as exc:
        return exc.as_dict()
    except Exception as exc:  # noqa: BLE001 - mapped to a safe error result
        return _unexpected(exc)
    return {"data": data}


TOOLS: tuple[tuple[str, Callable[..., dict[str, Any]]], ...] = (
    ("kalagh_integrations", kalagh_integrations),
    ("kalagh_methods", kalagh_methods),
    ("kalagh_call", kalagh_call),
)

_ANNOTATIONS: dict[str, dict[str, bool]] = {
    "kalagh_integrations": {"readOnlyHint": True, "openWorldHint": True},
    "kalagh_methods": {"readOnlyHint": True, "openWorldHint": False},
    "kalagh_call": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True},
}


def register(mcp: FastMCP) -> None:
    """Add the Kalagh tools to a FastMCP server (`mcp.tool(fn, name=...)`)."""
    for name, function in TOOLS:
        mcp.tool(function, name=name, annotations=_ANNOTATIONS[name])
