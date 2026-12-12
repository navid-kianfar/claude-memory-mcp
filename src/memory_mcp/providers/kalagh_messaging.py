"""Send to, find and read people and groups across Kalagh integrations.

Every send or read needs exactly one channel and one chat. The user confirms
once which channel and chat a name means; after that the name is a saved alias
and goes straight there, with no lookup and no question.

- A saved name (`kalagh_aliases`) resolves with no provider call.
- An explicit chat or contact id (with `channel`), or a +phone / @username on a
  single channel, is used as given.
- Any other name is looked up only to offer candidates - which integration
  speaks the platform (its public `/info`), which of its channels is Open
  (`channels/list`), and which chats or contacts match (`chats/search` +
  `contacts/search`, merged with a bounded `chats/list` scan, because the
  provider's search is a case-sensitive SQL LIKE that folds nothing). Nothing
  is sent or read until the user confirms one.

Everything goes through `kalagh.call` (the allowlist) except the multipart
`messages/send-media`, which `kalagh.post` sends directly after the checks here.
Nothing in this module logs a name, a number or message content.
"""

from __future__ import annotations

import base64
import binascii
import json
import mimetypes
import os
import re
import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime
from enum import IntEnum, StrEnum
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Self, TypeVar
from urllib.parse import unquote, urlparse

from memory_mcp.providers import kalagh, kalagh_aliases, kalagh_files
from memory_mcp.providers.kalagh import Integration, KalaghError

# CommunicationPlatformType values (provider-types enums.ts) per platform word.
PLATFORM_CODES: Mapping[str, frozenset[int]] = {
    "whatsapp": frozenset({2, 3}),   # WhatsappPersonal, WhatsappBusiness
    "telegram": frozenset({4, 5, 16}),  # TelegramPersonal, TelegramBot, TelegramBusiness
}
_PLATFORM_BY_CODE: Mapping[int, str] = {
    code: name for name, codes in PLATFORM_CODES.items() for code in codes
}
# Platforms with no usernames; a username send is refused before any request.
_NO_USERNAME_PLATFORMS = frozenset({"whatsapp"})

CHANNEL_STATE_OPEN = 6  # ChannelStateType.Open: the only state that can send
CHAT_TYPE_PRIVATE = 1   # ConversationType: 1 Private, 2 Group, 3 Channel, 4 Community
CHAT_TYPES_ROOM = frozenset({2, 3, 4})

CACHE_TTL_SECONDS = 300.0
NOT_FOUND_STATUS = 404
# A deployment's platform changes only on redeploy, so /info is kept longer.
INFO_TTL_SECONDS = 600.0
CACHE_MAX_ENTRIES = 1024
CHANNELS_PAGE_LIMIT = 100
SEARCH_LIMIT = 50
DIRECTORY_PAGE_SIZE = 200
DIRECTORY_MAX_PAGES = 5
MAX_CANDIDATES = 10
MAX_TO_LENGTH = 200
# A name in a result is a label; a row with a novel-length name is cut to this.
MAX_NAME_LENGTH = 200
MAX_URL_LENGTH = 2048

# The deployed provider sits behind nginx, documented as accepting 50 MB bodies
# (PROVIDER-API.md "Size limits"); the provider itself buffers uploads in memory.
MEDIA_UPLOAD_LIMIT_BYTES = 50 * 1024 * 1024
MAX_MEDIA_FILES = 10

READ_DEFAULT_LIMIT = 20
READ_MAX_LIMIT = 100
READ_TEXT_LIMIT = 2000
READ_SNIPPET_LIMIT = 200
# A name or file name is a label; reactions are a summary.
READ_LABEL_LIMIT = 120
READ_MAX_REACTIONS = 12
READ_EMOJI_LIMIT = 16
# The whole read answer stays under this; the oldest rows go first.
READ_MAX_OUTPUT_BYTES = 40_000
# Room for the keys added after the rows are cut (has_older, history, notes).
READ_ENVELOPE_HEADROOM = 1_000
# A time-bounded read pages stored rows only; this caps how far back it walks.
READ_MAX_SCAN_PAGES = 5

class MessageType(IntEnum):
    """The MessageType values a send names (PROVIDER-API.md section 6)."""

    TEXT = 1
    IMAGE = 2
    AUDIO = 4
    VOICE = 5
    VIDEO = 6
    DOCUMENT = 7


_MESSAGE_TYPE_NAMES: Mapping[int, str] = {
    0: "unknown", 1: "text", 2: "image", 3: "sticker", 4: "audio", 5: "voice",
    6: "video", 7: "document", 8: "location", 9: "contact", 10: "link",
    11: "note", 12: "reaction", 13: "payment", 14: "product", 15: "task",
    16: "call", 17: "poll", 18: "event", 99: "system", 100: "separator",
}
# AttachmentType values that are files: 1 Image, 2 Sticker, 3 Audio, 4 Voice, 5 Video, 6 Document.
_FILE_ATTACHMENT_KINDS: Mapping[int, str] = {
    1: "image", 2: "sticker", 3: "audio", 4: "voice", 5: "video", 6: "document",
}
_VOICE_READY_TYPES = frozenset({"audio/ogg", "audio/opus"})
# AttachmentType for each MessageType a media send can carry (section 6).
_ATTACHMENT_TYPE: Mapping[MessageType, int] = {
    MessageType.IMAGE: 1,
    MessageType.AUDIO: 3,
    MessageType.VOICE: 4,
    MessageType.VIDEO: 5,
    MessageType.DOCUMENT: 6,
}
_URL_SCHEMES = frozenset({"http", "https"})
# The provider's outbound guard (PROVIDER-API.md "Outbound addresses") reaches a
# REST caller as a 500 whose error reads "Outbound request refused: ...".
# The provider's not-found texts for a target that no longer exists
# (PROVIDER-API.md, "The error shape").
_STALE_TARGET = re.compile(r"^(Chat|Contact|Channel) not found\b")
_OUTBOUND_REFUSED_MARKERS = re.compile(r"E_OUTBOUND_REFUSED|Outbound request refused", re.IGNORECASE)

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_USERNAME = re.compile(r"^@([A-Za-z0-9_]{3,64})$")
# A direct send needs an international number: a leading + and 8-15 digits.
# Anything else ("09121234567", "1234") is treated as a name, never guessed at.
_PHONE = re.compile(r"^\+[0-9][0-9 ().\-]{6,24}$")
_PHONE_MIN_DIGITS = 8
_PHONE_MAX_DIGITS = 15
# A contact card carries whatever number the user gave; it is never dialled.
_CARD_PHONE_MIN_DIGITS = 7
# Letters that NFKD does not decompose but people type interchangeably:
# Turkish dotless i, and the Arabic yeh and kaf that Persian writes as ی and ک.
_FOLD_TABLE = str.maketrans({"ı": "i", "ي": "ی", "ك": "ک"})
# Arabic-script blocks (Arabic, Supplement, Extended-A, Presentation Forms A
# and B). Their letters are compared as written: NFKD would split hamza and
# madda off letters such as آ and أ, and stripping those changes the letter.
_ARABIC_SCRIPT_RANGES: tuple[tuple[int, int], ...] = (
    (0x0600, 0x06FF), (0x0750, 0x077F), (0x08A0, 0x08FF), (0xFB50, 0xFDFF), (0xFE70, 0xFEFF),
)
# A name splits into words on whitespace and these separators.
_WORD_SEPARATORS = re.compile(r"[\s\-_.,]+")


class Kind(StrEnum):
    PERSON = "person"
    GROUP = "group"
    CHANNEL = "channel"


class Tier(IntEnum):
    """How well a name matches; it only orders the candidates shown for
    confirmation. GAPPED is "Sircon Jr" in "Sircon Bay Jr"; PARTIAL is a piece
    of a word, "Sir" in "Sircon"."""

    PARTIAL = 1
    GAPPED = 2
    WORD = 3
    EXACT = 4

    @property
    def label(self) -> str:
        return self.name.lower()


