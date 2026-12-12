"""Kalagh messaging providers: integrations, their API keys, and the REST calls.

A Kalagh provider is one deployment that connects one messaging platform
(a WhatsApp account, a Telegram Business bot) and serves one REST surface:
every operation is `POST <base>/api/kalagh/<group>/<method>` with a JSON body,
authenticated by the deployment's single `API_KEY` in the `x-api-key` header.
`GET /api/kalagh/health` and `/info` are public.

This is not a task platform, so it is not registered in `providers.registry`;
it only shares the credential store with asoode.

An *integration* is a name this machine gives one deployment. Its metadata is
one `app_settings` row per integration (`kalagh:integration:<name>`), and its
key is stored through `credentials.set_credential("kalagh", key, account=name)`.
Both live in the local SQLite registry, which is never part of the committed
`.agent-memory/` snapshot.

The key is write-only from the outside. It is set from the CLI (a hidden prompt
or stdin), it is sent only in a header, and everything that leaves this module -
a result, an error, a log line - carries at most its fingerprint.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from importlib import resources
from typing import Any
from urllib.parse import urlparse

import httpx

from memory_mcp.db.registry import (
    delete_setting,
    get_setting,
    registry_conn,
    set_setting,
)
from memory_mcp.providers.credentials import (
    clear_credential,
    get_credential,
    set_credential,
)

logger = logging.getLogger(__name__)

PROVIDER = "kalagh"
API_PREFIX = "/api/kalagh"
API_KEY_HEADER = "x-api-key"

CALL_TIMEOUT_SECONDS = 30.0
PROBE_TIMEOUT_SECONDS = 5.0

# body-parser's 100 KB default applies to every JSON route except the media
# utilities, which accept a base64 file up to the 64 MB media cap plus envelope
# headroom (PROVIDER-API.md section 4, "Size limits").
DEFAULT_BODY_LIMIT_BYTES = 100 * 1024
MEDIA_BODY_LIMIT_BYTES = 89_545_048
MEDIA_GROUP = "media"

# A remote error message is the platform's own text passed through; it is
# capped so a misbehaving deployment cannot flood a tool result.
MAX_ERROR_TEXT = 500

MAX_INTEGRATIONS = 200
# Below this a key is guessable; above it, four characters reveal nothing useful.
MIN_API_KEY_LENGTH = 20
KEY_LABEL_SUFFIX = 4

_SETTING_PREFIX = "kalagh:integration:"
_NAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# Irreversible operations, refused unless the caller passes confirm=True:
# - channels/delete hard-deletes the channel and every chat, message and file;
# - channels/terminate ends the platform pairing (a new QR scan is needed);
# - channels/unload drops the live session until someone restarts it;
# - channels/credentials/patch overwrites stored credentials with no history;
# - messages/delete deletes the message for everyone on the platform.
DESTRUCTIVE_METHODS = frozenset({
    "channels/delete",
    "channels/terminate",
    "channels/unload",
    "channels/credentials/patch",
    "messages/delete",
})

# Operations whose effect is visible to real people on the platform: a message
# arrives, a reaction or read receipt shows, a group roster changes.
REACHES_CONTACTS_METHODS = frozenset({
    "messages/send",
    "messages/send-location",
    "messages/send-contact",
    "messages/send-poll",
    "messages/send-event",
    "messages/send-interactive",
    "messages/reply",
    "messages/forward",
    "messages/react",
    "messages/remove-reaction",
    "messages/update",
    "messages/delete",
    "messages/mark-as-read",
    "messages/mark-messages-as-read",
    "chats/mark-as-read",
    "chats/create",
    "chats/add-participant",
    "chats/remove-participant",
    "contacts/block",
    "contacts/unblock",
})

CATALOGUE_RESOURCE = "kalagh_methods.json"


class KalaghError(Exception):
    """A failure a caller can act on: a stable `code`, a safe `message`, and
    the provider's HTTP status when there was one."""

    def __init__(self, code: str, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def as_dict(self) -> dict[str, Any]:
        answer: dict[str, Any] = {"error": self.message, "code": self.code}
        if self.status is not None:
            answer["status"] = self.status
        return answer


@dataclass(frozen=True)
class Integration:
    name: str
    base_url: str
    label: str
    created_at: str


@dataclass(frozen=True)
class MethodSpec:
    method: str
    summary: str
    fields: tuple[str, ...]

    @property
    def is_destructive(self) -> bool:
        return self.method in DESTRUCTIVE_METHODS

    @property
    def reaches_contacts(self) -> bool:
        return self.method in REACHES_CONTACTS_METHODS

    @property
    def body_limit(self) -> int:
        group = self.method.split("/", 1)[0]
        return MEDIA_BODY_LIMIT_BYTES if group == MEDIA_GROUP else DEFAULT_BODY_LIMIT_BYTES

    def as_dict(self) -> dict[str, Any]:
        return {
            "method": self.method,
            "summary": self.summary,
            "fields": list(self.fields),
            "destructive": self.is_destructive,
            "reaches_contacts": self.reaches_contacts,
        }


# ---------- validation ----------


def validate_name(name: str) -> str:
    candidate = (name or "").strip()
    if not _NAME_PATTERN.fullmatch(candidate):
        raise KalaghError(
            "invalid_name",
            "integration name must be 1-64 characters of a-z, 0-9, '-' or '_', "
            "starting with a letter or digit",
        )
    return candidate


def normalize_base_url(url: str) -> str:
    """An absolute https URL with no credentials, query or fragment.

    Plain http is accepted only for this machine: anywhere else the API key
    would cross the network unencrypted.
    """
    raw = (url or "").strip()
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise KalaghError("invalid_url", "base URL must be an absolute http(s) URL")
    if parsed.username or parsed.password:
        raise KalaghError("invalid_url", "base URL must not carry credentials")
    if parsed.query or parsed.fragment:
        raise KalaghError("invalid_url", "base URL must not carry a query or fragment")
    host = parsed.hostname.lower()
    if parsed.scheme == "http" and host not in _LOCAL_HOSTS:
        raise KalaghError(
            "insecure_url",
            "base URL must use https; plain http is only accepted for localhost",
        )
    return raw.rstrip("/")


def validate_api_key(key: str) -> str:
    candidate = (key or "").strip()
    if not candidate:
        raise KalaghError("invalid_key", "the API key is empty")
    if len(candidate) < MIN_API_KEY_LENGTH:
        raise KalaghError(
            "invalid_key", f"the API key is shorter than {MIN_API_KEY_LENGTH} characters"
        )
    if any(ch.isspace() for ch in candidate):
        raise KalaghError(
            "invalid_key", "the API key contains whitespace; paste the key alone"
        )
    return candidate


# ---------- integrations ----------


def _setting_key(name: str) -> str:
    return f"{_SETTING_PREFIX}{name}"


def _parse_integration(raw: str) -> Integration:
    record = json.loads(raw)
    return Integration(
        name=record["name"],
        base_url=record["base_url"],
        label=record.get("label", ""),
        created_at=record.get("created_at", ""),
    )


def add_integration(name: str, base_url: str, api_key: str, label: str = "") -> dict[str, Any]:
    """Store or replace an integration and its key. Returns the public view."""
    valid_name = validate_name(name)
    valid_url = normalize_base_url(base_url)
    valid_key = validate_api_key(api_key)
    record = {
        "name": valid_name,
        "base_url": valid_url,
        "label": (label or "").strip(),
        "created_at": datetime.now(UTC).isoformat(),
    }
    set_setting(_setting_key(valid_name), json.dumps(record))
    set_credential(PROVIDER, valid_key, account=valid_name)
    stored = Integration(
        name=valid_name,
        base_url=valid_url,
        label=record["label"],
        created_at=record["created_at"],
    )
    return public_view(stored, valid_key)


def remove_integration(name: str) -> bool:
    """Forget an integration and its key. True when there was one."""
    valid_name = validate_name(name)
    existed = delete_setting(_setting_key(valid_name))
    clear_credential(PROVIDER, account=valid_name)
    return existed


def get_integration(name: str) -> Integration:
    valid_name = validate_name(name)
    raw = get_setting(_setting_key(valid_name))
    if not raw:
        raise KalaghError("unknown_integration", f"no Kalagh integration named {valid_name!r}")
    return _parse_integration(raw)


def list_integrations() -> tuple[Integration, ...]:
    prefix_length = len(_SETTING_PREFIX)
    with registry_conn() as conn:
        rows = conn.execute(
            "SELECT value FROM app_settings WHERE substr(key, 1, ?) = ? "
            "ORDER BY key LIMIT ?",
            (prefix_length, _SETTING_PREFIX, MAX_INTEGRATIONS),
        ).fetchall()
    return tuple(_parse_integration(row["value"]) for row in rows if row["value"])


def _api_key(integration: Integration) -> str:
    key = get_credential(PROVIDER, integration.name)
    if not key:
        raise KalaghError(
            "no_api_key",
            f"no API key stored for {integration.name!r}; set it with "
            f"`memory-mcp kalagh add {integration.name} --url <base>`",
        )
    return key


def key_label(key: str | None) -> str | None:
    """The one form of a key that may be shown: its last four characters.

    No prefix: on a short key a prefix plus a suffix is most of the key.
    """
    candidate = (key or "").strip()
    if not candidate:
        return None
    return f"…{candidate[-KEY_LABEL_SUFFIX:]}"


def stored_key_label(name: str) -> str | None:
    key = get_credential(PROVIDER, name)
    return key_label(key)


def public_view(integration: Integration, key: str | None) -> dict[str, Any]:
    return {
        "name": integration.name,
        "base_url": integration.base_url,
        "label": integration.label,
        "key": key_label(key),
    }


# ---------- redaction ----------


def redact(text: str, key: str | None) -> str:
    """Replace every occurrence of the key with its fingerprint."""
    if not key or not text:
        return text
    return text.replace(key, f"<key {key_label(key)}>")


def _safe_error_text(text: str, key: str | None) -> str:
    redacted = redact(text, key)
    return redacted[:MAX_ERROR_TEXT]


# ---------- shaping an answer ----------

DEFAULT_MAX_OUTPUT_BYTES = 20_000
MIN_MAX_OUTPUT_BYTES = 1_000
MAX_MAX_OUTPUT_BYTES = 1_000_000
MAX_PROJECTION_FIELDS = 64
# A string this long made only of base64 characters (or a data: URL) is file
# content - a thumbnail, an avatar - that no caller reads as text.
BASE64_MIN_CHARS = 1024
BASE64_MAX_SPACE_RATIO = 100
_BASE64_BODY = re.compile(r"^(data:[\w.+-]+/[\w.+-]+(;[\w-]+=[\w-]+)*;base64,)?[A-Za-z0-9+/=\s]+$")


def strip_base64(value: Any) -> Any:
    """Replace every long base64 string with a placeholder that names its size."""
    if isinstance(value, str):
        # Prose is about one-sixth spaces; base64 has none, at most line breaks.
        looks_encoded = value.count(" ") * BASE64_MAX_SPACE_RATIO <= len(value)
        if len(value) >= BASE64_MIN_CHARS and looks_encoded and _BASE64_BODY.fullmatch(value):
            payload = value.split(",", 1)[-1]
            return f"<base64 {len(payload) * 3 // 4} bytes omitted>"
        return value
    if isinstance(value, list):
        return [strip_base64(item) for item in value]
    if isinstance(value, dict):
        return {key: strip_base64(item) for key, item in value.items()}
    return value


# A projection tree: each key maps to its sub-tree, or to WHOLE for "keep all".
_WHOLE: dict[str, Any] = {}


def _projection_tree(fields: Sequence[str]) -> dict[str, Any]:
    tree: dict[str, Any] = {}
    for path in fields:
        parts = tuple(part for part in path.strip().split(".") if part)
        if not parts:
            continue
        node = tree
        for part in parts[:-1]:
            child = node.get(part)
            if child is _WHOLE:
                break
            node = node.setdefault(part, {})
        else:
            node[parts[-1]] = _WHOLE
    return tree


def _apply_projection(value: Any, tree: Mapping[str, Any]) -> Any:
    if tree is _WHOLE:
        return value
    if isinstance(value, list):
        return [_apply_projection(item, tree) for item in value]
    if isinstance(value, dict):
        return {
            key: _apply_projection(value[key], sub)
            for key, sub in tree.items()
            if key in value
        }
    return value


def project(value: Any, fields: Sequence[str] | None) -> Any:
    """Keep only the dotted paths in `fields`; a list is projected per item."""
    if not fields:
        return value
    if len(fields) > MAX_PROJECTION_FIELDS:
        raise KalaghError("invalid_fields", f"at most {MAX_PROJECTION_FIELDS} fields")
    if not all(isinstance(field, str) for field in fields):
        raise KalaghError("invalid_fields", "fields must be dotted paths such as 'chats.id'")
    tree = _projection_tree(fields)
    return _apply_projection(value, tree)


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str).encode())


