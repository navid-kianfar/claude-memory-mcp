"""REST client for asoode: the outbound half of the bridge.

Every asoode route is a POST with a JSON body - no query strings anywhere - and
every response is an `OperationResult` envelope, `{status, data, message?}`, where
status 2 is success and anything else is a failure the HTTP status code will not
tell you about (a 201 can still carry status 7, Validation). `_post` collapses
both failure modes into one `AsoodeError`, so callers never inspect an envelope.

Auth is the machine-wide PAT from `memory_mcp.asoode` - `Authorization: Bearer
asoode_pat_…`. `from_settings()` is the only constructor most callers want; it
resolves the endpoints and the token together and fails loudly if no PAT is set.

Idempotency is the reason this can be re-run safely: work packages, lists and
tasks all take a caller-supplied `externalRef`, unique per parent, and repeating a
create with the same value returns the existing row instead of a duplicate. The
bridge passes the local UUID, so "push everything again" is a no-op rather than a
second copy of the board.
"""

from collections.abc import Sequence
from typing import Any

import httpx

from memory_mcp.providers.base import (
    ProviderAuthError, ProviderError, ProviderNotFoundError, TransientProviderError,
)

from memory_mcp.asoode import get_endpoints, get_pat

# asoode's BoardTemplate enum (app.enum.ts:80).
BOARD_KANBAN = 5

# asoode's WorkPackageTaskState (app.enum.ts:283) keyed by the local TaskState
# value - the two vocabularies are the same list, which is why this is a plain
# lookup and not a translation with a fallback.
STATE_TO_ORDINAL = {
    "todo": 1,
    "in_progress": 2,
    "done": 3,
    "paused": 4,
    "blocked": 5,
    "cancelled": 6,
    "duplicate": 7,
    "incomplete": 8,
    "blocker": 9,
}
ORDINAL_TO_STATE = {v: k for k, v in STATE_TO_ORDINAL.items()}

# Local priority (0 = normal .. 3 = highest) onto asoode's five-step
# WorkPackageTaskObjectiveValue (app.enum.ts:301, 1 = BarelyValuable .. 5 =
# ExtremelyValuable). 0 maps to asoode's own default (schema.prisma: @default(1))
# so an untouched local task and an untouched remote one agree.
PRIORITY_TO_OBJECTIVE = {0: 1, 1: 2, 2: 4, 3: 5}
OBJECTIVE_TO_PRIORITY = {1: 0, 2: 1, 3: 1, 4: 2, 5: 3}

# POST /tasks/bulk caps an explicit `ids` selector at 500 (BULK_TASK_IDS_MAX in
# apps/backend/src/common/dto/task.dto.ts); a longer list is sent in chunks.
BULK_IDS_MAX = 500

# The action `type`s POST /tasks/bulk accepts (BULK_TASK_ACTION_TYPES, same file).
BULK_ACTION_TYPES = frozenset({"archive", "unarchive", "move", "set-state", "remove"})

# POST /tasks/summary takes at most this many ids per call; a longer list is
# sent in chunks.
SUMMARY_IDS_MAX = 100

# The lean read options asoode added on 2026-11-26, snake_case kwarg -> camelCase
# body key, per route. Each `include*` flag overrides the view's default, and a
# key the flags exclude is LEFT OUT of the answer rather than sent as [].
VIEW_FULL = "full"
VIEW_SUMMARY = "summary"
TASK_DETAIL_OPTIONS = {
    "view": "view",
    "include_description": "includeDescription",
    "include_comments": "includeComments",
    "comments_take": "commentsTake",
    "include_sub_tasks": "includeSubTasks",
    "sub_tasks_view": "subTasksView",
    "include_attachments": "includeAttachments",
    "include_time_spents": "includeTimeSpents",
    "include_votes": "includeVotes",
    "include_custom_fields": "includeCustomFields",
}
WORK_PACKAGE_OPTIONS = {
    "view": "view",
    "states": "states",
    "list_id": "listId",
    "include_description": "includeDescription",
    "include_sub_tasks": "includeSubTasks",
}

# The import routes carry a whole board in one body and validate it against
# the database before answering, so they get far longer than a card call.
IMPORT_TIMEOUT = 120.0

# How a server that predates the lean options refuses them: a 400/422 from the
# validation pipe, or a 2xx envelope carrying status 7 (Validation).
VALIDATION_HTTP_STATUSES = frozenset({400, 422})