class Status(StrEnum):
    SENT = "sent"
    FOUND = "found"
    CONFIRM = "confirm"
    NOT_FOUND = "not_found"


class Field(StrEnum):
    """The targeting field a send names (StructuredSendTarget)."""

    CHAT = "chatId"
    CONTACT = "contactId"
    PHONE = "phoneNumber"
    USERNAME = "username"


@dataclass(frozen=True)
class Platform:
    """What a deployment's /info says it speaks: the family and the exact name."""

    family: str
    name: str


@dataclass(frozen=True)
class Channel:
    integration: str
    id: str
    title: str
    platform: str
    platform_name: str = ""

    @property
    def label(self) -> str:
        return self.title or self.id


@dataclass(frozen=True)
class Recipient:
    name: str
    kind: Kind
    channel: Channel
    field: Field
    value: str
    platform_ids: frozenset[str] = frozenset()
    last_message_at: str | None = None
    tier: Tier | None = None

    def target(self) -> dict[str, str]:
        return {"channelId": self.channel.id, self.field.value: self.value}

    def as_candidate(self) -> dict[str, Any]:
        """What the user confirms: which channel, and which chat inside it."""
        candidate: dict[str, Any] = {
            "name": self.name[:MAX_NAME_LENGTH],
            "kind": self.kind.value,
            "platform": self.channel.platform,
            "integration": self.channel.integration,
            "channel_id": self.channel.id,
            "channel_title": self.channel.title[:MAX_NAME_LENGTH],
        }
        match self.field:
            case Field.CHAT:
                candidate["chat_id"] = self.value
            case Field.CONTACT:
                candidate["contact_id"] = self.value
            case Field.PHONE | Field.USERNAME:
                pass
        if self.tier is not None:
            candidate["tier"] = self.tier.label
        return candidate

    def as_summary(self) -> dict[str, Any]:
        return {"name": self.name[:MAX_NAME_LENGTH], "kind": self.kind.value, "id": self.value}


@dataclass(frozen=True)
class Scope:
    """Which channels a request may use, and the integrations left out of it
    because their public /info could not be read."""

    platform: str
    channels: tuple[Channel, ...]
    unreachable: tuple[str, ...] = ()

    def note(self, answer: dict[str, Any]) -> dict[str, Any]:
        if self.unreachable:
            answer["unreachable"] = list(self.unreachable)
        return answer


class ResolvedBy(StrEnum):
    """How a recipient was found: a remembered alias, a provider lookup by
    name, or an address the caller gave (an id, a phone number, a username)."""

    ALIAS = "alias"
    LOOKUP = "lookup"
    ID = "id"


@dataclass(frozen=True)
class Resolution:
    status: Status
    recipient: Recipient | None = None
    candidates: tuple[Recipient, ...] = ()
    resolved_by: ResolvedBy = ResolvedBy.LOOKUP
    alias: kalagh_aliases.Alias | None = None

    def as_dict(self, scope_: Scope) -> dict[str, Any]:
        answer = {
            "status": self.status.value,
            "candidates": [candidate.as_candidate() for candidate in self.candidates],
        }
        return scope_.note(answer)


# ---------- the cache ----------

T = TypeVar("T")


class TtlCache:
    """A small, thread-safe, bounded map whose entries expire."""

    def __init__(self, ttl: float, max_entries: int) -> None:
        self._ttl = ttl
        self._max = max_entries
        self._entries: OrderedDict[tuple[Any, ...], tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple[Any, ...]) -> Any | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires, value = entry
            if expires < time.monotonic():
                del self._entries[key]
                return None
            return value

    def put(self, key: tuple[Any, ...], value: Any, ttl: float | None = None) -> None:
        lifetime = self._ttl if ttl is None else ttl
        with self._lock:
            self._entries[key] = (time.monotonic() + lifetime, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)

    def drop(self, key: tuple[Any, ...]) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def remember(
        self, key: tuple[Any, ...], load: Callable[[], T], ttl: float | None = None
    ) -> T:
        cached = self.get(key)
        if cached is not None:
            return cached
        value = load()
        self.put(key, value, ttl)
        return value


cache = TtlCache(CACHE_TTL_SECONDS, CACHE_MAX_ENTRIES)


# ---------- names ----------


def _mapping(value: Any) -> Mapping[str, Any]:
    """A provider object, or an empty one when the field is missing or malformed."""
    return value if isinstance(value, dict) else {}



def _is_arabic_script(ch: str) -> bool:
    code = ord(ch)
    return any(low <= code <= high for low, high in _ARABIC_SCRIPT_RANGES)


def _fold_char(ch: str) -> str:
    if _is_arabic_script(ch):
        return ch
    decomposed = unicodedata.normalize("NFKD", ch)
    return "".join(part for part in decomposed if not unicodedata.combining(part))


def fold(text: str | None) -> str:
    """The form names compare in: case-folded, Latin accents removed, the
    Arabic yeh and kaf unified with the Persian ones, whitespace collapsed."""
    translated = (text or "").translate(_FOLD_TABLE)
    stripped = "".join(_fold_char(ch) for ch in translated)
    return " ".join(stripped.casefold().split())


def words(folded: str) -> tuple[str, ...]:
    return tuple(word for word in _WORD_SEPARATORS.split(folded) if word)


def _words_in_order(wanted: Sequence[str], available: Sequence[str]) -> bool:
    """Every wanted word is a whole word of `available`, in the same order."""
    remaining = iter(available)
    return all(word in remaining for word in wanted)


def _words_adjacent(wanted: Sequence[str], available: Sequence[str]) -> bool:
    """The wanted words appear in `available` next to each other, in order."""
    span = len(wanted)
    return any(
        tuple(available[start:start + span]) == tuple(wanted)
        for start in range(len(available) - span + 1)
    )


def match_tier(query: str, name: str | None) -> Tier | None:
    """How `name` matches the already-folded `query`, or None.

    EXACT: the same words. WORD: the query words are whole words of the name,
    next to each other and in order ("Sircon", "Sircon Bay" or "Bay Jr" in
    "Sircon Bay Jr"). GAPPED: whole words in order with others between them
    ("Sircon Jr"). PARTIAL: the query only appears inside a word ("Sir" in
    "Sircon").
    """
    query_words = words(query)
    folded_name = fold(name)
    name_words = words(folded_name)
    if not query_words or not name_words:
        return None
    if query_words == name_words:
        return Tier.EXACT
    if _words_adjacent(query_words, name_words):
        return Tier.WORD
    if _words_in_order(query_words, name_words):
        return Tier.GAPPED
    if " ".join(query_words) in " ".join(name_words):
        return Tier.PARTIAL
    return None


def _best_tier(query: str, names: Iterable[str | None]) -> Tier | None:
    tiers = tuple(tier for tier in (match_tier(query, name) for name in names) if tier)
    return max(tiers) if tiers else None


# ---------- platforms and channels ----------


def normalize_platform(platform: str | None) -> str | None:
    if platform is None or not platform.strip():
        return None
    word = platform.strip().lower()
    if word not in PLATFORM_CODES:
        raise KalaghError(
            "invalid_platform",
            f"platform must be one of: {', '.join(sorted(PLATFORM_CODES))}",
        )
    return word


def integration_platform(integration: Integration) -> Platform | None:
    """The platform a deployment speaks, from its public /info (no key sent).

    Never inferred from the integration's name. None when /info cannot be read
    or names a platform this module does not send to.
    """

    def load() -> Platform | str:
        answer = kalagh.probe(integration, "info")
        data = _mapping(answer.get("data")) if answer.get("ok") else {}
        code = data.get("platform")
        family = _PLATFORM_BY_CODE.get(code) if isinstance(code, int) else None
        if family is None:
            # Cached as "" so an unreachable host is not probed on every call.
            return ""
        name = data.get("platformName")
        return Platform(family=family, name=name if isinstance(name, str) else "")

    key = ("info", integration.name, integration.base_url)
    detected = cache.remember(key, load, INFO_TTL_SECONDS)
    return detected if isinstance(detected, Platform) else None