def _largest_list(value: Any) -> tuple[str | None, list[Any]] | None:
    """The list to cut: the value itself, or its largest top-level list."""
    if isinstance(value, list):
        return None, value
    if not isinstance(value, dict):
        return None
    lists = tuple((key, item) for key, item in value.items() if isinstance(item, list))
    if not lists:
        return None
    return max(lists, key=lambda pair: _size(pair[1]))


def _with_items(value: Any, key: str | None, items: list[Any]) -> Any:
    return items if key is None else {**value, key: items}


def fit(value: Any, max_bytes: int) -> dict[str, Any]:
    """`{"data": value}`, cut to whole list items when it is over `max_bytes`."""
    if _size(value) <= max_bytes:
        return {"data": value}
    found = _largest_list(value)
    if found is None:
        return {
            "data": None,
            "truncated": True,
            "note": f"the answer is over {max_bytes} bytes; narrow it with fields=",
        }
    key, items = found
    low, high = 0, len(items)
    while low < high:
        middle = (low + high + 1) // 2
        if _size(_with_items(value, key, items[:middle])) <= max_bytes:
            low = middle
        else:
            high = middle - 1
    return {
        "data": _with_items(value, key, items[:low]),
        "truncated": True,
        "total_items": len(items),
        "returned_items": low,
    }


