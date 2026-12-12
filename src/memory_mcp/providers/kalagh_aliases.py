"""Remembered names: which chat or contact a name means on a platform.

Once "Sircon" on WhatsApp has been resolved to one chat, the answer is kept in
the registry (`kalagh_aliases`) and later sends by that name go straight to the
stored ids, with no provider lookup at all. An alias matches only on exact
equality of the folded name and the platform - never a partial match.

Every alias is one the user confirmed: it is saved only when the caller
passes `remember_as` after the user picked a channel and chat. A later
confirmation under the same name replaces it.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from enum import StrEnum

from memory_mcp.db.registry import now_iso, registry_conn

MAX_ALIASES_LISTED = 200
MAX_ALIAS_LENGTH = 200


class Source(StrEnum):
    """Who made the alias. Only the user does; the column keeps room for more."""

    USER = "user"


@dataclass(frozen=True)
class Alias:
    alias_folded: str
    platform_group: str
    alias_display: str
    integration: str
    channel_id: str
    channel_title: str
    platform_name: str
    chat_id: str | None
    contact_id: str | None
    kind: str
    display_name: str
    created_at: str
    last_used_at: str
    source: Source

    def as_dict(self) -> dict[str, str | None]:
        return {
            "alias": self.alias_display,
            "platform": self.platform_group,
            "integration": self.integration,
            "channel_id": self.channel_id,
            "chat_id": self.chat_id,
            "contact_id": self.contact_id,
            "kind": self.kind,
            "name": self.display_name,
            "source": self.source.value,
            "last_used_at": self.last_used_at,
        }


_COLUMNS = (
    "alias_folded, platform_group, alias_display, integration, channel_id, "
    "channel_title, platform_name, chat_id, contact_id, kind, display_name, "
    "created_at, last_used_at, source"
)

_COLUMN_NAMES = tuple(name.strip() for name in _COLUMNS.split(","))


def _alias(row: sqlite3.Row) -> Alias:
    values = {column: row[column] for column in _COLUMN_NAMES}
    values["source"] = Source(values["source"])
    return Alias(**values)


def find(alias_folded: str, platform_group: str | None) -> tuple[Alias, ...]:
    """The aliases stored under this folded name, on one platform or on any."""
    with registry_conn() as conn:
        if platform_group is None:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM kalagh_aliases WHERE alias_folded = ? "
                "ORDER BY platform_group",
                (alias_folded,),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM kalagh_aliases "
                "WHERE alias_folded = ? AND platform_group = ?",
                (alias_folded, platform_group),
            ).fetchall()
    return tuple(_alias(row) for row in rows)


@dataclass(frozen=True)
class NewAlias:
    alias_folded: str
    alias_display: str
    platform_group: str
    integration: str
    channel_id: str
    channel_title: str
    platform_name: str
    chat_id: str | None
    contact_id: str | None
    kind: str
    display_name: str


def save(alias: NewAlias) -> None:
    """Store an alias, replacing one saved earlier under the same name."""
    stamp = now_iso()
    with registry_conn() as conn:
        conn.execute(
            f"INSERT INTO kalagh_aliases ({_COLUMNS}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (alias_folded, platform_group) DO UPDATE SET "
            "alias_display = excluded.alias_display, integration = excluded.integration, "
            "channel_id = excluded.channel_id, channel_title = excluded.channel_title, "
            "platform_name = excluded.platform_name, chat_id = excluded.chat_id, "
            "contact_id = excluded.contact_id, kind = excluded.kind, "
            "display_name = excluded.display_name, last_used_at = excluded.last_used_at, "
            "source = excluded.source",
            (
                alias.alias_folded, alias.platform_group, alias.alias_display[:MAX_ALIAS_LENGTH],
                alias.integration, alias.channel_id, alias.channel_title, alias.platform_name,
                alias.chat_id, alias.contact_id, alias.kind, alias.display_name,
                stamp, stamp, Source.USER.value,
            ),
        )


def touch(alias_folded: str, platform_group: str) -> None:
    with registry_conn() as conn:
        conn.execute(
            "UPDATE kalagh_aliases SET last_used_at = ? "
            "WHERE alias_folded = ? AND platform_group = ?",
            (now_iso(), alias_folded, platform_group),
        )


def delete(alias_folded: str, platform_group: str | None = None) -> int:
    """Forget an alias on one platform, or on every platform. Returns how many."""
    with registry_conn() as conn:
        if platform_group is None:
            cursor = conn.execute(
                "DELETE FROM kalagh_aliases WHERE alias_folded = ?", (alias_folded,)
            )
        else:
            cursor = conn.execute(
                "DELETE FROM kalagh_aliases WHERE alias_folded = ? AND platform_group = ?",
                (alias_folded, platform_group),
            )
        return cursor.rowcount


def listing(alias_folded_part: str | None = None) -> tuple[Alias, ...]:
    """Stored aliases, most recently used first, optionally those containing a text."""
    with registry_conn() as conn:
        if alias_folded_part:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM kalagh_aliases WHERE instr(alias_folded, ?) > 0 "
                "ORDER BY last_used_at DESC LIMIT ?",
                (alias_folded_part, MAX_ALIASES_LISTED),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM kalagh_aliases ORDER BY last_used_at DESC LIMIT ?",
                (MAX_ALIASES_LISTED,),
            ).fetchall()
    return tuple(_alias(row) for row in rows)