def _open_channels(integration: Integration, platform: Platform) -> tuple[Channel, ...]:
    def load() -> tuple[Channel, ...]:
        answer = kalagh.call(
            integration.name, "channels/list", {"page": 1, "limit": CHANNELS_PAGE_LIMIT}
        )
        rows = answer.get("channels", []) if isinstance(answer, dict) else []
        codes = PLATFORM_CODES[platform.family]
        return tuple(
            Channel(
                integration=integration.name,
                id=str(row["id"]),
                title=str(row.get("title") or ""),
                platform=platform.family,
                platform_name=platform.name,
            )
            for row in rows
            if isinstance(row, dict)
            and row.get("id")
            and row.get("state") == CHANNEL_STATE_OPEN
            and row.get("platform") in codes
        )

    return cache.remember(("channels", integration.name, platform.family), load)


def _pick_channels(channels: tuple[Channel, ...], channel: str | None) -> tuple[Channel, ...]:
    if not channel or not channel.strip():
        return channels
    wanted = channel.strip()
    folded = fold(wanted)
    return tuple(c for c in channels if c.id == wanted or fold(c.title) == folded)


def scope(
    platform: str | None,
    integration: str | None,
    channel: str | None,
) -> Scope:
    """The Open channels a request may use. Raises KalaghError when there are none."""
    wanted = normalize_platform(platform)
    integrations = (
        (kalagh.get_integration(integration),) if integration else kalagh.list_integrations()
    )
    if not integrations:
        raise KalaghError(
            "no_integration",
            "no Kalagh integration is configured; run `memory-mcp kalagh add <name> --url <base>`",
        )
    by_platform: dict[str, list[tuple[Integration, Platform]]] = {}
    unknown: list[str] = []
    for candidate in integrations:
        detected = integration_platform(candidate)
        if detected is None:
            unknown.append(candidate.name)
            continue
        by_platform.setdefault(detected.family, []).append((candidate, detected))
    chosen = wanted or _only_platform(by_platform, unknown)
    found = tuple(
        open_channel
        for candidate, detected in by_platform.get(chosen, ())
        for open_channel in _open_channels(candidate, detected)
    )
    picked = _pick_channels(found, channel)
    if not picked:
        detail = f" (info unreachable: {', '.join(unknown)})" if unknown else ""
        matching = f" matching {channel!r}" if channel else ""
        raise KalaghError("no_open_channel", f"no connected {chosen} channel{matching}{detail}")
    return Scope(platform=chosen, channels=picked, unreachable=tuple(unknown))


def _only_platform(
    by_platform: Mapping[str, Sequence[tuple[Integration, Platform]]], unknown: Sequence[str]
) -> str:
    if len(by_platform) == 1:
        return next(iter(by_platform))
    if not by_platform:
        detail = f"; info unreachable: {', '.join(unknown)}" if unknown else ""
        raise KalaghError("no_open_channel", f"no integration answered /info{detail}")
    raise KalaghError(
        "platform_required",
        f"several platforms are configured ({', '.join(sorted(by_platform))}); pass platform=",
    )


# ---------- recipients ----------


def _phone(to: str) -> str | None:
    if not _PHONE.fullmatch(to):
        return None
    digits = re.sub(r"\D", "", to)
    if not _PHONE_MIN_DIGITS <= len(digits) <= _PHONE_MAX_DIGITS:
        return None
    return f"+{digits}"


def _chat_kind(row: Mapping[str, Any]) -> Kind:
    chat_type = row.get("type")
    if chat_type in CHAT_TYPES_ROOM or row.get("isGroup") is True:
        return Kind.GROUP
    return Kind.PERSON


def _chat_recipient(row: Mapping[str, Any], channel: Channel) -> Recipient:
    ids = (row.get("platformId"), row.get("altPlatformId"), row.get("contactPlatformId"))
    return Recipient(
        name=str(row.get("name") or ""),
        kind=_chat_kind(row),
        channel=channel,
        field=Field.CHAT,
        value=str(row["id"]),
        platform_ids=frozenset(str(i) for i in ids if i),
        last_message_at=row.get("lastMessageAt"),
    )


def _contact_names(row: Mapping[str, Any]) -> tuple[str | None, ...]:
    return (row.get("storedName"), row.get("publicName"), row.get("username"))


def _contact_recipient(row: Mapping[str, Any], channel: Channel) -> Recipient:
    names = tuple(name for name in _contact_names(row) if name)
    ids = (row.get("platformId"), row.get("altPlatformId"))
    return Recipient(
        name=str(names[0] if names else row.get("phoneNumber") or ""),
        kind=Kind.PERSON,
        channel=channel,
        field=Field.CONTACT,
        value=str(row["id"]),
        platform_ids=frozenset(str(i) for i in ids if i),
    )


def _rows(answer: Any, key: str) -> tuple[Mapping[str, Any], ...]:
    items = answer.get(key, []) if isinstance(answer, dict) else answer
    if not isinstance(items, list):
        return ()
    return tuple(item for item in items if isinstance(item, dict) and item.get("id"))


def _chat_directory(channel: Channel) -> tuple[Mapping[str, Any], ...]:
    """The channel's chats, newest first, at most DIRECTORY_MAX_PAGES pages."""

    def load() -> tuple[Mapping[str, Any], ...]:
        collected: list[Mapping[str, Any]] = []
        for page in range(1, DIRECTORY_MAX_PAGES + 1):
            body = {"channelId": channel.id, "page": page, "limit": DIRECTORY_PAGE_SIZE}
            answer = kalagh.call(channel.integration, "chats/list", body)
            rows = _rows(answer, "chats")
            collected.extend(rows)
            total = answer.get("total") if isinstance(answer, dict) else None
            reached_total = isinstance(total, int) and len(collected) >= total
            if len(rows) < DIRECTORY_PAGE_SIZE or reached_total:
                break
        return tuple(collected)

    return cache.remember(("directory", channel.integration, channel.id), load)


def _ranked_in_channel(
    channel: Channel, typed: str, query: str
) -> list[tuple[Tier, Recipient]]:
    """Chats and contacts in one channel matching the name, chats first.

    The provider's search is a case-sensitive LIKE that folds nothing, so it
    alone can miss a second "Ali" written "ali" or "علي". Its chat hits are
    always merged with the scanned (and cached) chat list and compared folded
    here, so names that fold alike end up as a tie.
    """
    search_body = {"channelId": channel.id, "query": typed, "limit": SEARCH_LIMIT}
    chats_answer = kalagh.call(channel.integration, "chats/search", search_body)
    contacts_answer = kalagh.call(channel.integration, "contacts/search", search_body)
    found_chats = _rows(chats_answer, "chats")
    contact_rows = _rows(contacts_answer, "contacts")
    directory = _chat_directory(channel)
    chat_rows = {str(row["id"]): row for row in (*directory, *found_chats)}

    ranked: list[tuple[Tier, Recipient]] = []
    covered: set[str] = set()
    for row in chat_rows.values():
        tier = match_tier(query, row.get("name"))
        if tier is None:
            continue
        recipient = _chat_recipient(row, channel)
        covered.update(recipient.platform_ids)
        ranked.append((tier, recipient))
    for row in contact_rows:
        names = _contact_names(row)
        tier = _best_tier(query, names)
        if tier is None:
            continue
        recipient = _contact_recipient(row, channel)
        # A person with a chat is reached through that chat; their contact row
        # would only show up as a second candidate for the same human.
        if recipient.platform_ids & covered:
            continue
        ranked.append((tier, recipient))
    return ranked