def shape(value: Any, fields: Sequence[str] | None, max_bytes: int) -> dict[str, Any]:
    """Project, strip file content, then fit the answer to `max_bytes`."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or not (
        MIN_MAX_OUTPUT_BYTES <= max_bytes <= MAX_MAX_OUTPUT_BYTES
    ):
        raise KalaghError(
            "invalid_max_bytes",
            f"max_bytes must be {MIN_MAX_OUTPUT_BYTES}..{MAX_MAX_OUTPUT_BYTES}",
        )
    projected = project(value, fields)
    stripped = strip_base64(projected)
    return fit(stripped, max_bytes)


# ---------- the method catalogue ----------


@cache
def _catalogue_document() -> Mapping[str, Any]:
    raw = resources.files("memory_mcp.providers").joinpath(CATALOGUE_RESOURCE).read_text()
    return json.loads(raw)


@cache
def catalogue() -> Mapping[str, MethodSpec]:
    """The allowlisted methods, from the copy generated off the OpenAPI document."""
    entries = _catalogue_document()["methods"]
    specs = (
        MethodSpec(method=entry["method"], summary=entry["summary"], fields=tuple(entry["fields"]))
        for entry in entries
    )
    return {spec.method: spec for spec in specs}


def request_types(specs: tuple[MethodSpec, ...]) -> dict[str, list[str]]:
    """The nested request objects the given methods' fields name, transitively."""
    known: Mapping[str, list[str]] = _catalogue_document().get("types", {})
    types: dict[str, list[str]] = {}
    pending = [field.rsplit(": ", 1)[-1].removesuffix("[]") for spec in specs for field in spec.fields]
    while pending:
        name = pending.pop()
        if name in types or name not in known:
            continue
        types[name] = known[name]
        pending.extend(field.rsplit(": ", 1)[-1].removesuffix("[]") for field in known[name])
    return dict(sorted(types.items()))


