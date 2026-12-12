"""Kalagh is per machine: one developer's channels, chats, keys and saved names
never reach a teammate through the shared project memory.

Integrations, keys and `kalagh_aliases` live in this machine's registry, never
in a project DuckDB or the committed `.agent-memory/` snapshot, and the tools do
not exist on a shared server. These tests hold that in place.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx

from memory_mcp import sync_cli
from memory_mcp.constants import SNAPSHOT_DB_NAME, SNAPSHOT_DIRNAME
from memory_mcp.container import Container
from memory_mcp.db.connection import get_connection
from memory_mcp.db.snapshot import read_snapshot
from memory_mcp.models import MemoryCategory, StoreMemoryRequest
from memory_mcp.tools import kalagh as tools
from tests.test_kalagh_messaging import (  # noqa: F401 - fixtures used by name
    KEY,
    WHATSAPP,
    chat,
    fleet,
    message,
    uid,
    whatsapp,
)

SLUG = "shared-project"
ALIAS = "Navid"
CHAT_ID = uid(42)


def _register(container: Container, repo: Path) -> None:
    container.project_repo.register(
        SLUG, SLUG, project_path=str(repo), project_uid=f"uid-{SLUG}",
    )
    get_connection(SLUG).close()
    container.memory_service.store(StoreMemoryRequest(
        project=SLUG, category=MemoryCategory("decision"),
        title="A shared decision", content="Every developer sees this one.",
    ))


def _kalagh_cycle(deployment) -> None:
    """Confirm a chat under a name, then send to it and read it by that name."""
    deployment.chats = [chat(CHAT_ID, "Navid Kianfar")]
    deployment.overrides["messages/list"] = lambda request: httpx.Response(
        200, json={"messages": [message(1)], "nextCursor": "x"}
    )
    sent = tools.kalagh_send(CHAT_ID, channel="ch-wa", text="hi", remember_as=ALIAS)
    again = tools.kalagh_send(ALIAS, text="again")
    read = tools.kalagh_read(ALIAS)
    assert (sent["status"], again["resolved_by"], read["status"]) == ("sent", "alias", "ok")


def _row_counts(slug: str) -> dict[str, int]:
    conn = get_connection(slug)
    try:
        tables = conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
        ).fetchall()
        return {
            name: conn.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]  # table names come from the catalog
            for (name,) in tables
        }
    finally:
        conn.close()


def test_the_snapshot_export_carries_no_kalagh_data(fleet, whatsapp, tmp_path, monkeypatch):  # noqa: F811
    container = Container()
    repo = tmp_path / "repo"
    repo.mkdir()
    _register(container, repo)
    _kalagh_cycle(whatsapp)

    def daemon(path, method="GET", payload=None):
        if path == "/api/hook/claim":
            return {"action": "existing", "slug": SLUG}
        if path.endswith("/sync-export"):
            exported = container.sync_service.build_full_snapshot(SLUG)
            exported["links"] = []
            return exported
        raise AssertionError(f"unexpected daemon call: {method} {path}")

    monkeypatch.setattr(sync_cli, "_daemon", daemon)
    sync_cli._export(str(repo))

    written = [path for path in repo.rglob("*") if path.is_file()]
    raw = b"".join(path.read_bytes() for path in written)
    # The snapshot is a DuckDB file, which may compress its strings, so its
    # decoded content is checked as well as the bytes on disk.
    snapshot = read_snapshot(repo / SNAPSHOT_DIRNAME / SNAPSHOT_DB_NAME)
    decoded = json.dumps(snapshot, default=str).encode()
    everything = raw + decoded
    assert b"A shared decision" in decoded, "the export wrote nothing, so the check proves nothing"
    for secret in (KEY, WHATSAPP, "wa.test", ALIAS, "navid", CHAT_ID, "ch-wa", "Navid Kianfar"):
        assert secret.encode() not in everything, f"{secret!r} leaked into the snapshot"


def test_no_kalagh_call_writes_the_project_store(fleet, whatsapp, tmp_path):  # noqa: F811
    container = Container()
    repo = tmp_path / "repo"
    repo.mkdir()
    _register(container, repo)
    before = _row_counts(SLUG)

    _kalagh_cycle(whatsapp)

    assert _row_counts(SLUG) == before


def test_server_mode_lists_no_kalagh_tool_even_through_memory_more(tmp_path):
    script = (
        "import asyncio\n"
        "from fastmcp import Client\n"
        "from memory_mcp.server import mcp\n"
        "async def main():\n"
        "    async with Client(mcp) as client:\n"
        "        listed = [t.name for t in await client.list_tools()]\n"
        "        more = await client.call_tool('memory_more', {}, raise_on_error=False)\n"
        "        behind = [t['name'] for t in more.structured_content['tools']]\n"
        "        found = await client.call_tool(\n"
        "            'memory_more', {'query': 'kalagh send whatsapp'}, raise_on_error=False)\n"
        "        searched = [t['name'] for t in found.structured_content.get('tools', [])]\n"
        "        ran = await client.call_tool(\n"
        "            'memory_more', {'tool': 'kalagh_send', 'arguments': {'to': 'x'}},\n"
        "            raise_on_error=False)\n"
        "    names = listed + behind + searched\n"
        "    print(sorted(n for n in names if n.startswith('kalagh_')), ran.is_error)\n"
        "asyncio.run(main())\n"
    )
    env = {**os.environ, "MEMORY_MCP_MODE": "server", "MEMORY_MCP_DATA_DIR": str(tmp_path / "data")}
    done = subprocess.run(
        [sys.executable, "-c", script],
        env=env, capture_output=True, text=True, timeout=120, check=False,
    )

    assert done.returncode == 0, done.stderr[-2000:]
    assert done.stdout.strip().splitlines()[-1] == "[] True"