def _to_confirm(ranked: Sequence[tuple[Tier, Recipient]]) -> Resolution:
    """A name never resolves on its own: its matches, best first (tier, then
    most recent activity), go back to be confirmed with the user. Names that
    fold to the same text share a tier, so neither is put ahead by spelling."""
    if not ranked:
        return Resolution(Status.NOT_FOUND)
    ordered = sorted(
        ranked,
        key=lambda pair: (pair[0], pair[1].last_message_at or ""),
        reverse=True,
    )
    labelled = tuple(replace(recipient, tier=tier) for tier, recipient in ordered)
    return Resolution(Status.CONFIRM, candidates=labelled[:MAX_CANDIDATES])


def _direct(field: Field, value: str, label: str, scope_: Scope) -> Resolution:
    """A phone number or username: no lookup, but the channel must be unambiguous."""
    recipients = tuple(
        Recipient(name=label, kind=Kind.PERSON, channel=c, field=field, value=value)
        for c in scope_.channels
    )
    if len(recipients) == 1:
        return Resolution(
            Status.FOUND, recipient=recipients[0], candidates=recipients, resolved_by=ResolvedBy.ID
        )
    channel_choices = tuple(replace(r, kind=Kind.CHANNEL, name=r.channel.label) for r in recipients)
    return Resolution(Status.CONFIRM, candidates=channel_choices, resolved_by=ResolvedBy.ID)


def _by_id(row_id: str, scope_: Scope) -> Resolution:
    """An exact chat or contact row id, confirmed to live on an allowed channel."""
    channels = {c.id: c for c in scope_.channels}
    integrations = tuple(dict.fromkeys(c.integration for c in scope_.channels))
    for integration in integrations:
        chat = _get_row(integration, "chats/get", {"chatId": row_id}, "chat")
        if chat and chat.get("channelId") in channels:
            recipient = _chat_recipient(chat, channels[chat["channelId"]])
            return Resolution(Status.FOUND, recipient=recipient, candidates=(recipient,))
        contact = _get_row(integration, "contacts/get", {"contactId": row_id}, "contact")
        if contact and contact.get("channelId") in channels:
            recipient = _contact_recipient(contact, channels[contact["channelId"]])
            return Resolution(Status.FOUND, recipient=recipient, candidates=(recipient,))
    return Resolution(Status.NOT_FOUND)


def _get_row(integration: str, method: str, body: Mapping[str, Any], key: str) -> Mapping[str, Any] | None:
    try:
        answer = kalagh.call(integration, method, body)
    except KalaghError as exc:
        if exc.status == NOT_FOUND_STATUS:
            return None
        raise
    row = answer.get(key) if isinstance(answer, dict) else None
    return row if isinstance(row, dict) and row.get("id") else None


def _check_to(to: str | None) -> str:
    typed = (to or "").strip()
    if not typed:
        raise KalaghError("invalid_recipient", "`to` is empty")
    if len(typed) > MAX_TO_LENGTH:
        raise KalaghError("invalid_recipient", f"`to` is longer than {MAX_TO_LENGTH} characters")
    return typed


def _chat_type(chat_type: str | None) -> Kind | None:
    if chat_type is None or not chat_type.strip():
        return None
    word = chat_type.strip().lower()
    if word == Kind.PERSON.value:
        return Kind.PERSON
    if word == Kind.GROUP.value:
        return Kind.GROUP
    raise KalaghError("invalid_chat_type", "chat_type must be 'person' or 'group'")


def resolve(
    to: str | None,
    platform: str | None = None,
    chat_type: str | None = None,
    integration: str | None = None,
    channel: str | None = None,
    use_aliases: bool = True,
) -> tuple[Scope, Resolution]:
    """Who `to` means. Sends nothing. Raises KalaghError for a request it cannot serve.

    FOUND comes only from a saved alias (no provider call), an explicit chat
    or contact id, or a +phone / @username on a single channel. A name with no
    alias always comes back as CONFIRM with its candidates, because the user
    confirms once which channel and chat a name means.
    """
    typed = _check_to(to)
    wanted_kind = _chat_type(chat_type)
    is_name = not (_USERNAME.fullmatch(typed) or _phone(typed) or _UUID.fullmatch(typed))
    if is_name and use_aliases:
        remembered = _alias_hit(typed, platform, wanted_kind, integration, channel)
        if remembered is not None:
            return remembered
    scope_ = scope(platform, integration, channel)

    username = _USERNAME.fullmatch(typed)
    if username:
        if scope_.platform in _NO_USERNAME_PLATFORMS:
            raise KalaghError(
                "username_unsupported", f"{scope_.platform} has no usernames; use a name or number"
            )
        handle = username.group(1)
        return scope_, _direct(Field.USERNAME, handle, typed, scope_)
    phone = _phone(typed)
    if phone:
        return scope_, _direct(Field.PHONE, phone, typed, scope_)
    if _UUID.fullmatch(typed):
        by_id = _by_id(typed, scope_)
        return scope_, replace(by_id, resolved_by=ResolvedBy.ID)

    query = fold(typed)
    ranked = [
        pair
        for c in scope_.channels
        for pair in _ranked_in_channel(c, typed, query)
        if wanted_kind is None or pair[1].kind is wanted_kind
    ]
    return scope_, _to_confirm(ranked)


def _alias_matches(
    alias: kalagh_aliases.Alias,
    kind: Kind | None,
    integration: str | None,
    channel: str | None,
) -> bool:
    if kind is not None and alias.kind != kind.value:
        return False
    if integration and alias.integration != integration:
        return False
    if channel and channel.strip():
        wanted = channel.strip()
        return alias.channel_id == wanted or fold(alias.channel_title) == fold(wanted)
    return True


def _alias_hit(
    typed: str,
    platform: str | None,
    kind: Kind | None,
    integration: str | None,
    channel: str | None,
) -> tuple[Scope, Resolution] | None:
    """The remembered recipient for this exact name, without asking the provider.

    With no platform given, an alias is used only when exactly one platform
    is configured; otherwise the caller must say which (platform_required).
    """
    wanted_platform = normalize_platform(platform) or _configured_platform(integration)
    if wanted_platform is None:
        return None
    folded = fold(typed)
    stored = kalagh_aliases.find(folded, wanted_platform)
    usable = tuple(a for a in stored if _alias_matches(a, kind, integration, channel))
    if len(usable) != 1:
        return None
    alias = usable[0]
    try:
        kalagh.get_integration(alias.integration)
    except KalaghError:
        # The integration was removed on this machine; ask the provider instead.
        return None
    remembered_channel = Channel(
        integration=alias.integration,
        id=alias.channel_id,
        title=alias.channel_title,
        platform=alias.platform_group,
        platform_name=alias.platform_name,
    )
    field, value = (
        (Field.CHAT, alias.chat_id) if alias.chat_id else (Field.CONTACT, str(alias.contact_id))
    )
    recipient = Recipient(
        name=alias.display_name,
        kind=Kind(alias.kind),
        channel=remembered_channel,
        field=field,
        value=value,
        tier=Tier.EXACT,
    )
    kalagh_aliases.touch(alias.alias_folded, alias.platform_group)
    scope_ = Scope(platform=alias.platform_group, channels=(remembered_channel,))
    resolution = Resolution(
        Status.FOUND,
        recipient=recipient,
        candidates=(recipient,),
        resolved_by=ResolvedBy.ALIAS,
        alias=alias,
    )
    return scope_, resolution


def _configured_platform(integration: str | None) -> str | None:
    """The one platform the integrations speak (public /info, cached), or None
    when none answers. Several platforms raise platform_required."""
    integrations = (
        (kalagh.get_integration(integration),) if integration else kalagh.list_integrations()
    )
    detected = (integration_platform(candidate) for candidate in integrations)
    families = frozenset(found.family for found in detected if found is not None)
    if len(families) > 1:
        raise KalaghError(
            "platform_required",
            f"several platforms are configured ({', '.join(sorted(families))}); pass platform=",
        )
    return next(iter(families), None)