def find_methods(query: str | None = None) -> tuple[MethodSpec, ...]:
    needle = (query or "").strip().lower()
    specs = tuple(catalogue().values())
    if not needle:
        return specs
    return tuple(
        spec for spec in specs
        if needle in spec.method or needle in spec.summary.lower()
    )


def _ref_name(reference: str) -> str:
    return reference.rsplit("/", 1)[-1]


def _field_type(schema: Mapping[str, Any]) -> str:
    reference = schema.get("$ref")
    if reference:
        return _ref_name(str(reference))
    if schema.get("type") == "array":
        items = schema.get("items", {})
        return f"{_field_type(items)}[]"
    return str(schema.get("type", "any"))


def _fields_of(schema: Mapping[str, Any]) -> tuple[str, ...]:
    required = frozenset(schema.get("required", ()))
    properties: Mapping[str, Any] = schema.get("properties", {})
    return tuple(
        f"{name}{'*' if name in required else ''}: {_field_type(prop)}"
        for name, prop in properties.items()
    )


def _references_in(schema: Mapping[str, Any]) -> tuple[str, ...]:
    """The component names a schema's properties point at, one level down."""
    found: list[str] = []
    for prop in schema.get("properties", {}).values():
        target = prop.get("items", prop) if prop.get("type") == "array" else prop
        reference = target.get("$ref")
        if reference:
            found.append(_ref_name(str(reference)))
    return tuple(found)