# OperationResultStatus (packages/shared/src/enums/core.enum.ts) - 2 is Success;
# the rest are why not. Verified against the enum on 2026-09-05: an earlier copy
# of this table was off by one for 1, 3 and 4, so a Duplicate read as "access
# denied" and every tolerant call site that matched on the string failed.
STATUS_PENDING = 1
STATUS_SUCCESS = 2
STATUS_NOT_FOUND = 3
STATUS_DUPLICATE = 4
STATUS_VALIDATION = 7
_STATUS_MESSAGE = {
    STATUS_PENDING: "pending",
    STATUS_NOT_FOUND: "not found",
    STATUS_DUPLICATE: "already exists",
    5: "rejected",
    6: "unauthorized",
    7: "validation failed",
    8: "failed",
    9: "captcha required",
    10: "over capacity",
    11: "expired",
}


class AsoodeError(ProviderError):
    """An asoode call failed: unreachable, non-2xx, or a non-success envelope.

    Subclasses ProviderError so the flusher's retry logic treats every platform's
    failures alike, while the many existing `except AsoodeError` sites keep
    working unchanged. `status` carries the envelope's OperationResultStatus
    when there was one, so a caller that tolerates Duplicate or NotFound checks
    the NUMBER, never the message text.
    """

    def __init__(self, message: str, status: int | None = None,
                 http_status: int | None = None):
        super().__init__(message)
        self.status = status
        self.http_status = http_status

    @property
    def is_validation(self) -> bool:
        """The server refused the request's shape, not the operation."""
        return (
            self.status == STATUS_VALIDATION
            or self.http_status in VALIDATION_HTTP_STATUSES
        )


class AsoodeAuthError(AsoodeError, ProviderAuthError):
    """The PAT is missing, revoked, expired, or not accepted."""


class AsoodeNotFoundError(AsoodeError, ProviderNotFoundError):
    """The envelope said NotFound (status 3): the task or board is not there,
    or the token may not see it - asoode answers both the same way."""


class AsoodeTransientError(AsoodeError, TransientProviderError):
    """asoode could not be reached, or answered 5xx. Retry later; do not count it."""