def _new_alias(display: str, recipient: Recipient, platform: str) -> kalagh_aliases.NewAlias:
    is_chat = recipient.field is Field.CHAT
    return kalagh_aliases.NewAlias(
        alias_folded=fold(display),
        alias_display=display.strip(),
        platform_group=platform,
        integration=recipient.channel.integration,
        channel_id=recipient.channel.id,
        channel_title=recipient.channel.title,
        platform_name=recipient.channel.platform_name,
        chat_id=recipient.value if is_chat else None,
        contact_id=None if is_chat else recipient.value,
        kind=recipient.kind.value,
        display_name=recipient.name,
    )


def check_remember_as(remember_as: str | None) -> str | None:
    if remember_as is None or not remember_as.strip():
        return None
    name = remember_as.strip()
    if len(name) > kalagh_aliases.MAX_ALIAS_LENGTH:
        raise KalaghError(
            "invalid_alias", f"remember_as may be at most {kalagh_aliases.MAX_ALIAS_LENGTH} characters"
        )
    if _USERNAME.fullmatch(name) or _phone(name) or _UUID.fullmatch(name):
        raise KalaghError("invalid_alias", "remember_as must be a name, not a number, @username or id")
    return name


def remember(remember_as: str | None, scope_: Scope, resolution: Resolution) -> None:
    """After a successful send or read: save the name the user confirmed.

    Only `remember_as` saves a name - it is passed after the user confirmed
    which channel and chat they meant. Nothing is learned on its own.
    """
    recipient = resolution.recipient
    if not remember_as or recipient is None:
        return
    confirmed = _new_alias(remember_as, recipient, scope_.platform)
    kalagh_aliases.save(confirmed)


def forget_alias(alias: str, platform: str | None = None) -> int:
    """Drop a remembered name, on one platform or on all. Returns how many."""
    typed = _check_to(alias)
    folded = fold(typed)
    platform_group = normalize_platform(platform)
    return kalagh_aliases.delete(folded, platform_group)


def aliases(query: str | None = None) -> dict[str, Any]:
    part = fold(query) if query and query.strip() else None
    rows = kalagh_aliases.listing(part)
    return {"count": len(rows), "aliases": [row.as_dict() for row in rows]}


@dataclass(frozen=True)
class Attempt:
    """The outcome of resolving and then acting on the recipient once."""

    scope: Scope
    resolution: Resolution
    answer: Any = None
    stale_alias: kalagh_aliases.Alias | None = None


def _is_stale(exc: KalaghError) -> bool:
    """True only when the provider says the chat, contact or channel itself is
    gone (`404 Chat not found` and its two siblings). A `Message not found`
    from a bad reply_to, or a network, auth or validation failure, says
    nothing about the stored id."""
    return exc.status == NOT_FOUND_STATUS and _STALE_TARGET.match(exc.message) is not None


def attempt(
    to: str | None,
    platform: str | None,
    chat_type: str | None,
    integration: str | None,
    channel: str | None,
    action: Callable[[Recipient], T],
    remember_as: str | None = None,
) -> Attempt:
    """Resolve `to` and run `action` on it once.

    A saved alias whose chat, contact or channel the provider no longer knows
    is deleted and NOT used to guess again: the name is looked up only to
    offer candidates, and the user confirms afresh.
    """
    scope_, resolution = resolve(to, platform, chat_type, integration, channel)
    if resolution.recipient is None:
        return Attempt(scope_, resolution)
    if remember_as and resolution.recipient.field not in (Field.CHAT, Field.CONTACT):
        raise KalaghError("remember_needs_chat", "remember_as needs a chat or contact, not a number")
    try:
        answer = action(resolution.recipient)
    except KalaghError as exc:
        stale_alias = resolution.alias
        if stale_alias is None or not _is_stale(exc):
            raise
        kalagh_aliases.delete(stale_alias.alias_folded, stale_alias.platform_group)
        stale_channel = resolution.recipient.channel
        cache.drop(("directory", stale_channel.integration, stale_channel.id))
        scope_, candidates = resolve(
            to, platform, chat_type, integration, channel, use_aliases=False
        )
        return Attempt(scope_, candidates, stale_alias=stale_alias)
    return Attempt(scope_, resolution, answer)


def _found_how(result: dict[str, Any], outcome: Attempt) -> dict[str, Any]:
    result["resolved_by"] = outcome.resolution.resolved_by.value
    stale = outcome.stale_alias
    if stale is not None:
        result["stale_alias"] = (
            f"the saved name {stale.alias_display!r} pointed at {stale.display_name!r}, "
            "which no longer exists; it was removed - confirm the chat with the user"
        )
    return outcome.scope.note(result)


# ---------- what is sent ----------


@dataclass(frozen=True)
class MediaFile:
    """A local file to upload through the multipart route, held open from the
    moment it is judged until it is uploaded, so both read the same file."""

    path: Path
    name: str
    mime: str
    size: int
    handle: BinaryIO


@dataclass(frozen=True)
class MediaUrl:
    """A public URL the provider fetches itself and attaches."""

    url: str
    name: str | None
    mime: str | None


def _is_url(entry: str) -> bool:
    return "://" in entry


def _media_file(raw: str, confirm_sensitive: bool) -> MediaFile:
    """Open, judge and keep open one local file. The caller closes `handle`."""
    expanded = Path(raw).expanduser()
    try:
        # Symlinks are resolved before any check, so a link cannot reach a
        # blocked folder under an innocent name.
        path = expanded.resolve(strict=True)
    except (FileNotFoundError, RuntimeError) as exc:
        raise KalaghError("media_not_found", f"no such file: {expanded.name}") from exc
    protected = KalaghError("media_protected", f"{path.name} is in a protected folder and is never sent")
    if kalagh_files.is_blocked(path):
        raise protected
    try:
        descriptor, status = kalagh_files.open_regular(path)
    except ValueError as exc:
        raise KalaghError("media_not_a_file", f"not a regular file: {path.name}") from exc
    except OSError as exc:
        raise KalaghError("media_not_found", f"cannot open {path.name}") from exc
    handle = os.fdopen(descriptor, "rb")
    try:
        _judge(handle, path, status, confirm_sensitive, protected)
    except BaseException:
        handle.close()
        raise
    guessed, _ = mimetypes.guess_type(path.name)
    mime = guessed or "application/octet-stream"
    return MediaFile(path=path, name=path.name, mime=mime, size=status.st_size, handle=handle)


def _judge(
    handle: BinaryIO,
    path: Path,
    status: os.stat_result,
    confirm_sensitive: bool,
    protected: KalaghError,
) -> None:
    """Refuse a blocked file always, a sensitive one unless confirmed, and a
    file that is no longer the one at `path` (swapped after resolving)."""
    try:
        current = os.stat(path)
    except OSError as exc:
        raise KalaghError("media_not_found", f"no such file: {path.name}") from exc
    opened = kalagh_files.Identity.of(status)
    if kalagh_files.Identity.of(current) != opened:
        raise KalaghError("media_changed", f"{path.name} changed while it was checked; send it again")
    verdict = kalagh_files.inspect(handle.fileno(), path)
    match verdict.tier:
        case kalagh_files.FileTier.BLOCKED:
            raise protected
        case kalagh_files.FileTier.SENSITIVE if not confirm_sensitive:
            raise KalaghError(
                "confirm_sensitive_required",
                f"{path.name} was not sent: {verdict.reason}. Pass confirm_sensitive=true "
                "only if the user asked, in their own message, to send this file.",
            )
        case kalagh_files.FileTier.SENSITIVE | kalagh_files.FileTier.FREE:
            return


def _media_url(raw: str) -> MediaUrl:
    if len(raw) > MAX_URL_LENGTH:
        raise KalaghError("invalid_url", f"a URL may be at most {MAX_URL_LENGTH} characters")
    parsed = urlparse(raw)
    if parsed.scheme not in _URL_SCHEMES or not parsed.hostname:
        raise KalaghError("invalid_url", "only absolute http(s) URLs can be sent")
    if parsed.username or parsed.password:
        raise KalaghError("invalid_url", "a URL must not carry credentials")
    url_path = unquote(parsed.path)
    name = PurePosixPath(url_path).name or None
    mime, _ = mimetypes.guess_type(name) if name else (None, None)
    return MediaUrl(url=raw, name=name, mime=mime)