def _referenced_types(
    roots: tuple[str, ...], schemas: Mapping[str, Any]
) -> dict[str, list[str]]:
    """Every component reachable from `roots`, as `name: [fields]`."""
    types: dict[str, list[str]] = {}
    pending = list(roots)
    while pending:
        name = pending.pop()
        if name in types or name not in schemas:
            continue
        schema = schemas[name]
        types[name] = list(_fields_of(schema))
        pending.extend(_references_in(schema))
    return dict(sorted(types.items()))


def build_catalogue(spec: Mapping[str, Any]) -> dict[str, Any]:
    """The allowlist, from Kalagh's OpenAPI document.

    Every JSON `POST /api/kalagh/*` operation is included. The multipart
    `messages/send-media` is left out (a tool argument cannot carry an upload),
    as are the public GETs. `fields` lists the request body's properties as
    `name: type`, a trailing `*` on the name marking a required one; `types`
    holds the nested request objects those fields name (MessageContentDto ...).
    """
    schemas: Mapping[str, Any] = spec.get("components", {}).get("schemas", {})
    methods: list[dict[str, Any]] = []
    nested: list[str] = []
    for path, operations in spec.get("paths", {}).items():
        if not path.startswith(f"{API_PREFIX}/"):
            continue
        operation = operations.get("post")
        if operation is None:
            continue
        content = operation.get("requestBody", {}).get("content", {})
        body = content.get("application/json")
        if body is None:
            continue
        schema = body.get("schema", {})
        reference = schema.get("$ref")
        if reference:
            schema = schemas.get(_ref_name(str(reference)), {})
        nested.extend(_references_in(schema))
        methods.append({
            "method": path[len(API_PREFIX) + 1:],
            "summary": operation.get("summary", "").strip(),
            "fields": list(_fields_of(schema)),
        })
    methods.sort(key=lambda entry: entry["method"])
    return {
        "methods": methods,
        "types": _referenced_types(tuple(nested), schemas),
    }


# ---------- HTTP ----------


def _client(base_url: str, timeout: float) -> httpx.Client:
    # verify stays at httpx's default (on); redirects are not followed, because
    # a redirect would re-send x-api-key to wherever it points.
    return httpx.Client(base_url=base_url, timeout=timeout, follow_redirects=False)


def _decode_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise KalaghError(
            "invalid_response", "the provider answered with something that is not JSON",
            response.status_code,
        ) from exc


def _remote_error(response: httpx.Response, key: str | None) -> KalaghError:
    status = response.status_code
    message = f"the provider answered HTTP {status}"
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and isinstance(body.get("error"), str):
        message = body["error"]
    return KalaghError(f"http_{status}", _safe_error_text(message, key), status)


def probe(integration: Integration, path: str) -> dict[str, Any]:
    """One public GET (`health`, `info`). No key is sent: neither needs one."""
    try:
        with _client(integration.base_url, PROBE_TIMEOUT_SECONDS) as client:
            response = client.get(f"{API_PREFIX}/{path}")
    except httpx.TimeoutException:
        return KalaghError("timeout", f"{path} timed out").as_dict()
    except httpx.HTTPError as exc:
        return KalaghError("unreachable", f"{path} failed: {type(exc).__name__}").as_dict()
    if not response.is_success:
        return _remote_error(response, None).as_dict()
    try:
        return {"ok": True, "data": _decode_json(response)}
    except KalaghError as exc:
        return exc.as_dict()