class AsoodeClient:
    def __init__(self, base_url: str, token: str, timeout: float = 20.0):
        self._base = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout
        # None until a lean request has been answered; False once a server that
        # predates the lean options has refused one, so later reads stop asking.
        self._lean_supported: bool | None = None

    @property
    def base_url(self) -> str:
        return self._base

    @classmethod
    def from_settings(cls, timeout: float = 20.0) -> "AsoodeClient":
        """Build a client from the machine-wide endpoint + PAT configuration."""
        endpoints = get_endpoints()
        token = get_pat(endpoints.api_url)
        if not token:
            raise AsoodeAuthError(
                f"No asoode PAT stored for {endpoints.api_url}. Set it once with "
                "`memory-mcp asoode set-pat` - it then covers every project."
            )
        return cls(endpoints.api_url, token, timeout)

    # ---------- transport ----------

    def _post(self, path: str, body: dict | None = None, *,
              timeout: float | None = None) -> Any:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            with httpx.Client(timeout=timeout or self._timeout) as client:
                resp = client.post(self._base + path, json=body or {}, headers=headers)
        except httpx.HTTPError as e:
            raise AsoodeTransientError(f"asoode unreachable ({self._base}): {e}") from e

        if resp.status_code in (401, 403):
            raise AsoodeAuthError(
                f"asoode rejected the PAT ({resp.status_code}) on {path}. "
                "It may be revoked or expired - reissue it in Profile → Access "
                "Tokens and store it with `memory-mcp asoode set-pat`."
            )
        if resp.status_code >= 500:
            raise AsoodeTransientError(
                f"asoode {resp.status_code} on {path}: {resp.text[:300]}"
            )
        if resp.status_code >= 400:
            raise AsoodeError(
                f"asoode {resp.status_code} on {path}: {resp.text[:300]}",
                http_status=resp.status_code,
            )

        try:
            payload = resp.json()
        except ValueError as e:
            raise AsoodeError(f"asoode returned non-JSON on {path}") from e

        # The envelope. A 2xx with status != 2 is still a failure.
        if isinstance(payload, dict) and "status" in payload:
            status = payload.get("status")
            if status != STATUS_SUCCESS:
                reason = _STATUS_MESSAGE.get(status, f"status {status}")
                detail = payload.get("message") or payload.get("errors") or ""
                error_type = (
                    AsoodeNotFoundError if status == STATUS_NOT_FOUND else AsoodeError
                )
                raise error_type(
                    f"asoode {path}: {reason}{f' - {detail}' if detail else ''}",
                    status=status if isinstance(status, int) else None,
                )
            return payload.get("data")
        return payload

    def _post_lean(self, path: str, lean: dict, base: dict | None = None) -> Any:
        """POST `base` plus the lean options, falling back to `base` alone.

        The lean options are additive: an older server answers the same route
        with the full payload when they are absent. If it refuses them as a
        validation error, the call is retried once without them and the client
        remembers, so the next read does not pay for a second round trip.
        """
        plain = base or {}
        if not lean or self._lean_supported is False:
            return self._post(path, plain)
        lean_body = {**plain, **lean}
        try:
            data = self._post(path, lean_body)
        except AsoodeError as e:
            if not e.is_validation:
                raise
            self._lean_supported = False
            return self._post(path, plain)
        self._lean_supported = True
        return data

    @staticmethod
    def _lean_body(options: dict, allowed: dict[str, str]) -> dict:
        """Map snake_case kwargs onto the route's camelCase keys, dropping None.

        An unknown option is a programming error, raised before anything is
        sent - a misspelt flag would otherwise be silently ignored, or refused
        by the server and mistaken for an old deployment.
        """
        unknown = sorted(set(options) - set(allowed))
        if unknown:
            raise TypeError(f"unknown asoode read option(s): {', '.join(unknown)}")
        return {
            allowed[name]: value
            for name, value in options.items()
            if value is not None
        }

    # ---------- projects ----------

    def list_projects(self) -> list[dict]:
        return self._post("/projects/list") or []

    def find_project_by_title(self, title: str) -> dict | None:
        """Projects have no externalRef, so identity is the title.

        Only used to make `bootstrap` re-runnable; the work package below is
        keyed properly and is what the bridge actually stores.
        """
        wanted = title.strip().lower()
        for project in self.list_projects():
            if (project.get("title") or "").strip().lower() == wanted:
                return project
        return None

    def create_project(
        self, title: str, description: str = "", *, complex_: bool = False,
        board_template: int = BOARD_KANBAN,
    ) -> dict:
        return self._post("/projects/create", {
            "title": title,
            "description": description,
            "complex": complex_,
            "boardTemplate": board_template,
        })

    def fetch_project(self, project_id: str) -> dict:
        return self._post(f"/projects/{project_id}/fetch")

    # ---------- work packages ----------

    def create_work_package(
        self, project_id: str, title: str, *, description: str = "",
        external_ref: str | None = None, board_template: int = BOARD_KANBAN,
    ) -> dict:
        """Create a board. Returns the full board, lists included.

        With `external_ref` this is idempotent: the same key returns the board
        that already exists rather than adding a second one.
        """
        body: dict = {
            "title": title,
            "description": description,
            "boardTemplate": board_template,
        }
        if external_ref:
            body["externalRef"] = external_ref
        return self._post(f"/work-packages/create/{project_id}", body)

    def find_work_package(self, external_ref: str) -> dict | None:
        """Locate an existing board by its externalRef, across every project.

        The ref is unique per project, not globally, so a duplicate ref in two
        projects would be ambiguous - the first match wins and the caller can
        pass a work-package id instead when that matters. Reads only: attaching
        to a board must never create one.
        """
        wanted = (external_ref or "").strip()
        if not wanted:
            return None
        for project in self.list_projects():
            for board in project.get("workPackages") or []:
                if (board.get("externalRef") or "") == wanted:
                    return {**board, "projectId": board.get("projectId") or project["id"]}
        return None

    def list_work_packages(self, project_id: str | None = None) -> list[dict]:
        """Every board the token can see, optionally within one project."""
        boards = []
        for project in self.list_projects():
            if project_id and project["id"] != project_id:
                continue
            for board in project.get("workPackages") or []:
                boards.append({
                    "id": board.get("id"),
                    "title": board.get("title"),
                    "external_ref": board.get("externalRef"),
                    "project_id": project["id"],
                    "project_title": project.get("title"),
                })
        return boards

    def fetch_work_package(self, package_id: str, **options: Any) -> dict:
        """POST /work-packages/fetch/:id.

        Options (WORK_PACKAGE_OPTIONS): `view="summary"` answers {id, title,
        projectId, progress, labels: [{id, title}], members, lists: [{..., tasks:
        TaskSummary[]}]} - label colours and full task rows are NOT in it.
        No options, or an older server, answers the full board.
        """
        lean = self._lean_body(options, WORK_PACKAGE_OPTIONS)
        return self._post_lean(f"/work-packages/fetch/{package_id}", lean)

    # ---------- tasks ----------

    def create_task(
        self, list_id: str, title: str, *, description: str = "",
        external_ref: str | None = None, parent_id: str | None = None,
        assign_self: bool = True, assignees: list[str] | None = None,
    ) -> dict:
        """Create a task. Returns the full task, `id` included.

        `assign_self` defaults to True on purpose: `my_tasks`/kartabl filters on
        TaskMember, so a task created with no assignee is invisible in the
        creator's own list - the single most surprising behaviour of this API.
        """
        body: dict = {"title": title, "listId": list_id}
        if description:
            body["description"] = description
        if external_ref:
            body["externalRef"] = external_ref
        if parent_id:
            body["parentId"] = parent_id
        if assignees:
            body["assignees"] = assignees
        elif assign_self:
            body["assignSelf"] = True
        return self._post(f"/tasks/{list_id}/create", body)

    def reposition(self, task_id: str, list_id: str, order: int = 0) -> Any:
        """Move a task into a board column.

        Needed alongside change_state because asoode keeps `state` and `listId`
        independent: setting state alone leaves a Done card sitting in the To Do
        column, which is what a human actually looks at.
        """
        return self._post(
            f"/tasks/{task_id}/reposition", {"listId": list_id, "order": order}
        )

    def comment(self, task_id: str, message: str, private: bool = False) -> Any:
        return self._post(
            f"/tasks/{task_id}/comment", {"message": message, "private": private}
        )

    def change_state(self, task_id: str, state: str | int) -> Any:
        ordinal = state if isinstance(state, int) else STATE_TO_ORDINAL.get(state)
        if not ordinal:
            raise AsoodeError(f"unknown task state: {state!r}")
        return self._post(f"/tasks/{task_id}/change-state", {"state": ordinal})

    def change_priority(self, task_id: str, objective_value: int) -> Any:
        return self._post(
            f"/tasks/{task_id}/change-priority", {"objectiveValue": objective_value}
        )

    def change_description(self, task_id: str, description: str) -> Any:
        return self._post(
            f"/tasks/{task_id}/change-description", {"description": description}
        )

    def change_title(self, task_id: str, title: str) -> Any:
        """POST /tasks/:id/change-title {title} (tasks.controller.ts:101)."""
        return self._post(f"/tasks/{task_id}/change-title", {"title": title})

    def set_estimate(self, task_id: str, minutes: int) -> Any:
        """POST /tasks/:id/estimated {estimatedTime} - MINUTES, which is what
        the board's formatMinutes() renders (WpBoardCard.tsx:298)."""
        return self._post(f"/tasks/{task_id}/estimated", {"estimatedTime": int(minutes)})

    def task_detail(self, task_id: str, **options: Any) -> dict:
        """POST /tasks/:id/detail - the full view model: members, labels,
        attachments, timeSpents, subTasks, externalRef.

        Options (TASK_DETAIL_OPTIONS) narrow it; a key they exclude is absent
        from the answer, so read every collection with `.get(...) or []`. An
        older server ignores nothing and refuses them - then the full model
        comes back (see `_post_lean`).
        """
        lean = self._lean_body(options, TASK_DETAIL_OPTIONS)
        return self._post_lean(f"/tasks/{task_id}/detail", lean) or {}

    def tasks_summary(
        self, ids: Sequence[str], include_description: bool = False,
    ) -> dict:
        """POST /tasks/summary - TaskSummary rows for many ids at once.

        Returns {tasks: TaskSummary[] in request order, missing: [ids]}, chunked
        at SUMMARY_IDS_MAX. The route is new: an older server has no such path
        and this raises, there is no full-payload fallback to fall back to.
        """
        unique = tuple(dict.fromkeys(i for i in ids if i))
        tasks: list[dict] = []
        missing: list[str] = []
        for start in range(0, len(unique), SUMMARY_IDS_MAX):
            chunk = unique[start:start + SUMMARY_IDS_MAX]
            body: dict[str, Any] = {"ids": list(chunk)}
            if include_description:
                body["includeDescription"] = True
            data = self._post("/tasks/summary", body) or {}
            tasks.extend(data.get("tasks") or [])
            missing.extend(data.get("missing") or [])
        return {"tasks": tasks, "missing": missing}

    def find_task_by_external_ref(self, package_id: str, external_ref: str) -> dict | None:
        """POST /tasks/by-external-ref {packageId, externalRef}, or None."""
        try:
            return self._post(
                "/tasks/by-external-ref",
                {"packageId": package_id, "externalRef": external_ref},
            ) or None
        except AsoodeError as e:
            if e.status == STATUS_NOT_FOUND:
                return None
            raise

    def convert_to_task(self, task_id: str) -> Any:
        """POST /tasks/:id/convert-to-task - a sub-task becomes top-level."""
        return self._post(f"/tasks/{task_id}/convert-to-task")

    def add_task_member(self, task_id: str, record_id: str, is_group: bool = False) -> Any:
        """POST /tasks/:id/member/add {recordId, isGroup}. A repeat is
        reported as `already exists` by the service, which callers treat as done."""
        try:
            return self._post(
                f"/tasks/{task_id}/member/add",
                {"recordId": record_id, "isGroup": bool(is_group)},
            )
        except AsoodeError as e:
            # TaskMember is unique per (task, recordId) and the service answers
            # Duplicate - the state we wanted. The PAT owner is a member of every
            # card the flusher creates (assignSelf), so this is the common case.
            if e.status == STATUS_DUPLICATE:
                return None
            raise

    def remove_task_member(self, task_id: str, record_id: str) -> Any:
        """POST /tasks/:taskId/member/:id/remove - `:id` is the user/group
        recordId, not the TaskMember row (tasks.service.ts, BUG-MEMBER-01)."""
        return self._post(f"/tasks/{task_id}/member/{record_id}/remove")

    def remove_attachment(self, attachment_id: str) -> Any:
        """POST /tasks/attachment/:id/remove."""
        return self._post(f"/tasks/attachment/{attachment_id}/remove")

    def attach(self, task_id: str, filename: str, content: bytes,
               content_type: str | None = None) -> Any:
        """POST /tasks/:taskId/attach - multipart, and the field is `files`.

        Not `file`: the controller uses FileInterceptor('files')
        (tasks.controller.ts:281), and the wrong field name is silently accepted
        as an empty upload.
        """
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        files = {"files": (filename, content, content_type or "application/octet-stream")}
        try:
            with httpx.Client(timeout=max(self._timeout, 60.0)) as client:
                resp = client.post(
                    f"{self._base}/tasks/{task_id}/attach", files=files, headers=headers,
                )
        except httpx.HTTPError as e:
            raise AsoodeTransientError(f"asoode unreachable ({self._base}): {e}") from e
        if resp.status_code in (401, 403):
            raise AsoodeAuthError(f"asoode rejected the PAT ({resp.status_code}) on attach")
        if resp.status_code >= 500:
            raise AsoodeTransientError(f"asoode {resp.status_code} on attach: {resp.text[:200]}")
        if resp.status_code >= 400:
            raise AsoodeError(f"asoode {resp.status_code} on attach: {resp.text[:200]}")
        return resp.json() if resp.content else {}

    def archive_task(self, task_id: str, archived: bool = True) -> Any:
        """Take a task off the board, or restore it.

        An empty body toggles; sending {archived} sets it absolutely, which is
        what a mirror needs - a retried flush must land on the same state rather
        than flipping it back.
        """
        return self._post(f"/tasks/{task_id}/archive", {"archived": bool(archived)})

    def bulk_tasks(self, selector: dict, action: dict, *, dry_run: bool = False) -> dict:
        """POST /tasks/bulk - one action over a selector (tasks.controller.ts:104).

        `selector` is EITHER `{ids: [...]}` (1..500 UUIDv4) OR a board filter
        `{packageId, listIds?, states?, archived?}`; sending both is a
        validation failure. `action` is `{type}` for archive / unarchive /
        remove, `{type: "set-state", state: <ordinal>}` or `{type: "move",
        packageId, listId}`.

        Partial-tolerant server-side: the answer's `failed` names the ids it
        skipped (gone, or not enough access) and everything else went through,
        so a non-empty `failed` is NOT raised here - the caller decides. Every
        matched card brings its sub-task tree: remove deletes it, move carries
        it, archive/unarchive/set-state apply to each descendant too.

        Returns `{matched, succeeded, failed, affectedCount, dryRun}` with the
        three id lists always present.
        """
        if action.get("type") not in BULK_ACTION_TYPES:
            raise AsoodeError(f"unknown bulk action: {action.get('type')!r}")
        body: dict = {"selector": selector, "action": action}
        if dry_run:
            body["dryRun"] = True
        data = self._post("/tasks/bulk", body) or {}
        return {
            "matched": list(data.get("matched") or []),
            "succeeded": list(data.get("succeeded") or []),
            "failed": list(data.get("failed") or []),
            "affectedCount": int(data.get("affectedCount") or 0),
            "dryRun": bool(data.get("dryRun", dry_run)),
        }

    def bulk_tasks_by_ids(
        self, ids: Sequence[str], action: dict, *, dry_run: bool = False,
    ) -> dict:
        """bulk_tasks over explicit ids, in chunks of BULK_IDS_MAX, merged.

        Duplicates are dropped before chunking so one id never straddles two
        calls. A chunk that raises stops the run: the chunks before it have
        already been applied, which the caller learns from the exception
        rather than from a half-merged answer.
        """
        unique = tuple(dict.fromkeys(i for i in ids if i))
        merged: dict = {
            "matched": [], "succeeded": [], "failed": [], "affectedCount": 0,
            "dryRun": dry_run,
        }
        for start in range(0, len(unique), BULK_IDS_MAX):
            chunk = list(unique[start:start + BULK_IDS_MAX])
            answer = self.bulk_tasks({"ids": chunk}, action, dry_run=dry_run)
            for key in ("matched", "succeeded", "failed"):
                merged[key].extend(answer[key])
            merged["affectedCount"] += answer["affectedCount"]
        return merged

    def archive_list_tasks(self, list_id: str) -> Any:
        """Archive EVERY unarchived task in one list, in a single call.

        POST /work-packages/lists/:id/archive-tasks. Server-side it is
        updateMany({listId, archivedAt: null} -> archivedAt = now), so it is a
        soft delete and reversible per task.

        Use it to clear a finished column rather than looping archive_task over
        forty cards. NOT to be confused with lists/:id/clear-tasks, which is the
        destructive sibling.

        It archives what is IN the list regardless of state, so only point it at
        a column whose contents you have actually looked at.
        """
        return self._post(f"/work-packages/lists/{list_id}/archive-tasks", {})

    def create_list(self, package_id: str, title: str, color: str = "",
                    dark_color: bool = False) -> Any:
        """POST /work-packages/:id/lists/create - CreateListBody
        {title, color?, darkColor?, externalRef?} (work-package.dto.ts:66).

        `color` is free text bounded to 32 chars, not a validated hex: the DTO
        uses @IsString rather than @IsHexColor so that "" (the default) stays
        valid. Pass one of the twelve swatches asoode's own column picker
        offers, so a board we build looks like a board someone built.
        """
        body: dict = {"title": title}
        if color:
            body["color"] = color
            body["darkColor"] = dark_color
        return self._post(f"/work-packages/{package_id}/lists/create", body)

    def edit_list(self, list_id: str, *, title: str | None = None,
                  color: str | None = None, dark_color: bool | None = None) -> Any:
        """POST /work-packages/lists/:id/edit - EditListBody
        {title?, color?, darkColor?} (work-package.dto.ts:90).

        NOT `rename`, which takes only a title (RenameListBody, dto.ts:337) and
        would silently leave the colour alone.
        """
        body: dict = {}
        if title is not None:
            body["title"] = title
        if color is not None:
            body["color"] = color
        if dark_color is not None:
            body["darkColor"] = dark_color
        return self._post(f"/work-packages/lists/{list_id}/edit", body)

    def spend_time(self, task_id: str, begin: str, end: str | None = None) -> Any:
        """Log a stretch of work. SpendTimeDto is {begin, end?} (task.dto.ts:116)."""
        body: dict = {"begin": begin}
        if end:
            body["end"] = end
        return self._post(f"/tasks/{task_id}/spend-time", body)

    def set_dates(self, task_id: str, **dates) -> Any:
        """`beginAt` / `endAt` / `dueAt`, ISO strings. Omitted fields are untouched."""
        body = {k: v for k, v in dates.items() if v is not None}
        return self._post(f"/tasks/{task_id}/set-date", body)

    def create_label(self, package_id: str, title: str,
                     color: str = "#9e9e9e") -> Any:
        """POST /work-packages/labels/:packageId/create -> the new label."""
        return self._post(
            f"/work-packages/labels/{package_id}/create",
            {"title": title, "color": color, "darkColor": False},
        )

    def rename_label(self, label_id: str, title: str, color: str) -> Any:
        """POST /work-packages/labels/:id/rename.

        Despite the name it carries BOTH title and colour - RenameLabelBody
        requires each - so it is also the only way to recolour a label that
        already exists.
        """
        return self._post(
            f"/work-packages/labels/{label_id}/rename",
            {"title": title, "color": color},
        )

    def add_task_label(self, task_id: str, label_id: str) -> Any:
        return self._post(f"/tasks/{task_id}/label/add/{label_id}")

    def remove_task_label(self, task_id: str, label_id: str) -> Any:
        return self._post(f"/tasks/{task_id}/label/{label_id}/remove")

    def task_changes(self, since: str, cursor: str | None = None,
                     take: int | None = None, package_id: str | None = None) -> Any:
        """POST /tasks/changes - what changed since an instant, across EVERY
        work package this token can reach.

        Not to be confused with `kartabl`, which filters on TaskMember and so
        only ever returns tasks ASSIGNED to this user. A catch-up must see a task
        somebody else created and left unassigned, so kartabl cannot serve it.

        Returns {changes, nextCursor, syncedAt}. `nextCursor` absent means the
        end - an empty `changes` does NOT, so page on the cursor. `syncedAt` is
        the watermark to use as the next `since` once pages are exhausted.

        Omitting package_id is the point: one call covers all boards.
        """
        body: dict = {"since": since}
        if cursor:
            body["cursor"] = cursor
        if take:
            body["take"] = take
        if package_id:
            body["packageId"] = package_id
        return self._post("/tasks/changes", body)

    def kartabl(self, view: str | None = None, **filters: Any) -> Any:
        """Tasks assigned to this token's user.

        `updatedSince` makes it a change feed, which is what the inbound
        reconcile poll uses; `states`, `take` and `skip` narrow it further.
        `view="summary"` answers {tasks: TaskSummary[], total}; an older server
        that refuses it is asked again with the filters alone.
        """
        body = {k: v for k, v in filters.items() if v is not None}
        lean = {"view": view} if view else {}
        return self._post_lean("/tasks/kartabl", lean, body)

    # ---------- bulk import ----------

    def import_validate(self, bundle: dict) -> dict:
        """POST /import/validate - a dry run of a bundle. Writes nothing.

        Answers {valid, counts, errors[], warnings[], unknownUsers,
        existingRefs, adoptedRefs, idCollisions, blobs}; every issue carries a
        JSON `path` into the bundle and a stable `code`.
        """
        return self._post("/import/validate", bundle, timeout=IMPORT_TIMEOUT) or {}

    def import_start(self, bundle: dict) -> dict:
        """POST /import - queue the import. Answers the job {id, status, phase}.

        asoode refuses a bundle that validation would reject and writes
        nothing; the write itself is one transaction on its side.
        """
        return self._post("/import", bundle, timeout=IMPORT_TIMEOUT) or {}

    def import_job(self, job_id: str) -> dict:
        """POST /import/job/:id - the job; `result.refs` once it succeeded."""
        return self._post(f"/import/job/{job_id}", timeout=IMPORT_TIMEOUT) or {}

    def list_workflows(self) -> list[dict]:
        """POST /workflows/list - the automations the token can see."""
        return self._post("/workflows/list") or []

    def socket_ticket(self) -> dict:
        """Exchange the PAT for a short-lived socket ticket.

        The realtime gateway has no database by design and verifies signed JWTs
        only, so a raw PAT is REJECTED there - it authenticates the REST API and
        nothing else (main.gateway.ts:55-90). Returns {token, userId, expiresAt};
        the ticket expires, so it is fetched fresh on every connect rather than
        cached.
        """
        return self._post("/account/socket-token") or {}

    def whoami(self) -> dict | None:
        """Best-effort identity check, used by `asoode check` to prove the PAT works."""
        try:
            return self._post("/account/profile")
        except AsoodeError:
            return None