def _local_files(entries: Sequence[str], confirm_sensitive: bool) -> tuple[MediaFile, ...]:
    """Every file opened and judged; on any refusal the ones opened are closed."""
    with ExitStack() as opened:
        files = tuple(
            _owned(opened, _media_file(entry, confirm_sensitive)) for entry in entries
        )
        total = sum(f.size for f in files)
        if total > MEDIA_UPLOAD_LIMIT_BYTES:
            raise KalaghError(
                "payload_too_large",
                f"media is {total} bytes; at most {MEDIA_UPLOAD_LIMIT_BYTES} per message",
                413,
            )
        opened.pop_all()
    return files


def _owned(stack: ExitStack, file: MediaFile) -> MediaFile:
    stack.callback(file.handle.close)
    return file


def message_type(mime: str | None, as_voice: bool) -> MessageType:
    """The MessageType of a file from its MIME type, as the provider derives it."""
    if as_voice:
        return MessageType.VOICE
    major = (mime or "").split("/", 1)[0]
    match major:
        case "image":
            return MessageType.IMAGE
        case "video":
            return MessageType.VIDEO
        case "audio":
            return MessageType.AUDIO
        case _:
            return MessageType.DOCUMENT


def location_body(location: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(location, Mapping):
        raise KalaghError("invalid_location", "location must be {lat, lng, name?, address?}")
    latitude = location.get("lat", location.get("latitude"))
    longitude = location.get("lng", location.get("longitude"))
    numbers = (latitude, longitude)
    if not all(isinstance(n, int | float) and not isinstance(n, bool) for n in numbers):
        raise KalaghError("invalid_location", "location needs numeric lat and lng")
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise KalaghError("invalid_location", "lat must be within ±90 and lng within ±180")
    body: dict[str, Any] = {"latitude": latitude, "longitude": longitude}
    for key in ("name", "address"):
        value = location.get(key)
        if isinstance(value, str) and value.strip():
            body[key] = value.strip()
    return body


def _vcard_text(value: str) -> str:
    # A vCard is line-based: a newline or control character in a value would
    # start a property the caller never wrote.
    cleaned = "".join(ch for ch in value if ch.isprintable())
    return cleaned.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").strip()


def contact_body(contact: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(contact, Mapping):
        raise KalaghError("invalid_contact", "contact must be {name, phone} or {displayName, vcard}")
    vcard = contact.get("vcard")
    display = contact.get("displayName") or contact.get("name")
    if not isinstance(display, str) or not display.strip():
        raise KalaghError("invalid_contact", "contact needs a name")
    if isinstance(vcard, str) and vcard.strip():
        return {"displayName": display.strip(), "vcard": vcard}
    phone = contact.get("phone")
    digits = re.sub(r"\D", "", phone) if isinstance(phone, str) else ""
    if not _CARD_PHONE_MIN_DIGITS <= len(digits) <= _PHONE_MAX_DIGITS:
        raise KalaghError("invalid_contact", "contact needs a phone number or a vcard")
    name = _vcard_text(display)
    built = "\n".join((
        "BEGIN:VCARD",
        "VERSION:3.0",
        f"FN:{name}",
        f"TEL;type=CELL;waid={digits}:+{digits}",
        "END:VCARD",
    ))
    return {"displayName": display.strip(), "vcard": built}


@dataclass(frozen=True)
class Outgoing:
    """One validated message, ready to address to a resolved recipient."""

    text: str | None = None
    files: tuple[MediaFile, ...] = ()
    urls: tuple[MediaUrl, ...] = ()
    as_voice: bool = False
    location: Mapping[str, Any] | None = None
    contact: Mapping[str, str] | None = None
    reply_to: str | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        for file in self.files:
            file.handle.close()


def _clean_text(text: str | None) -> str | None:
    return text if isinstance(text, str) and text.strip() else None


def outgoing(
    text: str | None,
    location: Mapping[str, Any] | None,
    contact: Mapping[str, Any] | None,
    reply_to: str | None,
) -> Outgoing:
    """Check a text, location or contact message before anyone is looked up."""
    clean_text = _clean_text(text)
    if location and contact:
        raise KalaghError("one_kind_per_send", "send a location or a contact - one per call")
    if (location or contact) and clean_text:
        raise KalaghError(
            "one_kind_per_send", "text cannot ride on a location or contact; send it separately"
        )
    if not (clean_text or location or contact):
        raise KalaghError("empty_message", "nothing to send: give text, location or contact")
    return Outgoing(
        text=clean_text,
        location=location_body(location) if location else None,
        contact=contact_body(contact) if contact else None,
        reply_to=(reply_to or "").strip() or None,
    )


def media_outgoing(
    files: str | Sequence[str] | None,
    caption: str | None,
    as_voice: bool,
    confirm_sensitive: bool = False,
) -> Outgoing:
    """Check a media message: local paths or http(s) URLs, never both.

    `confirm_sensitive` lets a local file outside the free tier through (see
    kalagh_files); it has no effect on URLs, which the provider fetches.
    """
    raw = (files,) if isinstance(files, str) else tuple(files or ())
    entries = tuple(entry.strip() for entry in raw if isinstance(entry, str) and entry.strip())
    if not entries or len(entries) != len(raw):
        raise KalaghError("invalid_media", "files must be a list of local paths or http(s) URLs")
    if len(entries) > MAX_MEDIA_FILES:
        raise KalaghError("too_many_files", f"at most {MAX_MEDIA_FILES} files per message")
    url_count = sum(1 for entry in entries if _is_url(entry))
    if 0 < url_count < len(entries):
        raise KalaghError(
            "mixed_media_kinds", "send local files and URLs in separate calls, not mixed"
        )
    urls = tuple(_media_url(entry) for entry in entries) if url_count else ()
    local = () if url_count else _local_files(entries, confirm_sensitive)
    if as_voice:
        mime = urls[0].mime if urls else local[0].mime
        if len(entries) != 1 or not (mime or "").startswith("audio/"):
            raise KalaghError("invalid_voice", "as_voice needs exactly one audio file")
    clean_caption = _clean_text(caption)
    return Outgoing(text=clean_caption, files=local, urls=urls, as_voice=as_voice)


def _voice_part(channel: Channel, file: MediaFile) -> tuple[str, bytes, str]:
    """The file as an Ogg/Opus voice note, converted by the provider when needed."""
    file.handle.seek(0)
    content = file.handle.read()
    if file.mime in _VOICE_READY_TYPES:
        return file.name, content, file.mime
    encoded = base64.b64encode(content).decode()
    body = {"fileBase64": encoded, "filename": file.name}
    answer = kalagh.call(channel.integration, "media/convert-voice", body)
    if not isinstance(answer, dict) or not isinstance(answer.get("file"), str):
        raise KalaghError("invalid_response", "media/convert-voice returned no file")
    try:
        converted = base64.b64decode(answer["file"], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise KalaghError("invalid_response", "media/convert-voice returned bad base64") from exc
    name = str(answer.get("filename") or f"{file.path.stem}.ogg")
    mime = str(answer.get("mimeType") or "audio/ogg")
    return name, converted, mime


def _send_files(recipient: Recipient, message: Outgoing) -> Any:
    channel = recipient.channel
    kind = message_type(message.files[0].mime, message.as_voice)
    form = {**recipient.target(), "messageType": str(int(kind))}
    if message.text:
        form["caption"] = message.text
    integration = kalagh.get_integration(channel.integration)
    if message.as_voice:
        voice = _voice_part(channel, message.files[0])
        return kalagh.post(integration, "messages/send-media", data=form, files=(("file", voice),))
    part_name = "file" if len(message.files) == 1 else "files"
    parts = tuple((part_name, (f.name, f.handle, f.mime)) for f in message.files)
    return kalagh.post(integration, "messages/send-media", data=form, files=parts)


def _url_attachment(item: MediaUrl, as_voice: bool) -> dict[str, Any]:
    kind = message_type(item.mime, as_voice)
    attachment: dict[str, Any] = {"type": _ATTACHMENT_TYPE[kind], "url": item.url}
    if item.mime:
        attachment["mimetype"] = item.mime
    if item.name:
        attachment["filename"] = item.name
    return attachment


def _send_urls(recipient: Recipient, message: Outgoing) -> Any:
    kind = message_type(message.urls[0].mime, message.as_voice)
    content: dict[str, Any] = {
        "type": int(kind),
        "attachments": [_url_attachment(item, message.as_voice) for item in message.urls],
    }
    if message.text:
        content["message"] = message.text
    body = {**recipient.target(), "content": content}
    try:
        return kalagh.call(recipient.channel.integration, "messages/send", body)
    except KalaghError as exc:
        if _OUTBOUND_REFUSED_MARKERS.search(exc.message):
            raise KalaghError(
                "url_not_public",
                "Kalagh only fetches public URLs; pass a local file path instead",
                exc.status,
            ) from exc
        raise


def deliver(recipient: Recipient, message: Outgoing) -> Any:
    """Send one message to one resolved recipient; returns the provider's answer."""
    integration = recipient.channel.integration
    if message.reply_to and recipient.field is not Field.CHAT:
        raise KalaghError("reply_needs_chat", "reply_to needs an existing chat, not a number or contact")
    reply = {"replyToMessageId": message.reply_to} if message.reply_to else {}
    if message.files:
        return _send_files(recipient, message)
    if message.urls:
        return _send_urls(recipient, message)
    if message.location:
        body = {**recipient.target(), **reply, "location": message.location}
        return kalagh.call(integration, "messages/send-location", body)
    if message.contact:
        body = {**recipient.target(), **reply, "contact": message.contact}
        return kalagh.call(integration, "messages/send-contact", body)
    content = {"type": int(MessageType.TEXT), "message": message.text}
    if message.reply_to:
        body = {
            "channelId": recipient.channel.id,
            "chatId": recipient.value,
            "messageId": message.reply_to,
            "content": content,
        }
        return kalagh.call(integration, "messages/reply", body)
    return kalagh.call(integration, "messages/send", {**recipient.target(), "content": content})


def _known_direct(recipient: Recipient) -> bool:
    """Whether a phone number or username belongs to a contact the channel knows."""
    wanted = recipient.value.removeprefix("+").casefold()
    query = {"channelId": recipient.channel.id, "query": wanted, "limit": SEARCH_LIMIT}
    answer = kalagh.call(recipient.channel.integration, "contacts/search", query)
    for row in _rows(answer, "contacts"):
        phone = re.sub(r"\D", "", str(row.get("phoneNumber") or ""))
        username = str(row.get("username") or "").casefold()
        if wanted in (phone, username):
            return True
    return False


def _refuse_media_to_a_stranger(recipient: Recipient, message: Outgoing) -> None:
    """Files to a number or username the channel has never seen need the
    caller's explicit say-so: a single call could otherwise send any file to
    anyone."""
    is_media = bool(message.files or message.urls)
    is_direct = recipient.field in (Field.PHONE, Field.USERNAME)
    if not (is_media and is_direct) or _known_direct(recipient):
        return
    raise KalaghError(
        "confirm_new_recipient_required",
        f"{recipient.name} is not a known contact. Pass confirm_new_recipient=true "
        "only if the user's own message gave this number or username.",
    )


def _sent_message(answer: Any) -> Mapping[str, Any]:
    message = answer.get("message") if isinstance(answer, dict) else None
    return message if isinstance(message, dict) else {}


def send(
    to: str | None,
    message: Outgoing,
    platform: str | None = None,
    chat_type: str | None = None,
    integration: str | None = None,
    channel: str | None = None,
    remember_as: str | None = None,
    confirm_new_recipient: bool = False,
) -> dict[str, Any]:
    """Resolve and send. Sends only on exactly one strong match.

    The answer is a summary built here; the provider's echo of the message
    (content, raw platform payload) never leaves this function.
    """
    alias_name = check_remember_as(remember_as)

    def act(recipient: Recipient) -> Any:
        if not confirm_new_recipient:
            _refuse_media_to_a_stranger(recipient, message)
        return deliver(recipient, message)

    outcome = attempt(
        to, platform, chat_type, integration, channel, act, remember_as=alias_name,
    )
    recipient = outcome.resolution.recipient
    if recipient is None:
        unresolved = outcome.resolution.as_dict(outcome.scope)
        return _found_how(unresolved, outcome)
    remember(alias_name, outcome.scope, outcome.resolution)
    sent = _sent_message(outcome.answer)
    return _found_how({
        "status": Status.SENT.value,
        "platform": outcome.scope.platform,
        "channel": recipient.channel.label[:MAX_NAME_LENGTH],
        "recipient": recipient.as_summary(),
        "message_id": str(sent["id"]) if sent.get("id") else None,
        "at": sent.get("createdAt") if isinstance(sent.get("createdAt"), str) else None,
    }, outcome)


def find(
    name: str | None,
    platform: str | None = None,
    chat_type: str | None = None,
) -> dict[str, Any]:
    """The matches for a name, with ids; sends nothing."""
    scope_, resolution = resolve(name, platform, chat_type)
    status = Status.FOUND if resolution.recipient else resolution.status
    return scope_.note({
        "status": status.value,
        "platform": scope_.platform,
        "resolved_by": resolution.resolved_by.value,
        "candidates": [candidate.as_candidate() for candidate in resolution.candidates],
    })


# ---------- reading ----------


def _snippet(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _media_summary(content: Mapping[str, Any]) -> dict[str, Any] | None:
    attachments = content.get("attachments")
    if not isinstance(attachments, list):
        return None
    files = tuple(
        a for a in attachments
        if isinstance(a, dict) and a.get("type") in _FILE_ATTACHMENT_KINDS
    )
    if not files:
        return None
    first = files[0]
    summary: dict[str, Any] = {"kind": _FILE_ATTACHMENT_KINDS[first["type"]]}
    caption = content.get("message")
    if isinstance(caption, str) and caption:
        summary["caption"], _ = _snippet(caption, READ_TEXT_LIMIT)
    file_name = first.get("filename")
    if isinstance(file_name, str) and file_name:
        summary["file_name"] = file_name[:READ_LABEL_LIMIT]
    if isinstance(first.get("size"), int | float):
        summary["size"] = first["size"]
    if len(files) > 1:
        summary["count"] = len(files)
    return summary


def _reply_summary(quoted: Any, row_ids: Mapping[str, str]) -> dict[str, Any] | None:
    """The quoted message. QuotedMessageDto names it by its PLATFORM id, which
    messages/reply does not accept; `id` (the row id reply_to takes) is given
    only when the quoted message is on the page read."""
    if not isinstance(quoted, dict):
        return None
    content = _mapping(quoted.get("content"))
    text = content.get("message")
    snippet, _ = _snippet(text if isinstance(text, str) else "", READ_SNIPPET_LIMIT)
    platform_id = quoted.get("messageId")
    summary: dict[str, Any] = {"platform_message_id": platform_id, "text_snippet": snippet}
    row_id = row_ids.get(platform_id) if isinstance(platform_id, str) else None
    if row_id:
        summary["id"] = row_id
    return summary


def _sender(row: Mapping[str, Any], chat: Recipient) -> dict[str, Any]:
    is_me = row.get("me") is True
    sender_id = row.get("senderPlatformId") or row.get("contactId") or None
    name = row.get("senderName")
    if is_me:
        name = "me"
    elif not name and chat.kind is Kind.PERSON:
        # A one-to-one message carries no sender name; the chat's is the peer's.
        name = chat.name
    label = name[:READ_LABEL_LIMIT] if isinstance(name, str) and name else None
    return {"name": label, "id": sender_id, "is_me": is_me}


def message_row(
    row: Mapping[str, Any], chat: Recipient, row_ids: Mapping[str, str] | None = None
) -> dict[str, Any]:
    content = _mapping(row.get("content"))
    type_code = content.get("type", row.get("type"))
    type_name = _MESSAGE_TYPE_NAMES.get(type_code, "unknown") if isinstance(type_code, int) else "unknown"
    compact: dict[str, Any] = {
        "id": row.get("id"),
        "at": row.get("createdAt"),
        "sender": _sender(row, chat),
        "type": type_name,
    }
    media = _media_summary(content)
    if media:
        compact["media"] = media
    else:
        text = content.get("message")
        if isinstance(text, str) and text:
            compact["text"], truncated = _snippet(text, READ_TEXT_LIMIT)
            if truncated:
                compact["truncated"] = True
    reply = _reply_summary(row.get("quoted"), row_ids or {})
    if reply:
        compact["reply_to"] = reply
    reactions = row.get("reactions")
    if isinstance(reactions, list) and reactions:
        shown = tuple(r for r in reactions if isinstance(r, dict))[:READ_MAX_REACTIONS]
        compact["reactions"] = [
            {"emoji": str(r.get("emoji") or "")[:READ_EMOJI_LIMIT], "count": r.get("count")}
            for r in shown
        ]
    return compact


def _parse_before(before: str | None) -> tuple[str | None, datetime | None]:
    """A message row id (a cursor) or an ISO time."""
    if before is None or not before.strip():
        return None, None
    value = before.strip()
    if _UUID.fullmatch(value):
        return value, None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise KalaghError("invalid_before", "before must be a message id or an ISO time") from exc
    return None, moment


def _created(row: Mapping[str, Any]) -> datetime | None:
    raw = row.get("createdAt")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _is_before(row: Mapping[str, Any], moment: datetime) -> bool:
    created = _created(row)
    if created is None:
        return False
    if created.tzinfo is None or moment.tzinfo is None:
        return created.replace(tzinfo=None) < moment.replace(tzinfo=None)
    return created < moment


def _list_page(chat: Recipient, limit: int, cursor: str | None) -> Mapping[str, Any]:
    body: dict[str, Any] = {"channelId": chat.channel.id, "chatId": chat.value, "limit": limit}
    if cursor:
        body["cursor"] = cursor
    answer = kalagh.call(chat.channel.integration, "messages/list", body)
    return answer if isinstance(answer, dict) else {}


def _page_before_time(
    chat: Recipient, limit: int, moment: datetime
) -> tuple[list[Mapping[str, Any]], Mapping[str, Any]]:
    """Stored rows older than `moment`, newest first, walking at most READ_MAX_SCAN_PAGES."""
    collected: list[Mapping[str, Any]] = []
    cursor: str | None = None
    page: Mapping[str, Any] = {}
    for _ in range(READ_MAX_SCAN_PAGES):
        page = _list_page(chat, READ_MAX_LIMIT, cursor)
        rows = _rows(page, "messages")
        collected.extend(row for row in rows if _is_before(row, moment))
        cursor = page.get("nextCursor")
        if len(collected) >= limit or not cursor:
            break
    return collected[:limit], {**page, "nextCursor": cursor if len(collected) >= limit else page.get("nextCursor")}


def _can_ask_for_history(page: Mapping[str, Any]) -> bool:
    return (
        page.get("canFetchHistory") is True
        and page.get("historyComplete") is not True
        and page.get("historyLoading") is not True
    )


@dataclass(frozen=True)
class ChatPage:
    rows: list[Mapping[str, Any]]
    page: Mapping[str, Any]
    history: dict[str, Any] | None = None


def _read_chat(
    target: Recipient,
    limit: int,
    cursor: str | None,
    moment: datetime | None,
    fetch_older: bool,
) -> ChatPage:
    if target.field is not Field.CHAT:
        raise KalaghError("no_chat", f"{target.name or 'this recipient'} has no stored conversation to read")
    if moment is not None:
        rows, page = _page_before_time(target, limit, moment)
        return ChatPage(rows, page)
    page = _list_page(target, limit, cursor)
    rows = list(_rows(page, "messages"))
    if not fetch_older or len(rows) >= limit or page.get("nextCursor") or not _can_ask_for_history(page):
        return ChatPage(rows, page)
    # The store holds fewer than asked: ask the platform for ONE older page
    # (it answers asynchronously), then read the store once more.
    started = kalagh.call(
        target.channel.integration,
        "messages/fetch-history",
        {"channelId": target.channel.id, "chatId": target.value, "limit": limit},
    )
    page = _list_page(target, limit, cursor)
    history = {
        "requested": True,
        "running": isinstance(started, dict) and started.get("running") is True,
        "note": "older messages arrive in the background; read again in a minute",
    }
    refreshed = list(_rows(page, "messages"))
    return ChatPage(refreshed, page, history)


def read(
    chat: str | None,
    platform: str | None = None,
    limit: int = READ_DEFAULT_LIMIT,
    sender: str | None = None,
    chat_type: str | None = None,
    integration: str | None = None,
    channel: str | None = None,
    before: str | None = None,
    remember_as: str | None = None,
    fetch_older: bool = True,
) -> dict[str, Any]:
    """The last `limit` messages of a chat, oldest first. Downloads no media.

    `fetch_older=False` never asks the platform for older history, even when
    the store holds fewer messages than asked.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= READ_MAX_LIMIT:
        raise KalaghError("invalid_limit", f"limit must be 1..{READ_MAX_LIMIT}")
    cursor, moment = _parse_before(before)
    alias_name = check_remember_as(remember_as)
    outcome = attempt(
        chat, platform, chat_type, integration, channel,
        lambda target: _read_chat(target, limit, cursor, moment, fetch_older),
        remember_as=alias_name,
    )
    target = outcome.resolution.recipient
    if target is None:
        unresolved = outcome.resolution.as_dict(outcome.scope)
        return _found_how(unresolved, outcome)
    remember(alias_name, outcome.scope, outcome.resolution)
    fetched: ChatPage = outcome.answer

    oldest_first = sorted(fetched.rows, key=lambda row: str(row.get("createdAt") or ""))
    row_ids = {
        str(row["platformId"]): str(row["id"])
        for row in oldest_first
        if row.get("platformId") and row.get("id")
    }
    compact = [message_row(row, target, row_ids) for row in oldest_first]
    answer: dict[str, Any] = {
        "status": "ok",
        "platform": outcome.scope.platform,
        "channel": target.channel.label,
        "chat": target.as_summary(),
        "fetched": len(compact),
    }
    if sender and sender.strip():
        wanted = fold(sender)
        compact = [m for m in compact if match_tier(wanted, m["sender"]["name"]) is not None]
        answer["matched"] = len(compact)
    kept = _newest_within(compact, answer)
    answer["messages"] = kept
    if len(kept) < len(compact):
        answer["truncated"] = True
    answer["has_older"] = bool(fetched.page.get("nextCursor")) or len(kept) < len(compact)
    if kept:
        answer["older_before"] = kept[0].get("id")
    if fetched.history:
        answer["history"] = fetched.history
    return _found_how(answer, outcome)


def _newest_within(rows: list[dict[str, Any]], envelope: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The newest rows that keep the answer under READ_MAX_OUTPUT_BYTES."""
    budget = READ_MAX_OUTPUT_BYTES - _json_size(envelope) - READ_ENVELOPE_HEADROOM
    kept: list[dict[str, Any]] = []
    for row in reversed(rows):
        size = _json_size(row)
        if size > budget:
            break
        budget -= size
        kept.append(row)
    kept.reverse()
    return kept


def _json_size(value: Any) -> int:
    encoded = json.dumps(value, ensure_ascii=False, default=str)
    return len(encoded.encode())