def call(
    integration_name: str,
    method: str,
    payload: Mapping[str, Any] | None = None,
    confirm: bool = False,
) -> Any:
    """Run one allowlisted operation and return the provider's answer.

    REST answers success unwrapped (the body IS the result) and failure as
    `{success: false, error, code}`; both are mapped here. Raises KalaghError.
    """
    spec = catalogue().get((method or "").strip().strip("/"))
    if spec is None:
        raise KalaghError(
            "method_not_allowed",
            f"{method!r} is not an allowed Kalagh method; see kalagh_methods",
        )
    if spec.is_destructive and not confirm:
        raise KalaghError(
            "confirm_required",
            f"{spec.method} cannot be undone; call again with confirm=true "
            "once the user has agreed",
        )
    if payload is not None and not isinstance(payload, Mapping):
        raise KalaghError("invalid_payload", "payload must be a JSON object")
    try:
        body = json.dumps(dict(payload or {}), ensure_ascii=False).encode()
    except (TypeError, ValueError) as exc:
        raise KalaghError("invalid_payload", "payload must be JSON-serialisable") from exc
    if len(body) > spec.body_limit:
        raise KalaghError(
            "payload_too_large",
            f"payload is {len(body)} bytes; {spec.method} accepts at most {spec.body_limit}",
            413,
        )

    integration = get_integration(integration_name)
    return post(integration, spec.method, content=body, content_type="application/json")


def post(
    integration: Integration,
    method: str,
    *,
    content: bytes | None = None,
    content_type: str | None = None,
    data: Mapping[str, str] | None = None,
    files: Sequence[tuple[str, tuple[str, Any, str]]] | None = None,
) -> Any:
    """POST one already-validated method and map the answer. Raises KalaghError.

    Either `content` (a JSON body, with its `content_type`) or `data` + `files`
    (a multipart form, whose boundary httpx sets) is sent. Callers outside this
    module go through `call` or a dedicated sender that has checked the method.
    """
    key = _api_key(integration)
    headers = {API_KEY_HEADER: key}
    if content_type:
        headers["Content-Type"] = content_type
    started = time.monotonic()
    try:
        with _client(integration.base_url, CALL_TIMEOUT_SECONDS) as client:
            response = client.post(
                f"{API_PREFIX}/{method}",
                content=content,
                data=data,
                files=files,
                headers=headers,
            )
    except httpx.TimeoutException as exc:
        raise KalaghError(
            "timeout", f"{method} timed out after {CALL_TIMEOUT_SECONDS:.0f}s"
        ) from exc
    except httpx.HTTPError as exc:
        raise KalaghError(
            "unreachable", f"{method} failed: {type(exc).__name__}"
        ) from exc
    elapsed_ms = int((time.monotonic() - started) * 1000)
    # Only the integration, the method and the outcome are logged: the payload
    # and the answer carry people's messages and numbers.
    logger.info(
        "kalagh %s %s -> %s in %dms",
        integration.name, method, response.status_code, elapsed_ms,
    )
    if not response.is_success:
        raise _remote_error(response, key)
    answer = _decode_json(response)
    if isinstance(answer, dict) and answer.get("success") is False:
        status = answer.get("code") if isinstance(answer.get("code"), int) else response.status_code
        error = answer.get("error")
        message = error if isinstance(error, str) else "the provider refused"
        raise KalaghError(f"http_{status}", _safe_error_text(message, key), status)
    return answer


def describe(integration: Integration) -> dict[str, Any]:
    """The public view of one integration plus its live health and info."""
    key = get_credential(PROVIDER, integration.name)
    view = public_view(integration, key)
    view["health"] = probe(integration, "health")
    info = probe(integration, "info")
    view["info"] = info
    data = info.get("data") if info.get("ok") else None
    name = data.get("platformName") if isinstance(data, dict) else None
    view["platformName"] = name if isinstance(name, str) else None
    return view


def check(integration_name: str) -> dict[str, Any]:
    """health, info, and the cheapest authenticated call: one channel."""
    integration = get_integration(integration_name)
    report = describe(integration)
    try:
        channels = call(integration.name, "channels/list", {"page": 1, "limit": 1})
        report["auth"] = {"ok": True, "channels_total": _total(channels)}
    except KalaghError as exc:
        report["auth"] = exc.as_dict()
    return report


def _total(answer: Any) -> Any:
    if isinstance(answer, dict):
        return answer.get("total")
    return None


def describe_all() -> tuple[dict[str, Any], ...]:
    integrations = list_integrations()
    return tuple(describe(integration) for integration in integrations)
